"""Katta rasm oynasi: chapda to'liq kamera kadri, o'ngda odamning yaqin kadri.

← → hodisalar bo'ylab yurish · Esc yopish · rasmga bosish — faqat o'shani katta ko'rish / qaytish.
"""
from __future__ import annotations

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import QHBoxLayout, QVBoxLayout, QWidget

from app.domain.violation_types import short_label
from app.ui import fz
from app.ui.pages.violations_page import _abs, _ImgLoader, _ts_dt
from app.ui.widgets.frameless import FramedDialog
from app.ui.widgets.review_dialog import _Picture


class _ClickPicture(_Picture):
    clicked = pyqtSignal()

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()


def event_page(v: dict) -> dict:
    """Hodisa → bitta sahifa: sarlavha, to'liq kadr va eng yaxshi yaqin kadr."""
    d = _ts_dt(v)
    conf = v.get("confidence")
    full = _abs(v.get("full_path") or "")
    near = _abs(v.get("face_path") or "") or _abs(v.get("crop_path") or "")
    return {"title": " · ".join(x for x in (
                v.get("camera_name") or "Kamera", short_label(v), str(v.get("employee_name") or "").strip(),
                d.strftime("%d.%m.%Y %H:%M:%S") if d else "",
                f"ishonch {float(conf):.2f}" if conf is not None else "") if x),
            "paths": [str(p) for p in (full, near) if p]}


def photo_page(path: str, title: str) -> dict:
    return {"title": title, "paths": [str(p) for p in (_abs(path),) if p]}


class ImageViewer(FramedDialog):
    def __init__(self, pages: list[dict], index: int = 0, parent=None):
        super().__init__(parent, resizable=True)
        self.setWindowTitle("Rasmni ko‘rish")
        self._pages = pages
        self._i = max(0, min(index, len(pages) - 1))
        self._solo: int | None = None          # faqat shu rasm ko'rsatilmoqda
        self._loader = _ImgLoader.get()
        self._loader.loaded.connect(self._on_img)

        self.setModal(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        lay = QVBoxLayout(self.body)
        lay.setContentsMargins(20, 12, 20, 18)
        lay.setSpacing(12)
        top = QHBoxLayout()
        top.setSpacing(8)
        self.info = fz.label("", 13, 500, fz.TEXT)
        self.count = fz.label("", 13, 500, fz.TEXT2, mono=True)
        self.b_prev = fz.Button("←  Oldingi", "ghost", h=30)
        self.b_next = fz.Button("Keyingi  →", "ghost", h=30)
        for b in (self.b_prev, self.b_next):
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)     # ← → doim oynaga tushsin
        self.b_prev.clicked.connect(lambda: self.go(-1))
        self.b_next.clicked.connect(lambda: self.go(1))
        top.addWidget(self.info, 1)
        for w in (self.count, self.b_prev, self.b_next):
            top.addWidget(w)
            w.setVisible(len(pages) > 1)
        lay.addLayout(top)
        row = QHBoxLayout()
        row.setSpacing(12)
        self.pics = [_ClickPicture(), _ClickPicture()]
        for k, (p, stretch) in enumerate(zip(self.pics, (5, 2))):
            p.clicked.connect(lambda k=k: self._toggle_solo(k))
            row.addWidget(p, stretch)
        lay.addLayout(row, 1)

        win = parent.window() if parent is not None else None
        size = win.size() if win is not None else self.screen().availableSize()
        self.resize(max(900, int(size.width() * 0.88)), max(560, int(size.height() * 0.9)))
        self._show()

    def go(self, step: int):
        if 0 <= self._i + step < len(self._pages):
            self._i += step
            self._solo = None
            self._show()

    def _toggle_solo(self, k: int):
        if len(self._paths()) > 1:
            self._solo = k if self._solo is None else None
            self._render()

    def _paths(self) -> list[str]:
        return self._pages[self._i]["paths"] if self._pages else []

    def _show(self):
        if self._pages:
            self.info.setText(self._pages[self._i]["title"])
        self.count.setText(f"{self._i + 1} / {len(self._pages)}")
        self.b_prev.setEnabled(self._i > 0)
        self.b_next.setEnabled(self._i + 1 < len(self._pages))
        for p in self._paths():
            self._loader.request(p, "review")
        self._render()

    def _render(self):
        paths = self._paths()
        for k, w in enumerate(self.pics):
            path = paths[k] if k < len(paths) else ""
            img = self._loader.cached(path, "review") if path else None
            broken = not path or (img is not None and img.isNull())
            w.set_image(img, "Rasm topilmadi" if broken else "Yuklanmoqda…")
            w.setVisible(self._solo == k if self._solo is not None else (bool(path) or k == 0))
            w.setCursor(Qt.CursorShape.PointingHandCursor if len(paths) > 1 else Qt.CursorShape.ArrowCursor)

    def _on_img(self, path: str, _img: QImage, kind: str):
        if kind == "review" and path in self._paths():
            self._render()

    def keyPressEvent(self, e):
        step = {Qt.Key.Key_Left: -1, Qt.Key.Key_Right: 1}.get(e.key())
        if step is None:
            super().keyPressEvent(e)
        else:
            self.go(step)

    def done(self, r):
        try:
            self._loader.loaded.disconnect(self._on_img)
        except TypeError:
            pass
        super().done(r)
