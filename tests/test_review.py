"""Tez ko'rib chiqish, "Noto'g'ri" filtri va o'qitish uchun rasm yig'ish."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import cv2  # noqa: E402
import numpy as np  # noqa: E402
from PyQt6.QtCore import QEvent, Qt  # noqa: E402
from PyQt6.QtGui import QKeyEvent  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

from app.application.services.review_dataset import ReviewDataset  # noqa: E402
from app.infrastructure.persistence.sqlite_db import ViolationsDB  # noqa: E402
from app.ui.pages.violations_page import ViolationsPage  # noqa: E402
from app.ui.widgets.review_dialog import ReviewDialog  # noqa: E402

_app = QApplication.instance() or QApplication(sys.argv)


def _wait(cond, sec=5.0):
    end = time.time() + sec
    while time.time() < end:
        _app.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return False


class ReviewTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name)
        self.db = ViolationsDB(str(self.dir / "t.db"))
        now = int(time.time())
        for i in range(3):
            paths = []
            for kind in ("crop", "full"):
                p = self.dir / f"{kind}_ev{i}.jpg"
                cv2.imwrite(str(p), np.full((60, 80, 3), 40 * i + 20, np.uint8))
                paths.append(str(p))
            # 2-hodisaning rasmlari yo'q (tozalangan)
            if i == 2:
                for p in paths:
                    os.remove(p)
            conn = self.db._conn()
            conn.execute("INSERT INTO violations (timestamp, track_id, crop_path, full_path, camera_name,"
                         " confidence, created_at) VALUES (?,?,?,?,?,?,?)",
                         (now - i, i, *paths, "Kamera", 0.8, "x"))
            conn.commit()
        self.page = ViolationsPage(self.db)
        self.page.dataset = ReviewDataset(self.dir / "yig")
        self.addCleanup(self.page.deleteLater)
        self.assertTrue(_wait(lambda: len(self.page._violations) == 3))

    def _status(self):
        return [r[0] for r in self.db._conn().execute(
            "SELECT COALESCE(review_status,'new') FROM violations ORDER BY id")]

    def _files(self):
        self.page._collector.submit(lambda: None).result()
        return sorted(p.relative_to(self.dir / "yig").as_posix() for p in (self.dir / "yig").rglob("*.*"))

    def _dialog(self):
        rows = [dict(v) for v in self.page._violations]
        dlg = ReviewDialog(rows, lambda v, st: self.page._apply_status(v, v.get("review_status") or "new", st),
                           self.page.dataset.root)
        self.addCleanup(dlg.deleteLater)
        return dlg

    @staticmethod
    def _key(dlg, key, repeat=False):
        QApplication.sendEvent(dlg, QKeyEvent(QEvent.Type.KeyPress, key, Qt.KeyboardModifier.NoModifier, "", repeat))

    def test_keyboard_flow_and_undo(self):
        dlg = self._dialog()
        self.assertTrue(_wait(dlg._can_decide))
        self._key(dlg, Qt.Key.Key_Left)
        self.assertEqual(self._status(), ["rejected", "new", "new"])
        self.assertEqual(self._files(), ["kadr/ev0.jpg", "kesim/ev0.jpg", "malumot/ev0.json"])
        self._key(dlg, Qt.Key.Key_Backspace)
        self.assertEqual(self._status(), ["new", "new", "new"])
        self.assertEqual(self._files(), [])
        self.assertTrue((self.dir / "crop_ev0.jpg").exists())          # asl dalil tegilmagan
        self._key(dlg, Qt.Key.Key_Left)
        self.assertTrue(_wait(dlg._can_decide))
        self._key(dlg, Qt.Key.Key_Right, repeat=True)                    # bosib turish hisobga olinmaydi
        self.assertEqual(dlg._i, 1)
        self._key(dlg, Qt.Key.Key_Right)
        self.assertEqual(self._status(), ["rejected", "confirmed", "new"])

    def test_no_decision_without_picture(self):
        dlg = self._dialog()
        self._key(dlg, Qt.Key.Key_Space)
        self._key(dlg, Qt.Key.Key_Space)
        self._key(dlg, Qt.Key.Key_Left)
        self.assertEqual((dlg._i, self._status()), (2, ["new"] * 3))
        self._key(dlg, Qt.Key.Key_Space)
        self.assertEqual(dlg._tally(), (0, 0, 3))
        self.assertEqual(dlg._stack.currentIndex(), 1)

    def test_failed_save_does_not_advance(self):
        dlg = self._dialog()
        self.assertTrue(_wait(dlg._can_decide))
        dlg._apply = lambda v, st: False
        self._key(dlg, Qt.Key.Key_Left)
        self.assertEqual((dlg._i, dlg._undo), (0, []))

    def test_rejected_filter_and_restore(self):
        page = self.page
        page._set_status(page._violations[0], "rejected")
        self.assertEqual(len(page._violations), 2)
        self.assertEqual((page._all_count(), page._counts["rejected"]), (2, 1))
        page._set_status_filter("rejected")
        self.assertTrue(_wait(lambda: not page._loading and len(page._violations) == 1))
        self.assertEqual(page._match_total(), 1)
        page._set_status(page._violations[0], "new")                     # xato bosilgan — qaytarish
        self.assertEqual((page._violations, page._all_count(), page._counts["rejected"]), ([], 3, 0))
        self.assertEqual(self._files(), [])
        page._set_status_filter("all")
        self.assertTrue(_wait(lambda: not page._loading and len(page._violations) == 3))


if __name__ == "__main__":
    unittest.main()
