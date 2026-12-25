"""Tanlangan hodisadagi odamga ko'rinishi o'xshash hodisalarni topish.

Faqat o'sha kun ichida: kiyim har kuni almashadi. Natija — taxmin, qarorni odam qiladi:
bir xil forma kiygan turli odamlar ham o'xshash chiqadi.
"""
from __future__ import annotations

import logging
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import cv2
import numpy as np

_log = logging.getLogger(__name__)

MAX_EVENTS = 1500           # bir kunda bundan ko'p bo'lsa — vaqti eng yaqinlari
MAX_RESULTS = 24
IDLE_UNLOAD_S = 600         # shuncha vaqt qidirilmasa model xotiradan bo'shatiladi
_CACHE = 6000               # ~4 KB dan, jami ~25 MB
# 1241 ta real hodisada: boshqa kundagi odamlarning 99% i 0.91 dan, bir vaqtda ko'ringan
# turli odamlarning 90% i 0.92 dan past
MIN_SCORE = 0.91
_LEVELS = ((0.96, "Juda o‘xshash"), (0.935, "O‘xshash"), (0.0, "Biroz o‘xshash"))
# Bir xil manzilli ikki kamera bitta lahzani ikki marta yozadi
_SAME_SHOT, _SAME_SHOT_S = 0.985, 3


class Cancelled(Exception):
    pass


def level(score: float) -> str:
    return next(name for limit, name in _LEVELS if score >= limit)


def person_crop(img: np.ndarray) -> np.ndarray:
    """Kesimdan odamning o'zi: ViolationFileStorage qo'shgan hoshiya olib tashlanadi."""
    h, w = img.shape[:2]
    bw = w / 2 if w >= 160 else max(w - 80, w * 0.3)
    bh = h / 2.2 if h >= 220 else max(h - 120, h * 0.3)
    x, y = int((w - bw) / 2), int((h - bh) / 2)
    return img[y:max(y + 1, h - y), x:max(x + 1, w - x)]


def _read(path: str) -> np.ndarray | None:
    try:
        data = np.fromfile(path, dtype=np.uint8)
    except (OSError, ValueError):
        return None
    return cv2.imdecode(data, cv2.IMREAD_COLOR) if data.size else None


class SimilarSearch:
    def __init__(self, embedder_factory, idle_s: float = IDLE_UNLOAD_S):
        self._factory = embedder_factory
        self._idle_s = idle_s
        self._embedder = None
        self._lock = threading.Lock()
        self._cache: OrderedDict[str, np.ndarray] = OrderedDict()
        self._timer: threading.Timer | None = None
        # Torch faqat shu doimiy Python thread'ida ishlaydi. QThreadPool thread'larida ikkinchi
        # chaqiruv butun dasturni qulatadi (_PyThreadState_Attach: non-NULL old thread state)
        self._torch = ThreadPoolExecutor(max_workers=1, thread_name_prefix="similar")

    # ── baza ──
    @staticmethod
    def candidates(db, v: dict) -> list[dict]:
        day = datetime.fromtimestamp(float(v["timestamp"])).replace(hour=0, minute=0, second=0, microsecond=0)
        rows = db._conn().execute(
            "SELECT * FROM violations WHERE timestamp >= ? AND timestamp < ? AND id != ? AND crop_path != ''"
            " AND COALESCE(review_status, 'new') != 'rejected' ORDER BY ABS(timestamp - ?) LIMIT ?",
            (int(day.timestamp()), int((day + timedelta(days=1)).timestamp()), v["id"], v["timestamp"],
             MAX_EVENTS)).fetchall()
        return [dict(r) for r in rows]

    # ── qidiruv ──
    def search(self, db, v: dict, progress=None, cancelled=None) -> list[tuple[dict, float]]:
        """[(hodisa, o'xshashlik)] — eng o'xshashi birinchi. Rasm yo'q bo'lsa ValueError."""
        rows = self.candidates(db, v)
        with self._lock:
            self._stop_timer()
            try:
                vecs = self._vectors([v] + rows, progress, cancelled)
            finally:
                self._start_timer()
        query = vecs[0]
        if query is None:
            raise ValueError("Bu hodisaning rasmi topilmadi")
        hits = [(r, float(query @ x)) for r, x in zip(rows, vecs[1:]) if x is not None]
        hits.sort(key=lambda h: -h[1])
        out, shown = [], [(v, query)]
        by_id = {r["id"]: x for r, x in zip(rows, vecs[1:])}
        for r, s in hits:
            if s < MIN_SCORE or len(out) >= MAX_RESULTS:
                break
            x = by_id[r["id"]]
            if any(r.get("camera_id") != o.get("camera_id") and abs(r["timestamp"] - o["timestamp"]) <= _SAME_SHOT_S
                   and float(x @ y) >= _SAME_SHOT for o, y in shown):
                continue
            shown.append((r, x))
            out.append((r, s))
        return out

    def _vectors(self, rows: list[dict], progress, cancelled) -> list[np.ndarray | None]:
        paths = [str(p if p.is_absolute() else Path.cwd() / p) for p in (Path(r.get("crop_path") or "-") for r in rows)]
        todo = [p for p in dict.fromkeys(paths) if p not in self._cache]
        done = len(rows) - len(todo)
        got: dict[str, np.ndarray] = {p: self._cache[p] for p in paths if p in self._cache}
        step = 16
        for k in range(0, len(todo), step):
            if cancelled is not None and cancelled():
                raise Cancelled
            if progress is not None:
                progress(done + k, len(rows))
            part = [(p, img) for p in todo[k:k + step] if (img := _read(p)) is not None]
            if not part:
                continue
            vecs = self._torch.submit(self._embed, [person_crop(img) for _, img in part]).result()
            for (p, _), x in zip(part, vecs):
                got[p] = self._cache[p] = x
        while len(self._cache) > _CACHE:
            self._cache.popitem(last=False)
        return [got.get(p) for p in paths]

    def _embed(self, crops: list[np.ndarray]) -> np.ndarray:
        if self._embedder is None:
            self._embedder = self._factory()
        return self._embedder.embed(crops)

    # ── xotira ──
    def _stop_timer(self):
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _start_timer(self):
        if self._embedder is not None:
            self._timer = threading.Timer(self._idle_s, self.unload)
            self._timer.daemon = True
            self._timer.start()

    def unload(self) -> None:
        with self._lock:
            self._stop_timer()
            if self._embedder is not None:
                self._torch.submit(self._embedder.close).result()
                self._embedder = None


_shared: SimilarSearch | None = None


def available() -> bool:
    from app.shared.paths import resolve_model_path
    return resolve_model_path("app/models/person_search.pt").is_file()


def shared(use_gpu: bool = True) -> SimilarSearch:
    """Butun ilova uchun bitta: hisoblangan vektorlar qayta ishlatiladi."""
    global _shared
    if _shared is None:
        def make():
            from app.infrastructure.detection.person_embedder import PersonEmbedder
            return PersonEmbedder(use_gpu=use_gpu)
        _shared = SimilarSearch(make)
    return _shared
