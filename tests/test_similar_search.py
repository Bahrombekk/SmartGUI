""""O'xshashlarini top": qidiruv qoidalari, xotira va natija oynasi."""
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np  # noqa: E402
from PyQt6.QtCore import Qt  # noqa: E402
from PyQt6.QtTest import QTest  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

from app.application.services import similar_search as ss  # noqa: E402
from app.infrastructure.persistence.file_storage import ViolationFileStorage, write_jpeg  # noqa: E402
from app.infrastructure.persistence.sqlite_db import ViolationsDB  # noqa: E402
from app.ui.pages.violations_page import ViolationsPage, _Detail  # noqa: E402
from app.ui.widgets.similar_dialog import SimilarDialog  # noqa: E402

_app = QApplication.instance() or QApplication(sys.argv)
NOON = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)


def _wait(cond, sec=5):
    end = time.monotonic() + sec
    while not cond() and time.monotonic() < end:
        _app.processEvents()
        time.sleep(0.005)
    return cond()


class FakeEmbedder:
    """Rasm yorqinligi = burchak: 0 → so'rov bilan bir xil, kattaroq → kamroq o'xshash."""
    calls = 0
    closed = False

    def embed(self, crops):
        FakeEmbedder.calls += len(crops)
        a = np.array([float(c.mean()) for c in crops]) / 100
        return np.stack([np.cos(a), np.sin(a)], 1).astype(np.float32)

    def close(self):
        FakeEmbedder.closed = True


class Base(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name)
        self.db = ViolationsDB(str(self.dir / "t.db"))
        self.addCleanup(self.db.close_current_thread)
        FakeEmbedder.calls, FakeEmbedder.closed = 0, False
        self.search = ss.SimilarSearch(FakeEmbedder)
        self.addCleanup(self.search.unload)

    def add(self, shade, when=NOON, cam=1, status="new", image=True):
        n = len(list(self.dir.glob("*.jpg"))) + int(time.time_ns() % 10**9)
        p = self.dir / f"crop_{n}_{shade}.jpg"
        if image:
            write_jpeg(p, np.full((300, 200, 3), shade, np.uint8))
        conn = self.db._conn()
        cur = conn.execute("INSERT INTO violations (timestamp, track_id, crop_path, full_path, camera_name, camera_id,"
                           " confidence, created_at, review_status) VALUES (?,?,?,?,?,?,?,?,?)",
                           (int(when.timestamp()), 1, str(p), "", f"K{cam}", cam, 0.8, "x", status))
        conn.commit()
        return dict(conn.execute("SELECT * FROM violations WHERE id=?", (cur.lastrowid,)).fetchone())


class SearchTests(Base):
    def ids(self, v):
        return [r["id"] for r, _ in self.search.search(self.db, v)]

    def test_best_first_same_day_only_and_rejected_hidden(self):
        q = self.add(0)
        far, near, mid = self.add(150), self.add(5, NOON + timedelta(hours=2)), self.add(30, NOON - timedelta(hours=3))
        self.add(0, NOON - timedelta(days=1))
        self.add(0, NOON + timedelta(days=1))
        self.add(0, NOON + timedelta(hours=1), status="rejected")
        self.add(0, NOON + timedelta(hours=1), image=False)      # rasmi tozalangan
        self.assertEqual(self.ids(q), [near["id"], mid["id"]])
        self.assertNotIn(far["id"], self.ids(q))

    def test_same_moment_from_duplicate_camera_is_shown_once(self):
        q = self.add(0, cam=2)
        self.add(0, NOON + timedelta(seconds=1), cam=3)          # so'rovning nusxasi
        a = self.add(10, NOON + timedelta(hours=1), cam=2)
        b = self.add(10, NOON + timedelta(hours=1, seconds=2), cam=3)
        same_cam = self.add(0, NOON + timedelta(seconds=2), cam=2)
        got = self.ids(q)
        self.assertIn(same_cam["id"], got)
        self.assertEqual(len({a["id"], b["id"]} & set(got)), 1)
        self.assertEqual(len(got), 2)

    def test_vectors_are_reused_and_model_released(self):
        q = self.add(0)
        for i in range(20):
            self.add(5 + i, NOON + timedelta(minutes=i))
        self.ids(q)
        self.assertEqual(FakeEmbedder.calls, 21)
        self.ids(q)
        self.assertEqual(FakeEmbedder.calls, 21)
        self.search._idle_s = 0.05
        self.ids(q)
        self.assertTrue(_wait(lambda: FakeEmbedder.closed and self.search._embedder is None))

    def test_model_always_runs_in_one_python_thread(self):
        """Torch QThreadPool thread'ida ikkinchi marta chaqirilsa, butun dastur qulaydi."""
        seen = []

        class Spy(FakeEmbedder):
            def __init__(self):
                seen.append(threading.current_thread())

            def embed(self, crops):
                seen.append(threading.current_thread())
                return super().embed(crops)

            def close(self):
                seen.append(threading.current_thread())
        search = ss.SimilarSearch(Spy)
        for i in range(3):
            search.search(self.db, self.add(i))
        search.unload()
        self.assertEqual(len(seen), 5)
        self.assertEqual(len(set(seen)), 1)
        self.assertIsNot(seen[0], threading.current_thread())

    def test_missing_query_image_and_cancel(self):
        q = self.add(0, image=False)
        with self.assertRaises(ValueError):
            self.search.search(self.db, q)
        ok = self.add(0)
        with self.assertRaises(ss.Cancelled):
            self.search.search(self.db, ok, cancelled=lambda: True)

    def test_person_crop_removes_storage_margin(self):
        frame = np.zeros((1000, 1000, 3), np.uint8)
        for box in ([400, 300, 520, 620], [500, 500, 540, 590]):
            x1, y1, x2, y2 = box
            frame[:] = 0
            frame[y1:y2, x1:x2] = 255
            _, _, crop = ViolationFileStorage().save_violation_images(frame, box, self.dir, 1, int(time.time()))
            got = ss.person_crop(crop)
            self.assertGreater((got[..., 0] == 255).mean(), 0.97)
            self.assertAlmostEqual(got.shape[1], x2 - x1, delta=3)
            self.assertAlmostEqual(got.shape[0], y2 - y1, delta=3)
        self.assertGreater(ss.person_crop(np.zeros((3, 2, 3), np.uint8)).size, 0)

    def test_levels(self):
        self.assertEqual([ss.level(s) for s in (0.99, 0.94, 0.915)], ["Juda o‘xshash", "O‘xshash", "Biroz o‘xshash"])


