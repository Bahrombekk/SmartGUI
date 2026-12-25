"""Model ro'yxati: v5 tanlanganda kirish o'lchami 1280 ga o'tadi, chiqilganda qaytadi."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication  # noqa: E402

from app.config.settings_manager import (  # noqa: E402
    DEFAULT_MODEL_PATH, MODEL_PRESETS, PRESET_IMGSZ, ConfigManager,
)
from app.ui.pages.settings_page import SettingsPage  # noqa: E402

NAMES = [n for n, _, _ in MODEL_PRESETS]
PATHS = {n: p for n, p, _ in MODEL_PRESETS}
_app = QApplication.instance() or QApplication(sys.argv)


class ModelPresetTests(unittest.TestCase):
    def _page(self, model: str, imgsz: int) -> SettingsPage:
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = Path(d.name) / "settings.json"
        path.write_text(json.dumps({"model_path": PATHS[model], "yolo_imgsz": imgsz}), encoding="utf-8")
        page = SettingsPage(ConfigManager(str(path)))
        page._load_values()
        self.addCleanup(page.deleteLater)
        return page

    @staticmethod
    def _pick(page, name):
        page._on_model_preset(NAMES.index(name))

    def test_default_model_unchanged(self):
        self.assertTrue(DEFAULT_MODEL_PATH.endswith("helmet_v4.pt"))
        self.assertEqual(PRESET_IMGSZ[PATHS["v5"]], 1280)

    def test_v5_switches_size_and_back(self):
        page = self._page("Sarbon yengil", 640)
        self._pick(page, "v5")
        self.assertEqual(page._model_path.text(), PATHS["v5"])
        self.assertEqual(page._seg_value("yolo_imgsz"), 1280)
        self._pick(page, "v4")
        self.assertEqual(page._seg_value("yolo_imgsz"), 640)

    def test_leaving_saved_v5_uses_default(self):
        page = self._page("v5", 1280)
        self._pick(page, "v4")
        self.assertEqual(page._seg_value("yolo_imgsz"), 1024)

    def test_other_presets_keep_user_size(self):
        page = self._page("v4", 1280)
        self._pick(page, "YOLO26n")
        self.assertEqual(page._seg_value("yolo_imgsz"), 1280)

    def test_warmup_uses_same_max_det(self):
        """YOLO26 max_det'ni birinchi chaqiruvda qotiradi — isitish uni kamaytirmasin."""
        from app.workers import camera_service as cs
        calls = []

        class _Model:
            names = {0: "person"}

            def predict(self, frames, **kw):
                calls.append(kw["max_det"])

        group = cs.DetectorGroup.__new__(cs.DetectorGroup)
        group.model, group.device, group.group_id = _Model(), "cpu", 0
        group.confidence, group.imgsz, group.half, group._is_engine = 0.5, 640, False, False
        group._warmup()
        self.assertEqual(calls, [cs.MAX_DET])


if __name__ == "__main__":
    unittest.main()
