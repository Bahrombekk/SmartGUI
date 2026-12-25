""""O'xshashlarini top": chapda tanlangan odam, o'ngda o'sha kundagi o'xshash hodisalar."""
from __future__ import annotations

import logging

from PyQt6.QtCore import QEvent, QRectF, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QImage, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QScrollArea, QVBoxLayout, QWidget

from app.application.services.similar_search import Cancelled, level
from app.ui import fz
from app.ui.async_task import run_async
from app.ui.pages.violations_page import _abs, _ImgLoader, _ts_dt
from app.ui.widgets.frameless import FramedDialog
from app.ui.widgets.review_dialog import _Picture, _Progress

_log = logging.getLogger(__name__)
_CELL_W, _CELL_H, _GAP, _TEXT_H = 150, 268, 12, 58
_COLORS = {"Juda o‘xshash": fz.GREEN, "O‘xshash": fz.ACCENT}


class _Hit(QWidget):
    clicked = pyqtSignal()

    def __init__(self, v: dict, score: float, parent=None):
        super().__init__(parent)
        self.v, self.level = v, level(score)
        self._path = str(_abs(v.get("crop_path") or "") or "")
        self._img = _ImgLoader.get().request(self._path, "thumb")
        self._hover = False
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def on_loaded(self, path: str, img: QImage):
        if path == self._path:
            self._img = img
            self.update()

    def enterEvent(self, e):
        self._hover = True
        self.update()

    def leaveEvent(self, e):
        self._hover = False
        self.update()

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        W, ih = self.width(), self.height() - _TEXT_H
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(self.rect()), 10, 10)
        p.setClipPath(clip)
        p.fillRect(self.rect(), QColor(fz.CARD))
        p.fillRect(QRectF(0, 0, W, ih), QColor(fz.BG))
        if self._img is not None and not self._img.isNull():
            w, h = self._img.width(), self._img.height()
            s = min(W / w, ih / h)
            p.drawImage(QRectF((W - w * s) / 2, (ih - h * s) / 2, w * s, h * s), self._img)
        d = _ts_dt(self.v)
        left = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        p.setFont(fz.qfont(12, 600))
        p.setPen(QColor(_COLORS.get(self.level, fz.TEXT2)))
        p.drawText(QRectF(10, ih + 8, W - 20, 18), left, self.level)
        p.setFont(fz.qfont(12, 400, mono=True))
        p.setPen(QColor(fz.TEXT2))
        tm = d.strftime("%H:%M") if d else ""
        tw = p.fontMetrics().horizontalAdvance(tm)
        p.drawText(QRectF(W - 10 - tw, ih + 30, tw + 2, 18), left, tm)
        p.setFont(fz.qfont(12, 500))
        p.setPen(QColor(fz.TEXT))
        room = W - 28 - tw
        name = p.fontMetrics().elidedText(str(self.v.get("camera_name") or "Kamera"),
                                          Qt.TextElideMode.ElideRight, int(room))
        p.drawText(QRectF(10, ih + 30, room, 18), left, name)
        p.setClipping(False)
        p.setPen(QPen(QColor(fz.ACCENT if self._hover else fz.BORDER), 1))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 10, 10)
        p.end()


