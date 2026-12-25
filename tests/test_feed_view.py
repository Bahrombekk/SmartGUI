"""Kuzatuv ko'rinishlarida kadr chetlari kesilmasligi kerak."""
import os
import sys
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtGui import QColor, QImage, QPainter  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

from app.ui.pages.cameras_page import FeedView  # noqa: E402

_app = QApplication.instance() or QApplication(sys.argv)


class FeedViewTests(unittest.TestCase):
    def _top_marker_visible(self, cover: bool) -> bool:
        img = QImage(1920, 1080, QImage.Format.Format_RGB888)
        img.fill(QColor("blue"))
        p = QPainter(img)
        p.fillRect(900, 0, 120, 60, QColor("red"))      # kadr tepasidagi "odam"
        p.end()
        v = FeedView(radius=0, cover=cover)
        v.resize(1210, 475)                              # keng oyna
        v.set_frame(img)
        out = v.grab().toImage()
        x = out.width() // 2
        return any(out.pixelColor(x, y).red() > 200 for y in range(out.height()))

    def test_full_frame_visible(self):
        self.assertTrue(self._top_marker_visible(False))
        self.assertFalse(self._top_marker_visible(True))

    def test_zone_mapping_follows_frame(self):
        v = FeedView(cover=False)
        v.resize(1210, 475)
        v._src_size = (1920, 1080)
        a, b = v.map_norm(0, 0), v.map_norm(1, 1)
        self.assertAlmostEqual(a.y(), 0)
        self.assertAlmostEqual(b.y(), 475)
        self.assertAlmostEqual((b.x() - a.x()) / 475, 16 / 9)

    def test_big_views_do_not_crop(self):
        from app.ui.pages.dashboard.page import _LiveCard
        self.assertFalse(_LiveCard().feed._cover)


if __name__ == "__main__":
    unittest.main()