class DialogTests(Base):
    def test_results_open_in_viewer(self):
        q = self.add(0)
        self.add(5, NOON + timedelta(hours=1), cam=4)
        self.add(30, NOON + timedelta(hours=2), cam=5)
        d = SimilarDialog(q, self.search, self.db)
        self.addCleanup(d.deleteLater)
        d.show()
        self.assertTrue(_wait(lambda: len(d.hits) == 2))
        self.assertIn("2 ta", d.status.text())
        for w in (900, 1300):
            d.resize(w, 420)
            _wait(lambda: False, 0.05)
            self.assertLessEqual(max(h.geometry().right() for h in d.hits), d.scroll.viewport().width())
        opened = []
        with mock.patch("app.ui.widgets.image_viewer.ImageViewer",
                        side_effect=lambda pages, i, parent: opened.append((len(pages), i)) or mock.Mock()):
            QTest.mouseClick(d.hits[1], Qt.MouseButton.LeftButton)
        self.assertEqual(opened, [(2, 1)])
        d.close()

    def test_empty_missing_and_failure_messages(self):
        broken = ss.SimilarSearch(mock.Mock(side_effect=RuntimeError("x")))
        for image, search, text in ((True, self.search, "hodisa topilmadi"), (False, self.search, "rasmi topilmadi"),
                                    (True, broken, "bajarilmadi")):
            d = SimilarDialog(self.add(0, image=image), search, self.db)
            d.show()
            self.assertTrue(_wait(lambda: text in d.status.text()), (text, d.status.text()))
            d.close()
            d.deleteLater()
            conn = self.db._conn()
            conn.execute("DELETE FROM violations")
            conn.commit()

    def test_closing_stops_the_background_search(self):
        q = self.add(0)
        for i in range(40):
            self.add(5, NOON + timedelta(minutes=i))
        gate, first = threading.Event(), threading.Event()

        class Slow(FakeEmbedder):
            def embed(self, crops):
                first.set()
                gate.wait(5)
                return super().embed(crops)
        search = ss.SimilarSearch(Slow)
        self.addCleanup(search.unload)
        d = SimilarDialog(q, search, self.db)
        d.show()
        self.assertTrue(first.wait(5))
        d.close()
        gate.set()
        self.assertTrue(_wait(lambda: not search._lock.locked()))
        _wait(lambda: False, 0.1)
        self.assertEqual(FakeEmbedder.calls, 16)
        self.assertEqual(d.hits, [])
        d.deleteLater()


class ButtonTests(Base):
    def test_button_visibility_and_click(self):
        v = self.add(0)
        det = _Detail(None)
        self.addCleanup(det.deleteLater)
        det.resize(380, 900)
        det.show()
        got = []
        det.find_similar.connect(got.append)
        with mock.patch.object(ss, "available", return_value=True):
            det.load(v, "new", [])
            self.assertTrue(det.b_sim.isVisible())
            self.assertFalse(det.b_sim.geometry().intersects(det.b_ok.geometry()))
            self.assertGreater(det.b_sim.y(), det.vals[-1].geometry().bottom())
            QTest.mouseClick(det.b_sim, Qt.MouseButton.LeftButton)
            self.assertEqual(got, [v])
            det.resize(380, 560)                       # joy yo'q — menyuda qoladi
            self.assertFalse(det.b_sim.isVisible())
            self.assertTrue(det._can_search())
            det.resize(380, 900)
            det.show_empty()
            self.assertFalse(det.b_sim.isVisible())
        with mock.patch.object(ss, "available", return_value=False):
            det.load(v, "new", [])
            self.assertFalse(det.b_sim.isVisible())

    def test_page_passes_the_gpu_setting(self):
        page = ViolationsPage(self.db, cfg=None)
        self.addCleanup(page.deleteLater)
        with mock.patch("app.ui.widgets.similar_dialog.SimilarDialog") as dlg:
            page._find_similar({"id": 1})
        self.assertIsInstance(dlg.call_args.args[1], ss.SimilarSearch)
        dlg.return_value.exec.assert_called_once()


if __name__ == "__main__":
    unittest.main()
