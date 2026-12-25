"""Taqiqlangan vaqt: odam — xavfsizlik hodisasi, "shlemsiz" emas."""
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np  # noqa: E402
from PyQt6.QtCore import QTime  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

from app.application.services import violation_runtime as vr  # noqa: E402
from app.config.settings_manager import CameraConfigProxy, ConfigManager  # noqa: E402
from app.domain import curfew  # noqa: E402
from app.domain.violation_types import AFTER_HOURS, NO_HELMET  # noqa: E402
from app.infrastructure.persistence.sqlite_db import ViolationsDB  # noqa: E402
from app.workers.detection_worker import DetectionWorker  # noqa: E402
from app.workers.notification_worker import NotificationWorker  # noqa: E402

_app = QApplication.instance() or QApplication(sys.argv)


def _t(h, m=0):
    return datetime(2026, 12, 24, h, m)


class WindowTests(unittest.TestCase):
    def test_over_midnight(self):
        inside = [(22, 0), (23, 59), (0, 0), (4, 59)]
        outside = [(5, 0), (12, 0), (21, 59)]
        self.assertTrue(all(curfew.in_window("22:00", "05:00", _t(*x)) for x in inside))
        self.assertFalse(any(curfew.in_window("22:00", "05:00", _t(*x)) for x in outside))

    def test_same_day_equal_and_bad_values(self):
        self.assertTrue(curfew.in_window("12:00", "13:00", _t(12, 30)))
        self.assertFalse(curfew.in_window("12:00", "13:00", _t(13)))
        self.assertTrue(curfew.in_window("08:00", "08:00", _t(3)))
        for bad in ("", None, "25:00", "aa:bb"):
            self.assertFalse(curfew.in_window(bad, "05:00", _t(23)))


class CurfewFlowTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name)
        path = self.dir / "settings.json"
        path.write_text(json.dumps({
            "after_hours_enabled": True, "after_hours_start": "00:00", "after_hours_end": "00:00",
            "confirmation_threshold": 3, "violations_dir": str(self.dir / "v"),
            "cameras": [{"id": 1, "name": "Darvoza", "rtsp_url": "x", "department_id": 1}]}), encoding="utf-8")
        self.cfg = ConfigManager(str(path))
        self.db = ViolationsDB(str(self.dir / "t.db"))
        self.worker = DetectionWorker(CameraConfigProxy(self.cfg, self.cfg.get_cameras()[0]), self.db)
        self.rt = self.worker._violation_runtime
        self.frame = np.zeros((400, 800, 3), np.uint8)

    @staticmethod
    def _person(tid=1, x=100, helmet=False, **kw):
        return {"track_id": tid, "box": [x, 100, x + 50, 250], "score": 0.9, "has_helmet": helmet, **kw}

    def _run(self, *persons, frames=3):
        for _ in range(frames):
            ps = self.worker._check_violations([dict(p) for p in persons])
            for p in ps:
                if p["is_new_violation"]:
                    self.worker._handle_violation(self.frame, p, p["violation_type"])
        return ps

    def _saved(self):
        self.rt.start_writer(1)
        self.rt.stop_writer()
        return [dict(r) for r in self.db._conn().execute("SELECT * FROM violations ORDER BY id")]

    def test_person_is_security_event_not_no_helmet(self):
        self.rt.notifier, self.rt.backend = object(), object()
        self._run(self._person(helmet=False), frames=10)
        rows = self._saved()
        self.assertEqual([r["violation_type"] for r in rows], [AFTER_HOURS])
        self.assertEqual(self.db.get_today_count("no_helmet"), 0)
        self.assertEqual((self.rt.camera_today, self.rt.today_count, self.db.get_today_count(),
                          self.db.get_today_count_for_camera(1, "Darvoza")), (0, 0, 0, 0))
        self.assertEqual(self.db.get_today_counts_by_camera(), {})          # shlem statistikasi toza
        self.assertEqual(sum(h["count"] for h in self.db.get_hourly_counts()), 0)
        # Telegramga bitta xabar, backend'ga (shu jumladan backfill bilan) — hech narsa
        jobs = self.db.get_pending_notification_jobs()
        self.assertEqual([j["channel"] for j in jobs], ["telegram"])
        self.assertEqual(self.db.get_unsynced_violations(), [])
        payload = jobs[0]["payload"]
        payload = json.loads(payload) if isinstance(payload, str) else payload
        text = NotificationWorker._caption(payload)
        self.assertIn("XAVFSIZLIK", text)
        self.assertIn("Darvoza", text)
        self.assertNotIn("hlem", text)

    def test_helmeted_person_is_also_reported(self):
        self._run(self._person(helmet=True))
        self.assertEqual(len(self._saved()), 1)

    def test_no_spam_from_one_camera(self):
        self._run(self._person(1), self._person(2, x=500), frames=6)       # ikki odam birga
        self._run(self._person(3, x=700), frames=6)                          # yangi ID
        self.assertEqual(len(self._saved()), 1)
        self.rt._after_hours_last = time.monotonic() - 5 * 60 - 1            # oraliq o'tdi
        self._run(self._person(4, x=300), frames=6)
        self.assertEqual(len(self._saved()), 2)

    def test_unconfirmed_and_coasting_are_ignored(self):
        self._run(self._person(1, track_confirmed=False), self._person(2, x=500, coasting=True), frames=8)
        self.assertEqual(self._saved(), [])

    def test_disabled_camera_and_outside_window_check_helmet(self):
        self.cfg.set("after_hours_off_cameras", [1])
        self.assertEqual(self._run(self._person())[0]["violation_type"], NO_HELMET)
        self.cfg.set("after_hours_off_cameras", [])
        self.assertEqual(self._run(self._person())[0]["violation_type"], AFTER_HOURS)      # restartsiz
        self.cfg.set("after_hours_enabled", False)
        self.assertEqual(self._run(self._person())[0]["violation_type"], NO_HELMET)

    def test_failed_save_is_retried(self):
        with mock.patch.object(self.rt.violation_service, "register_violation", side_effect=OSError("disk")):
            self._run(self._person())
            self._saved()
        self._run(self._person(x=600), frames=1)
        self.assertEqual(len(self._saved()), 1)

    def test_settings_page_round_trip(self):
        from app.ui.pages.settings_page import SettingsPage
        page = SettingsPage(self.cfg)
        self.addCleanup(page.deleteLater)
        page._load_values()
        page._ah_from.setTime(QTime(22, 0))
        page._ah_to.setTime(QTime(5, 0))
        self.assertIn("7 soat", page._ah_row.desc.text())
        page._toggle_curfew_camera(1, False)
        restarts = []
        page.settings_saved.connect(lambda: restarts.append(1))
        page._save()
        again = ConfigManager(str(self.cfg.settings_file))
        self.assertEqual((again.get("after_hours_start"), again.get("after_hours_end"),
                          again.get("after_hours_off_cameras")), ("22:00", "05:00", [1]))
        self.assertEqual(restarts, [])


if __name__ == "__main__":
    unittest.main()
