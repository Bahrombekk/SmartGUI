"""Hodisadan keyin ham odamni kuzatib, eng yaxshi (yaqin, tiniq) yuz kadrini tanlaydi.

Odam uzoqda "shlemsiz" deb yozilganda yuzi ko'pincha 10–20 px bo'ladi. U kameraga
yaqinlashsa, shu track'ning tiniqroq kadri hodisaga qo'shiladi. Birinchi dalil
(to'liq kadr va kesim) o'zgarmaydi: yaqinlashguncha odam shlem kiyib olishi mumkin.
"""
from __future__ import annotations

import time

import numpy as np

MIN_FACE_PX = 24
MIN_DET = 0.80        # bundan past "yuz"lar asosan ensa, yo'l belgisi, asfalt bo'ladi
GAIN = 1.25           # kamida shuncha marta yaxshi bo'lsagina almashtiriladi
SAVE_EVERY = 3.0      # bitta odam uchun diskka yozish oralig'i (soniya)
SETTLE = 20.0         # shuncha vaqt yaxshilanmasa — kadr yakuniy, Telegram rasmi almashtiriladi
SAME_FACE_MIN = 0.20  # shundan kam o'xshash yuz — boshqa odam (track ID almashgan)
SAME_FACE_PX = 30     # o'xshashlik faqat shundan katta yuzlarda ishonchli


def head_shot(frame: np.ndarray, person_box, face_box) -> np.ndarray | None:
    """Asl kadrdan bosh va yelka (shlem ham ko'rinadigan hoshiya bilan)."""
    fx, fy, fw, fh = (float(v) for v in face_box)
    x, y = max(0, int(person_box[0])) + fx, max(0, int(person_box[1])) + fy
    H, W = frame.shape[:2]
    x0, x1 = int(max(0, x - fw * 0.9)), int(min(W, x + fw * 1.9))
    y0, y1 = int(max(0, y - fh * 0.9)), int(min(H, y + fh * 2.0))
    return frame[y0:y1, x0:x1].copy() if x1 > x0 and y1 > y0 else None


class BestShot:
    def __init__(self):
        self._tracks: dict[int, dict] = {}

    def start(self, track_id: int) -> None:
        self._tracks.setdefault(track_id, {
            "since": int(time.time()) - 2, "best": 0.0,
            "image": None, "emb": None, "face_px": 0.0, "last_save": float("-inf"),
            "changed": 0.0, "notified": 0.0})

    def tracking(self, track_id: int) -> bool:
        return track_id in self._tracks

    def offer(self, track_id: int, frame: np.ndarray, person_box, sample: dict) -> bool:
        """Namuna hozirgi eng yaxshisidan sezilarli yaxshi bo'lsa, eslab qoladi."""
        st = self._tracks.get(track_id)
        box = sample.get("box")
        if st is None or box is None or sample.get("det", 0.0) < MIN_DET:
            return False
        px = float(sample["face_px"])
        score = float(sample["quality"]) * px
        if px < MIN_FACE_PX or score < st["best"] * GAIN or score <= 0:
            return False
        # Kesimga yonidagi odamning yuzi ham tushishi mumkin — yuz o'rtada va tepada bo'lsin
        pw, ph = person_box[2] - person_box[0], person_box[3] - person_box[1]
        if abs(box[0] + box[2] / 2 - pw / 2) > 0.30 * pw or box[1] + box[3] / 2 > 0.45 * ph:
            return False
        emb = sample.get("emb")
        if (st["emb"] is not None and emb is not None and min(px, st["face_px"]) >= SAME_FACE_PX
                and float(np.dot(st["emb"], emb)) < SAME_FACE_MIN):
            return False
        image = head_shot(frame, person_box, box)
        if image is None:
            return False
        st.update(best=score, image=image, emb=emb, face_px=px, changed=time.monotonic())
        return True

    def due(self, now: float, *, everything: bool = False, live_ids: set | None = None) -> list[dict]:
        """Yozilishi kerak bo'lgan kadrlar. Kadrdan chiqib ketgan track'lar darhol yoziladi.

        `notify` — kadr yakuniy (odam ketdi yoki ancha vaqt yaxshilanmadi): yuborilgan
        xabar rasmi shunda almashtiriladi, har yaxshilanishda emas. `image` None bo'lsa
        rasm avvalroq yozilgan."""
        out = []
        for tid, st in list(self._tracks.items()):
            gone = everything or (live_ids is not None and tid not in live_ids)
            save = st["image"] is not None and (gone or now - st["last_save"] >= SAVE_EVERY)
            notify = st["best"] > st["notified"] and (gone or now - st["changed"] >= SETTLE)
            if save or notify:
                out.append({"track_id": tid, "since": st["since"], "image": st["image"],
                            "face_px": st["face_px"], "notify": notify})
                st.update(image=None, last_save=now)
                if notify:
                    st["notified"] = st["best"]
            if gone:
                del self._tracks[tid]
        return out
