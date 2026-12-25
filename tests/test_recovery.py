"""Zavodda uzluksiz ishlash: kuzatuvchi, AI/kamera o'zini tiklashi, disk va tozalash."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt6.QtCore import QCoreApplication
from PyQt6.QtWidgets import QApplication

from app.bootstrap import supervisor as sv
from app.bootstrap.startup_checks import run_startup_checks
from app.infrastructure.persistence import file_storage
from app.shared import winsys
from app.ui.controllers import camera_runtime_controller as crc
from app.workers import camera_service as cs
from app.workers.cleanup_worker import CleanupWorker

_app = QApplication.instance() or QApplication([])


class SupervisorTests(unittest.TestCase):
    """Haqiqiy bola jarayonlar bilan."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        (self.dir / "logs").mkdir()
        for name, val in (("POLL_S", 0.1), ("HANG_POLLS", 8), ("_DELAYS", (0,))):
            p = mock.patch.object(sv, name, val)
            p.start()
            self.addCleanup(p.stop)

    def run_child(self, body: str) -> int:
        """`n` — nechanchi ishga tushish; `beat()` — yurak urishi."""
        script = self.dir / "child.py"
        script.write_text(
            "import sys, time, os, pathlib\n"
            f"d = pathlib.Path({str(self.dir)!r}); c = d / 'runs'\n"
            "n = int(c.read_text()) + 1 if c.exists() else 1\n"
            "c.write_text(str(n))\n"
            "beat = lambda: (d / 'logs' / 'heartbeat').write_text(str(time.time()))\n" + body,
            encoding="utf-8")
        return sv.supervise([sys.executable, str(script)], self.dir)

    def runs(self) -> int:
        return int((self.dir / "runs").read_text())

    def test_crash_is_restarted_and_normal_exit_is_not(self):
        self.assertEqual(self.run_child("os._exit(5) if n < 3 else sys.exit(0)"), 0)
        self.assertEqual(self.runs(), 3)
        self.assertIn("0x5", (self.dir / "logs" / "supervisor.log").read_text(encoding="utf-8"))

    def test_shown_error_is_not_restarted_but_requested_relaunch_is(self):
        self.assertEqual(self.run_child(
            f"sys.exit({sv.EXIT_RESTART} if n == 1 else {sv.EXIT_NO_RESTART})"), sv.EXIT_NO_RESTART)
        self.assertEqual(self.runs(), 2)

    def test_hung_window_is_killed_and_reopened(self):
        self.assertEqual(self.run_child("beat(); time.sleep(0.3); beat()\nif n == 1: time.sleep(60)"), 0)
        self.assertEqual(self.runs(), 2)
        self.assertIn("qotib", (self.dir / "logs" / "supervisor.log").read_text(encoding="utf-8"))

    def test_slow_start_and_live_window_are_left_alone(self):
        (self.dir / "logs" / "heartbeat").write_text("eski")      # oldingi ishlashdan qolgan belgi
        self.assertEqual(self.run_child(
            "time.sleep(1.5)\nfor _ in range(15): beat(); time.sleep(0.1)"), 0)
        self.assertEqual(self.runs(), 1)


class _Reader:
    cam_id = 1
    fps = 25.0

    def __init__(self):
        self.q = []

    def subscribe(self, *_a, **_k):
        pass

    def pop_frames(self, _name):
        out, self.q = self.q, []
        return out


class DetectorGroupRecoveryTests(unittest.TestCase):
    def make(self, predict):
        model = SimpleNamespace(names={0: "person"}, predict=predict)
        with mock.patch.object(cs, "load_model", return_value=model):
            r = _Reader()
            g = cs.DetectorGroup(1, [r], "x.pt", "cpu", 640, 0.5, 3, ai_fps_limit=1000)
        self.addCleanup(g.stop)
        return g, r

    @staticmethod
    def frame(ts):
        return SimpleNamespace(seq=1, ts=ts, arrival=ts, corrupt=False, fps=0, timestamp=ts,
                               frame=np.zeros((90, 160, 3), np.uint8))

    def test_unexpected_error_does_not_kill_the_ai_thread(self):
        calls = []

        def predict(frames, **_k):
            calls.append(len(frames))
            # 1 — isitish, 2 — xato, 3 — natija buzuq (predict'dan keyingi xato), 4 — yaxshi
            if len(calls) == 2:
                raise RuntimeError("CUDA error")
            return [object()] if len(calls) == 3 else [SimpleNamespace(boxes=None)] * len(frames)

        g, r = self.make(predict)
        with mock.patch.object(g._stop_event, "wait"):
            g.start()
            for i in range(3):
                r.q = [self.frame(100.0 + i)]
                end = time.time() + 3
                while len(calls) < i + 2 and time.time() < end:
                    time.sleep(0.01)
            time.sleep(0.05)
        self.assertTrue(g.is_alive())
        self.assertEqual(g.errors, 0)
        self.assertEqual(len(g.pop_results(1)), 1)
        self.assertTrue(g.healthy())

    def test_repeated_errors_and_stuck_call_are_unhealthy(self):
        g, _ = self.make(lambda frames, **_k: [])
        with mock.patch.object(g, "is_alive", return_value=True):
            self.assertTrue(g.healthy())
            g._busy_since = time.monotonic() - cs.HANG_S - 1
            self.assertFalse(g.healthy())
            g._busy_since = None
            g.errors = cs.MAX_ERRORS
            self.assertFalse(g.healthy())
        g.errors = 0
        self.assertFalse(g.healthy())      # thread tugagan

    def test_failed_model_load_can_be_retried(self):
        svc = cs.CameraService("x.pt", device="cpu")
        self.addCleanup(svc.stop)
        ok = SimpleNamespace(start=lambda: None, stop=lambda: None, join=lambda timeout=0: None)
        with mock.patch.object(cs, "DetectorGroup", side_effect=[RuntimeError("band"), ok]) as dg:
            self.assertIn("band", svc.wait_ready(svc.add_camera(1, object()), 5))
            self.assertIsNone(svc.retry())
            self.assertIsNone(svc.retry())
            self.assertEqual(dg.call_count, 2)


