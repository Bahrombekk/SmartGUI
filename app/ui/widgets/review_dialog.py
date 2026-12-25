"""Tez ko'rib chiqish: hodisalar bittalab, klaviatura bilan baholanadi.

→ to'g'ri (shlemsiz) · ← noto'g'ri · Space o'tkazish · Backspace orqaga · Esc yopish.
Har qaror darhol bazaga yoziladi — oyna istalgan payt yopilsa ham yo'qolmaydi.
"""
from __future__ import annotations

from PyQt6.QtCore import QRectF, Qt, QUrl
from PyQt6.QtGui import QColor, QDesktopServices, QImage, QPainter, QPainterPath
from PyQt6.QtWidgets import QHBoxLayout, QStackedLayout, QVBoxLayout, QWidget

from app.domain.violation_types import is_after_hours, short_label
from app.ui import fz
from app.ui.pages.violations_page import _abs, _ImgLoader, _ts_dt
from app.ui.widgets.frameless import FramedDialog, dialog_footer

_PREFETCH = 3


class _Picture(QWidget):
    """Rasmni nisbatini saqlab, maydonga sig'dirib chizadi."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._img: QImage | None = None
        self._note = ""

    def set_image(self, img: QImage | None, note: str = ""):
        self._img, self._note = img, note
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        area = QRectF(self.rect())
        clip = QPainterPath()
        clip.addRoundedRect(area, 8, 8)
        p.setClipPath(clip)
        p.fillRect(area, QColor(fz.BG))
        if self._img is not None and not self._img.isNull():
            w, h = self._img.width(), self._img.height()
            s = min(area.width() / w, area.height() / h)
            p.drawImage(QRectF((area.width() - w * s) / 2, (area.height() - h * s) / 2, w * s, h * s), self._img)
        else:
            p.setFont(fz.qfont(13, 400))
            p.setPen(QColor(fz.MUTED))
            p.drawText(area, Qt.AlignmentFlag.AlignCenter, self._note)
        p.end()


class _Progress(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(4)
        self._v = 0.0

    def set_value(self, v: float):
        self._v = max(0.0, min(1.0, v))
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(fz.RAISED))
        p.fillRect(QRectF(0, 0, self.width() * self._v, self.height()), QColor(fz.ACCENT))
        p.end()


class ReviewDialog(FramedDialog):
    def __init__(self, rows: list[dict], apply, dataset_dir, scope: str = "", parent=None):
        """apply(v, status) -> bool: holatni saqlaydi (xatoni o'zi ko'rsatadi)."""
        super().__init__(parent, resizable=True)
        self._rows = rows
        self._apply = apply
        self._dir = dataset_dir
        self._i = 0
        self._undo: list[tuple[str | None, str]] = []     # (oldingi holat | None = o'tkazildi, yangi holat)
        self.setWindowTitle("Tez ko‘rib chiqish" + (f" · {scope}" if scope else ""))
        self.setModal(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._build()
        self._loader = _ImgLoader.get()
        self._loader.loaded.connect(self._on_img)
        self._show()

    def _build(self):
        outer = QVBoxLayout(self.body)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.bar = _Progress()
        outer.addWidget(self.bar)

        host = QWidget()
        self._stack = QStackedLayout(host)
        outer.addWidget(host, 1)

        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(20, 14, 20, 14)
        lay.setSpacing(12)
        top = QHBoxLayout()
        self.info = fz.label("", 13, 500, fz.TEXT)
        self.count = fz.label("", 13, 500, fz.TEXT2, mono=True)
        top.addWidget(self.info, 1)
        top.addWidget(self.count)
        lay.addLayout(top)
        pics = QHBoxLayout()
        pics.setSpacing(12)
        self.full, self.crop = _Picture(), _Picture()
        pics.addWidget(self.full, 5)
        pics.addWidget(self.crop, 3)
        lay.addLayout(pics, 1)
        self._stack.addWidget(page)

        end = QWidget()
        el = QVBoxLayout(end)
        el.setSpacing(10)
        el.addStretch(1)
        self.end_title = fz.label("", 19, 600, fz.TEXT)
        self.end_text = fz.label("", 13, 400, fz.TEXT2)
        self.end_share = fz.label("", 13, 600, fz.TEXT)
        for w in (self.end_title, self.end_text, self.end_share):
            w.setAlignment(Qt.AlignmentFlag.AlignCenter)
            el.addWidget(w)
        self.b_dir = fz.Button("Yig‘ilgan rasmlar papkasi", "ghost", icon="file", h=34)
        self.b_dir.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._dir))))
        el.addWidget(self.b_dir, 0, Qt.AlignmentFlag.AlignHCenter)
        el.addStretch(1)
        self._stack.addWidget(end)

        footer, btns = dialog_footer()
        self.b_back = fz.Button("Orqaga  ⌫", "subtle", h=36)
        self.b_skip = fz.Button("O‘tkazish  Space", "ghost", h=36)
        self.b_no = fz.Button("←  Noto‘g‘ri signal", "danger", h=36, pad=20)
        self.b_ok = fz.Button("To‘g‘ri, shlemsiz  →", "primary", h=36, pad=20)
        self.b_back.clicked.connect(self.back)
        self.b_skip.clicked.connect(self.skip)
        self.b_no.clicked.connect(lambda: self.decide("rejected"))
        self.b_ok.clicked.connect(lambda: self.decide("confirmed"))
        btns.insertWidget(0, self.b_back)
        for b in (self.b_skip, self.b_no, self.b_ok):
            btns.addWidget(b)
        outer.addWidget(footer)

    # ── holat ──
    @staticmethod
    def _paths(v: dict) -> tuple[str, str]:
        full, crop = _abs(v.get("full_path") or ""), _abs(v.get("crop_path") or "")
        return str(full or ""), str(crop or "")

    def _tally(self) -> tuple[int, int, int]:
        new = [n for old, n in self._undo if old is not None]
        return new.count("confirmed"), new.count("rejected"), len(self._undo) - len(new)

    def _can_decide(self) -> bool:
        """Rasm ekranga chiqmaguncha qaror qabul qilinmaydi (ko'rmasdan baholanmasin)."""
        return self._i < len(self._rows) and any(
            p and (img := self._loader.cached(p, "review")) is not None and not img.isNull()
            for p in self._paths(self._rows[self._i]))

    def _show(self):
        n = len(self._rows)
        self.bar.set_value(self._i / n if n else 1)
        done = self._i >= n
        self.b_back.setEnabled(bool(self._undo))
        self._stack.setCurrentIndex(1 if done else 0)
        for b in (self.b_skip, self.b_no, self.b_ok):
            b.setVisible(not done)
        if done:
            ok, bad, skipped = self._tally()
            self.end_title.setText("Hammasi ko‘rib chiqildi")
            self.end_text.setText(f"To‘g‘ri: {ok} · Noto‘g‘ri: {bad} · O‘tkazildi: {skipped}")
            self.end_share.setText(f"To‘g‘ri signallar ulushi: {ok * 100 / (ok + bad):.0f}%" if ok + bad else "")
            self.b_dir.setVisible(self._dir.exists())
            return
        v = self._rows[self._i]
        d = _ts_dt(v)
        conf = v.get("confidence")
        self.info.setText(" · ".join(x for x in (
            short_label(v), v.get("camera_name") or "—", d.strftime("%d.%m.%Y %H:%M:%S") if d else "",
            f"ishonch {float(conf):.2f}" if conf is not None else "") if x))
        self.b_ok.setText("To‘g‘ri, odam bor  →" if is_after_hours(v) else "To‘g‘ri, shlemsiz  →")
        self.count.setText(f"{self._i + 1} / {n}")
        for row in self._rows[self._i:self._i + 1 + _PREFETCH]:
            for p in self._paths(row):
                self._loader.request(p, "review")
        self._render()

    def _render(self):
        if self._i >= len(self._rows):
            return
        for w, p in zip((self.full, self.crop), self._paths(self._rows[self._i])):
            img = self._loader.cached(p, "review") if p else None
            broken = not p or (img is not None and img.isNull())
            w.set_image(img, "Rasm topilmadi" if broken else "Yuklanmoqda…")
        can = self._can_decide()
        self.b_ok.setEnabled(can)
        self.b_no.setEnabled(can)

    def _on_img(self, path: str, _img: QImage, kind: str):
        if kind == "review" and self._i < len(self._rows) and path in self._paths(self._rows[self._i]):
            self._render()

    # ── amallar ──
    def decide(self, status: str):
        if not self._can_decide():
            return
        v = self._rows[self._i]
        old = v.get("review_status") or "new"
        if self._apply(v, status):
            self._undo.append((old, status))
            self._i += 1
            self._show()

    def skip(self):
        if self._i < len(self._rows):
            self._undo.append((None, ""))
            self._i += 1
            self._show()

    def back(self):
        if not self._undo:
            return
        old, _ = self._undo[-1]
        if old is not None and not self._apply(self._rows[self._i - 1], old):
            return
        self._undo.pop()
        self._i -= 1
        self._show()

    def keyPressEvent(self, e):
        act = {Qt.Key.Key_Right: lambda: self.decide("confirmed"), Qt.Key.Key_Left: lambda: self.decide("rejected"),
               Qt.Key.Key_Space: self.skip, Qt.Key.Key_Backspace: self.back}.get(e.key())
        if act is None:
            super().keyPressEvent(e)
        elif not e.isAutoRepeat():          # tugma bosib turilsa hodisalar ketma-ket baholanib ketmasin
            act()

    def done(self, r):
        try:
            self._loader.loaded.disconnect(self._on_img)
        except TypeError:
            pass
        super().done(r)
