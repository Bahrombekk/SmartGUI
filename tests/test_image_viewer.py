"""Rasm bosilganda katta oynada ochilishi (profil va hodisa tafsiloti)."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np  # noqa: E402
from PyQt6.QtCore import Qt  # noqa: E402
from PyQt6.QtTest import QTest  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

from app.infrastructure.persistence.file_storage import write_jpeg  # noqa: E402
from app.ui.pages.users_page import _Profile  # noqa: E402
from app.ui.pages.violations_page import _Detail  # noqa: E402
from app.ui.widgets import image_viewer as iv  # noqa: E402

_app = QApplication.instance() or QApplication(sys.argv)


def _wait(cond, sec=5):
    end = time.monotonic() + sec
    while not cond() and time.monotonic() < end:
        _app.processEvents()
        time.sleep(0.005)
    return cond()


class ViewerTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name)
        self.viols = []
        for i in range(5):
            v = {"id": i, "timestamp": time.time() - i, "camera_name": f"K{i}", "track_id": i, "confidence": 0.9}
            for key, w in (("full_path", 640), ("crop_path", 100), ("face_path", 80)):
                if key == "face_path" and i:
                    continue
                p = self.dir / f"{key}{i}.jpg"
                write_jpeg(p, np.full((360, w, 3), 40 * i, np.uint8))
                v[key] = str(p)
            self.viols.append(v)

    def test_navigation_solo_and_missing_files(self):
        Path(self.viols[4]["full_path"]).unlink()
        Path(self.viols[4]["crop_path"]).unlink()
        d = iv.ImageViewer([iv.event_page(v) for v in self.viols], 1)
        self.addCleanup(d.deleteLater)
        d.show()
        self.assertTrue(_wait(lambda: all(p._img is not None for p in d.pics)))
        self.assertIn("K1", d.info.text())
        QTest.keyClick(d, Qt.Key.Key_Left)
        self.assertEqual(d._paths(), [self.viols[0]["full_path"], self.viols[0]["face_path"]])
        QTest.keyClick(d, Qt.Key.Key_Left)                  # boshida to'xtaydi
        self.assertEqual(d._i, 0)
        QTest.mouseClick(d.pics[1], Qt.MouseButton.LeftButton)
        self.assertEqual([p.isVisible() for p in d.pics], [False, True])
        QTest.mouseClick(d.pics[1], Qt.MouseButton.LeftButton)
        self.assertEqual([p.isVisible() for p in d.pics], [True, True])
        d.go(4)
        self.assertEqual(d.pics[0]._note, "Rasm topilmadi")
        d.close()

    def test_profile_and_detail_clicks_open_the_right_picture(self):
        opened = []

        class Fake:
            def __init__(self, pages, index, parent):
                opened.append((pages[index]["paths"][0], len(pages)))

            def exec(self):
                return 0

        with mock.patch.object(iv, "ImageViewer", Fake):
            prof = _Profile()
            self.addCleanup(prof.deleteLater)
            from PyQt6.QtGui import QPixmap
            pm = QPixmap(10, 10)
            photos = [self.viols[2]["crop_path"], self.viols[3]["crop_path"]]
            prof.load({"id": 1, "first_name": "A", "last_name": "B"}, "", ("#111111", "#eeeeee"), self.viols,
                      photos, "—", "", lambda v: pm, lambda p: pm)
            QTest.mouseClick(prof.vrows[2], Qt.MouseButton.LeftButton)
            QTest.mouseClick(prof.slots[1], Qt.MouseButton.LeftButton)
            added = []
            prof.add_photos.connect(added.append)
            QTest.mouseClick(prof.slots[2], Qt.MouseButton.LeftButton)      # "+" — avvalgidek qo'shish
            QTest.mouseClick(prof.slots[3], Qt.MouseButton.LeftButton)      # bo'sh — hech narsa
            det = _Detail(None)
            self.addCleanup(det.deleteLater)
            det.load(self.viols[0], "new", [])
            self.assertTrue(_wait(lambda: det.ev._img is not None))
            QTest.mouseClick(det.ev, Qt.MouseButton.LeftButton)
        self.assertEqual(opened, [(self.viols[2]["full_path"], 5), (photos[1], 2), (self.viols[0]["full_path"], 1)])
        self.assertEqual(added, [1])


if __name__ == "__main__":
    unittest.main()