class ControllerRecoveryTests(unittest.TestCase):
    def setUp(self):
        cam = {"id": 1, "enabled": True}
        cfg = SimpleNamespace(get_camera_by_id=lambda _i: cam, violations_dir=Path(tempfile.mkdtemp()))
        self.c = crc.CameraRuntimeController(cfg, None)
        p = mock.patch.object(crc, "_CRASH_RESTART_MS", 0)
        p.start()
        self.addCleanup(p.stop)

    def worker(self, crashed):
        return SimpleNamespace(crashed=crashed, isRunning=lambda: False, is_paused=lambda: False)

    def finish(self, worker, current=True):
        self.c._workers = {1: worker if current else self.worker(False)}
        with mock.patch.object(self.c, "start_camera") as start:
            self.c._on_worker_finished(1, worker)
            QCoreApplication.processEvents()
            time.sleep(0.02)
            QCoreApplication.processEvents()
        return start.call_count

    def test_only_crashed_current_camera_is_reopened(self):
        self.assertEqual(self.finish(self.worker(True)), 1)
        self.assertEqual(self.finish(self.worker(False)), 0)
        self.assertEqual(self.finish(self.worker(True), current=False), 0)

    def test_dead_ai_is_restarted_then_whole_app_is_relaunched(self):
        asked = []
        self.c.relaunch_needed.connect(asked.append)
        with mock.patch.object(crc, "svc_healthy", return_value=False), \
                mock.patch.object(crc, "free_gb", return_value=500.0), \
                mock.patch.object(self.c, "restart_all") as restart:
            self.c._check_health()
            self.assertEqual((restart.call_count, asked), (1, []))
            self.c._check_health()
            self.assertEqual((restart.call_count, len(asked)), (1, 1))

    def test_low_disk_is_reported_once_a_day(self):
        said = []
        self.c.system_warning.connect(said.append)
        with mock.patch.object(crc, "svc_healthy", return_value=True), \
                mock.patch.object(crc, "free_gb", return_value=4.2):
            self.c._check_health()
            self.c._check_health()
        self.assertEqual(len(said), 1)
        self.assertIn("4.2 GB", said[0])


class StorageTests(unittest.TestCase):
    def test_full_disk_skips_images_but_not_the_event(self):
        d = Path(tempfile.mkdtemp())
        frame = np.zeros((90, 160, 3), np.uint8)
        store = file_storage.ViolationFileStorage()
        with mock.patch.object(file_storage, "free_gb", return_value=0.3):
            crop, full, img = store.save_violation_images(frame, [10, 10, 50, 80], d, 1, int(time.time()))
            self.assertEqual((crop, full, store.save_face_image(frame, d, 1)), ("", "", ""))
        self.assertIsNotNone(img)
        self.assertEqual(list(d.iterdir()), [])

    def test_cleanup_never_touches_foreign_pictures(self):
        d = Path(tempfile.mkdtemp())
        own = ["crop_20260101_1_cam1_id1_ab.jpg", "full_1700000000_id3.jpg", "face_20260101_1.jpg"]
        foreign = ["IMG_0001.jpg", "face_ali.jpg", "full album.jpg"]
        for n in own + foreign:
            (d / n).write_bytes(b"x")
            os.utime(d / n, (1, 1))
        w = CleanupWorker(None, SimpleNamespace(violations_dir=d), keep_days=7, cleanup_files=True)
        self.assertEqual(w._cleanup_files(), 3)
        self.assertEqual(sorted(p.name for p in d.iterdir()), sorted(foreign))


class WinsysTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows")
    def test_autostart_roundtrip(self):
        import winreg
        key = r"Software\SafeZoneTest"
        self.addCleanup(lambda: winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key))
        with mock.patch.object(winsys, "_RUN_KEY", key):
            self.assertFalse(winsys.autostart_enabled())
            self.assertTrue(winsys.set_autostart(True))
            self.assertTrue(winsys.autostart_enabled())
            self.assertTrue(winsys.set_autostart(False))
            self.assertFalse(winsys.autostart_enabled())
            self.assertTrue(winsys.set_autostart(False))

    def test_free_space_of_missing_folder_uses_its_disk(self):
        self.assertGreater(winsys.free_gb(Path(tempfile.gettempdir()) / "yoq" / "yoq"), 0)


class DuplicateCameraTests(unittest.TestCase):
    def test_same_address_twice_is_reported(self):
        def check(urls):
            cams = [{"id": i, "name": f"K{i}", "rtsp_url": u} for i, u in enumerate(urls)]
            cfg = SimpleNamespace(get_cameras=lambda: cams, get_enabled_cameras=lambda: cams, get_users=list,
                                  get=lambda k, d=None: d, violations_dir=Path(tempfile.mkdtemp()))
            r = run_startup_checks(cfg, mock.Mock())
            return next(c for c in r if c.name == "Bir xil manzilli kameralar")
        self.assertTrue(check(["rtsp://a", "rtsp://b", "", ""]).ok)
        bad = check(["rtsp://a", "rtsp://b", "rtsp://a "])
        self.assertFalse(bad.ok)
        self.assertEqual(bad.message, "K0 = K2")


if __name__ == "__main__":
    unittest.main()
