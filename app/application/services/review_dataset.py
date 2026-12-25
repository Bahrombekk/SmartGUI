"""Operator "noto'g'ri" degan hodisalar rasmlarini keyingi o'qitish uchun yig'adi.

training_data/notogri/
    kesim/   — toza kesim (chizmasiz): o'qitishga nomzod
    kadr/    — to'liq kadr. Unda qizil ramka CHIZILGAN — faqat odam ko'rishi uchun,
               o'qitishga berilmaydi (model ramkaga o'rganib qoladi)
    malumot/ — hodisa ma'lumoti (JSON)

Bular nomzod: avtomatik o'qitilmaydi, avval odam ko'rib tasdiqlaydi.
Papka violations/ dan tashqarida — eski fayllarni tozalash bunga tegmaydi.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from app.shared.paths import data_path

_META = ("id", "timestamp", "camera_id", "camera_name", "confidence", "track_id", "violation_type")


def _source(path) -> Path | None:
    if not path:
        return None
    p = Path(path)
    if not p.is_absolute():
        p = Path.cwd() / p
    return p if p.is_file() else None


def _copy(src: Path, dst: Path) -> None:
    """Yarim ko'chirilgan rasm qolmasin: avval .tmp, keyin almashtirish."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp")
    try:
        shutil.copyfile(src, tmp)
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)


class ReviewDataset:
    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root else data_path("training_data", "notogri")

    @staticmethod
    def _name(v: dict) -> str:
        # Kesim fayli nomi takrorlanmas (uuid bor); DB id esa baza qayta yaratilsa takrorlanadi
        return Path(str(v.get("crop_path") or "")).stem.removeprefix("crop_")

    def _targets(self, name: str) -> tuple[Path, Path, Path]:
        return (self.root / "kesim" / f"{name}.jpg", self.root / "kadr" / f"{name}.jpg",
                self.root / "malumot" / f"{name}.json")

    def add(self, v: dict) -> bool:
        """Rasmlarni nusxalaydi. Kesim topilmasa — False. Disk xatosi — OSError."""
        crop = _source(v.get("crop_path"))
        if crop is None:
            return False
        t_crop, t_full, t_meta = self._targets(self._name(v))
        _copy(crop, t_crop)
        full = _source(v.get("full_path"))
        if full is not None:
            _copy(full, t_full)
        t_meta.parent.mkdir(parents=True, exist_ok=True)
        t_meta.write_text(json.dumps({k: v.get(k) for k in _META}, ensure_ascii=False, indent=1),
                          encoding="utf-8")
        return True

    def remove(self, v: dict) -> None:
        """Qaror bekor qilindi — faqat shu yerdagi nusxalar o'chadi, asl dalil rasmlari qoladi."""
        name = self._name(v)
        if name:
            for p in self._targets(name):
                p.unlink(missing_ok=True)