class SimilarDialog(FramedDialog):
    _progress = pyqtSignal(int, int)

    def __init__(self, v: dict, search, db, parent=None):
        """search — SimilarSearch (yoki shu interfeysdagi obyekt)."""
        super().__init__(parent, resizable=True)
        self.setWindowTitle("O‘xshash odamlar")
        self.setModal(True)
        self._closed = False
        self.hits: list[_Hit] = []
        self._path = str(_abs(v.get("crop_path") or "") or "")
        self._loader = _ImgLoader.get()
        self._loader.loaded.connect(self._on_img)

        lay = QHBoxLayout(self.body)
        lay.setContentsMargins(20, 14, 20, 18)
        lay.setSpacing(18)
        side = QVBoxLayout()
        side.setSpacing(8)
        d = _ts_dt(v)
        self.pic = _Picture()
        self.pic.setFixedWidth(250)
        side.addWidget(fz.label("Qidirilayotgan odam", 13, 600, fz.TEXT))
        side.addWidget(self.pic, 1)
        side.addWidget(fz.label(v.get("camera_name") or "Kamera", 13, 500, fz.TEXT))
        side.addWidget(fz.label(d.strftime("%d.%m.%Y %H:%M:%S") if d else "", 12, 400, fz.TEXT2, mono=True))
        lay.addLayout(side)

        right = QVBoxLayout()
        right.setSpacing(8)
        self.status = fz.label("Qidirilmoqda…", 13, 600, fz.TEXT)
        self.note = fz.label("Shu kundagi hodisalar ko‘rinishi solishtirilmoqda. Birinchi marta uzoqroq davom etadi.",
                             12, 400, fz.TEXT2)
        self.note.setWordWrap(True)
        self.bar = _Progress()
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setStyleSheet("QScrollArea, QScrollArea > QWidget > QWidget { background:transparent; border:none; }")
        self.host = QWidget()
        self.scroll.setWidget(self.host)
        self.scroll.viewport().installEventFilter(self)     # aylantirish chizig'i chiqsa joy torayadi
        for w in (self.status, self.note, self.bar):
            right.addWidget(w)
        right.addWidget(self.scroll, 1)
        lay.addLayout(right, 1)

        win = parent.window() if parent is not None else None
        size = win.size() if win is not None else self.screen().availableSize()
        self.resize(max(860, int(size.width() * 0.8)), max(560, int(size.height() * 0.85)))
        self._show_query()
        self._loader.request(self._path, "review")
        self._progress.connect(self._on_progress)
        run_async(self, lambda: search.search(db, v, self._report, lambda: self._closed), self._on_found, self._on_error)

    def _report(self, done: int, total: int):
        """Fon thread'idan chaqiriladi; oyna yopilgan bo'lsa signal yuborilmaydi."""
        if not self._closed:
            self._progress.emit(done, total)

    def _on_progress(self, done: int, total: int):
        self.bar.set_value(done / total if total else 0)
        self.status.setText(f"Qidirilmoqda… {done} / {total}")

    def _on_found(self, found: list):
        if self._closed:
            return
        self.bar.hide()
        if not found:
            self.status.setText("Shu kunda o‘xshash hodisa topilmadi")
            self.note.setText("Kiyim har kuni almashadi, shuning uchun faqat shu kun ichida qidiriladi.")
            return
        self.status.setText(f"{len(found)} ta o‘xshash hodisa")
        self.note.setText("Bu taxmin: kiyim va gavda bo‘yicha topilgan. Bir xil kiyingan boshqa odam ham chiqishi mumkin, "
                          "rasmni ochib tekshiring.")
        for i, (v, score) in enumerate(found):
            h = _Hit(v, score, self.host)
            h.clicked.connect(lambda i=i: self._open(i))
            h.show()
            self.hits.append(h)
        self._place()

    def _on_error(self, exc):
        if self._closed or isinstance(exc, Cancelled):
            return
        self.bar.hide()
        if isinstance(exc, ValueError):
            self.status.setText(str(exc))
            self.note.setText("Eski rasmlar tozalangan bo‘lishi mumkin.")
            return
        _log.error("O'xshashlarni qidirishda xato: %s", exc, exc_info=exc)
        self.status.setText("Qidiruv bajarilmadi")
        self.note.setText(f"Batafsil: logs/smartgui.log ({type(exc).__name__})")

    def _open(self, i: int):
        from app.ui.widgets.image_viewer import ImageViewer, event_page
        ImageViewer([event_page(h.v) for h in self.hits], i, self).exec()

    def _place(self):
        w = self.scroll.viewport().width()
        cols = max(1, (w + _GAP) // (_CELL_W + _GAP))
        cw = (w - _GAP * (cols - 1)) / cols
        for i, h in enumerate(self.hits):
            r, c = divmod(i, cols)
            h.setGeometry(int(c * (cw + _GAP)), r * (_CELL_H + _GAP), int(cw), _CELL_H)
        self.host.setMinimumHeight(((len(self.hits) + cols - 1) // cols) * (_CELL_H + _GAP))

    def eventFilter(self, obj, ev):
        if ev.type() == QEvent.Type.Resize and obj is self.scroll.viewport():
            self._place()
        return super().eventFilter(obj, ev)

    def _show_query(self):
        img = self._loader.cached(self._path, "review") if self._path else None
        self.pic.set_image(img, "Yuklanmoqda…" if self._path else "Rasm topilmadi")

    def _on_img(self, path: str, img: QImage, kind: str):
        if kind == "review" and path == self._path:
            self.pic.set_image(img, "Rasm topilmadi")
        elif kind == "thumb":
            for h in self.hits:
                h.on_loaded(path, img)

    def done(self, r):
        self._closed = True             # fondagi qidiruv keyingi bo'lakda to'xtaydi
        try:
            self._loader.loaded.disconnect(self._on_img)
        except TypeError:
            pass
        super().done(r)
