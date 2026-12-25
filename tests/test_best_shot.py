"""Uzoqda yozilgan hodisaga odam yaqinlashganda yaxshiroq yuz kadri qo'shilishi."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

from app.application.services.best_shot import BestShot  # noqa: E402
from app.config.settings_manager import CameraConfigProxy, ConfigManager  # noqa: E402
from app.infrastructure.persistence.sqlite_db import ViolationsDB  # noqa: E402
from app.workers.detection_worker import DetectionWorker  # noqa: E402

_app = QApplication.instance() or QApplication(sys.argv)

E1 = np.eye(8, dtype=np.float32)[0]
E2 = np.eye(8, dtype=np.float32)[1]
BOX = [100, 50, 300, 550]


def sample(px, q=0.5, det=0.9, emb=E1, cx=100, y=20):
    return {"emb": emb, "quality": q, "face_px": float(px), "det": det, "box": [cx - px / 2, y, px, px]}


class ChoiceTests(unittest.TestCase):
    def setUp(self):
        self.b = BestShot()
        self.b.start(1)
        self.f = np.zeros((720, 1280, 3), np.uint8)

    def offer(self, *a, **k):
        return self.b.offer(1, self.f, BOX, sample(*a, **k))

    def test_only_clearly_better_faces_replace(self):
        self.assertTrue(self.offer(30))
        self.assertFalse(self.offer(32))           # deyarli bir xil
        self.assertTrue(self.offer(60))
        self.assertFalse(self.offer(40))           # uzoqlashdi — eng yaxshisi qoladi

    def test_bad_faces_are_rejected(self):
        self.assertFalse(self.offer(15))                    # juda kichik
        self.assertFalse(self.offer(60, det=0.62))          # ensa / yo'l belgisi
        self.assertFalse(self.offer(60, cx=190))            # kesim chetidagi qo'shni odam
        self.assertFalse(self.offer(60, y=300))             # yuz tanada bo'lmaydi
        self.assertFalse(self.b.offer(2, self.f, BOX, sample(60)))   # hodisasiz odam

    def test_other_person_after_id_switch_is_rejected(self):
        self.assertTrue(self.offer(35))
        self.assertFalse(self.offer(90, emb=E2))
        self.assertTrue(self.offer(90, emb=E1))

    def test_writes_are_rate_limited_and_flushed_on_exit(self):
        self.offer(30)
        self.assertEqual(len(self.b.due(100.0)), 1)
        self.offer(60)
        self.assertEqual(self.b.due(101.0, live_ids={1}), [])
        self.assertEqual([s["face_px"] for s in self.b.due(101.5, live_ids=set())], [60.0])
        self.assertFalse(self.b.tracking(1))


class WorkerTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name)
        path = self.dir / "s.json"
        path.write_text(json.dumps({
            "faceid_enabled": True, "confirmation_threshold": 1, "violations_dir": str(self.dir / "v"),
            "cameras": [{"id": 1, "name": "Darvoza", "rtsp_url": "x", "department_id": 1}]}), encoding="utf-8")
        self.db = ViolationsDB(str(self.dir / "t.db"))
        cfg = ConfigManager(str(path))
        self.w = DetectionWorker(CameraConfigProxy(cfg, cfg.get_cameras()[0]), self.db)
        self.w.FACE_SAMPLE_INTERVAL = self.w.FACE_CAMERA_INTERVAL = 0.0
        self.w.faceid_service = mock.Mock()
        self.w._track_ident = mock.Mock()
        self.w._track_ident.identity.return_value = None
        self.w._track_ident.add.return_value = None
        self.rt = self.w._violation_runtime
        self.rt.set_running(True)
        self.events = []
        self.w.evidence_updated.connect(self.events.append)
        self.frame = np.full((720, 1280, 3), 90, np.uint8)

    def step(self, face, helmet=False, in_zone=True, tid=1):
        self.w.faceid_service.analyze.return_value = face
        p = {"track_id": tid, "box": list(BOX), "score": 0.9, "has_helmet": helmet, "track_confirmed": True}
        inside = self.w._check_violations([p] if in_zone else [])
        self.w._react(self.frame, inside, [p])

    def drain(self):
        self.rt.start_writer(1)
        self.rt.stop_writer()
        _app.processEvents()
        return [dict(r) for r in self.db._conn().execute("SELECT * FROM violations")]

    def test_approaching_person_improves_the_same_event(self):
        self.step(None)                                         # uzoqda: yuz ko'rinmaydi
        first = self.drain()[0]
        self.assertEqual(first["face_path"], "")
        self.step(sample(40), helmet=True, in_zone=False)       # zonadan chiqdi, shlem kiydi
        mid = self.drain()[0]
        self.assertTrue(Path(mid["face_path"]).is_file())
        self.step(sample(90), helmet=True)
        self.rt.flush_best_shots(live_ids=set())                # kadrdan chiqib ketdi
        rows = self.drain()
        self.assertEqual(len(rows), 1)                          # yangi hodisa yo'q
        last = rows[0]
        self.assertNotEqual(last["face_path"], mid["face_path"])
        self.assertFalse(Path(mid["face_path"]).exists())       # eski yaqin kadr o'chdi
        self.assertEqual(len(list((self.dir / "v").glob("face_*.jpg"))), 1)
        for k in ("crop_path", "full_path"):                    # asl dalil joyida
            self.assertEqual(last[k], first[k])
            self.assertTrue(Path(last[k]).is_file())
        self.assertEqual([e["face_path"] for e in self.events], [mid["face_path"], last["face_path"]])

    def test_known_employee_still_gets_a_better_shot(self):
        self.step(None)
        self.w._track_ident.identity.return_value = mock.Mock(
            employee_id="7", employee_name="Ali", confidence=0.6)
        self.step(sample(70))
        self.assertTrue(self.drain()[0]["face_path"])

    def test_no_event_means_no_face_is_stored(self):
        self.step(sample(90), helmet=True)
        self.w.faceid_service.analyze.assert_not_called()
        self.rt.best_shot.start(5)                              # hodisasi saqlanmay qolgan odam
        self.rt.best_shot.offer(5, self.frame, BOX, sample(80))
        self.rt.flush_best_shots(everything=True)
        self.assertEqual(self.drain(), [])
        self.assertEqual(list((self.dir / "v").glob("*.jpg")), [])

    def test_late_identity_reaches_db_and_open_page(self):
        """Xodim hodisa hali navbatda turganda tanildi — ism yo'qolmaydi, ochiq sahifada ham chiqadi."""
        from app.ui.pages.violations_page import ViolationsPage
        self.step(None)
        self.w._track_ident.add.return_value = mock.Mock(
            matched=True, employee_id="002", employee_name="Ali Vali", confidence=0.6)
        self.step(sample(60))                                   # writer hali ishga tushmagan
        row = self.drain()[0]
        self.assertEqual((row["employee_id"], row["employee_name"]), ("002", "Ali Vali"))
        page = ViolationsPage(self.db, cfg=self.w.cfg._base)
        self.addCleanup(page.deleteLater)
        end = time.monotonic() + 5
        while (page._loading or not page._violations) and time.monotonic() < end:
            _app.processEvents()
        v = page._violations[0]
        v.update(employee_id=None, employee_name="", face_path="")   # sahifa hodisa payti ochilgan
        page._on_pick(v)
        self.assertEqual(page.detail.vals[5].text(), "Aniqlanmadi")
        for e in self.events:
            page.on_evidence(e)
        self.assertEqual(page.detail.vals[5].text(), "Ali Vali")
        self.assertEqual(page.detail._current_path(), row["face_path"])

    # ── Telegram ─────────────────────────────────────────────────────────
    def _telegram(self, fail_edit=0):
        """Soxta Telegram: haqiqiy so'rov ketmaydi. (worker, so'rovlar ro'yxati)"""
        from app.workers.notification_worker import NotificationWorker
        calls = []

        class Resp:
            def __init__(self, code):
                self.status_code = code

            def json(self):
                return {"result": {"message_id": 500 + len(calls)}, "description": "xato"}

        def post(url, data=None, files=None, timeout=None):
            method = url.rsplit("/", 1)[1]
            calls.append((method, dict(data), files["photo"][1] if files else None))
            n = sum(c[0] == "editMessageMedia" for c in calls)
            return Resp(500 if method == "editMessageMedia" and n <= fail_edit else 200)

        p = mock.patch("requests.post", side_effect=post)
        p.start()
        self.addCleanup(p.stop)
        cfg = mock.Mock(telegram_enabled=True, telegram_token="1:x", telegram_chat_ids=["11", "22"])
        nw = NotificationWorker(self.db, cfg)
        nw._running = True
        self.rt.notifier = object()
        return nw, calls

    def _jobs(self, channel):
        return [dict(r) for r in self.db._conn().execute(
            "SELECT * FROM notification_jobs WHERE channel=? ORDER BY id", (channel,))]

    def test_telegram_photo_is_replaced_once_without_new_message(self):
        nw, calls = self._telegram()
        self.step(None)
        self.drain()
        nw._drain_once()
        self.assertEqual([c[0] for c in calls], ["sendPhoto"] * 2)
        for px in (30, 45, 70):                                 # yaqinlashmoqda — hali tahrir yo'q
            self.step(sample(px))
        self.drain()
        self.assertEqual(self._jobs("telegram_edit"), [])
        self.rt.flush_best_shots(live_ids=set())                # ketdi — bitta yakuniy tahrir
        row = self.drain()[0]
        nw._drain_once()
        edits = [c for c in calls if c[0] == "editMessageMedia"]
        self.assertEqual([(c[1]["chat_id"], c[1]["message_id"]) for c in edits], [("11", 501), ("22", 502)])
        self.assertEqual({c[2] for c in edits}, {Path(row["face_path"]).read_bytes()})
        self.assertEqual(json.loads(edits[0][1]["media"])["caption"], calls[0][1]["caption"])
        self.assertEqual(sum(c[0].startswith("send") for c in calls), 2)
        self.assertEqual(self._jobs("telegram_edit")[0]["status"], "sent")

    def test_edit_waits_for_the_original_and_retries_only_failed_chat(self):
        nw, calls = self._telegram(fail_edit=1)
        self.step(None)
        self.step(sample(60))
        self.rt.flush_best_shots(live_ids=set())
        self.drain()
        edit = self._jobs("telegram_edit")[0]
        nw._process_job(edit)                                   # asl xabar hali ketmagan
        self.assertEqual(calls, [])
        nw._process_job(self._jobs("telegram")[0])
        nw._process_job(self._jobs("telegram_edit")[0])         # 11 — xato, 22 — almashdi
        nw._process_job(self._jobs("telegram_edit")[0])         # faqat 11 qayta
        self.assertEqual([c[1]["chat_id"] for c in calls if c[0] == "editMessageMedia"], ["11", "22", "11"])
        self.assertEqual(self._jobs("telegram_edit")[0]["status"], "sent")

    def test_no_edit_job_when_telegram_is_off(self):
        self.step(None)
        self.step(sample(60))
        self.rt.flush_best_shots(live_ids=set())
        self.drain()
        self.assertEqual(self._jobs("telegram_edit"), [])

    def test_standing_person_is_sent_after_settling(self):
        b = BestShot()
        b.start(1)
        b.offer(1, self.frame, BOX, sample(60))
        t = time.monotonic()
        self.assertEqual([s["notify"] for s in b.due(t + 1)], [False])
        self.assertEqual([(s["notify"], s["image"]) for s in b.due(t + 21)], [(True, None)])
        self.assertEqual(b.due(t + 60, live_ids=set()), [])      # qayta yuborilmaydi

    def test_images_disabled(self):
        self.w.cfg._base.set("save_violations", False)
        self.step(None)
        self.assertFalse(self.rt.best_shot.tracking(1))


if __name__ == "__main__":
    unittest.main()
