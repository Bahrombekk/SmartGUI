"""DetectionWorker uchun violation duplicate/cooldown va yozish navbati.

Worker frame loopni boshqaradi, bu modul esa buzilish eventini saqlash uchun
navbatga qo'yadi, bir odamdan ketma-ket duplicate event chiqmasligini nazorat
qiladi va background writer threadni yuritadi.
"""
from __future__ import annotations

import threading
import time
from collections import deque
from pathlib import Path
from queue import Empty, Full, Queue
from typing import Callable

import numpy as np

from app.application.services.best_shot import BestShot
from app.application.services.violation_service import ViolationService
from app.domain import curfew
from app.domain.violation_types import AFTER_HOURS


class ViolationRuntime:
    """Buzilishlarni throttle qiladi va DB/file/notification yozuvini fon threadga beradi."""

    def __init__(self, cfg, db, *, emit_payload: Callable[[dict], None], emit_error: Callable[[str], None],
                 emit_evidence: Callable[[dict], None] | None = None):
        self.cfg = cfg
        self.db = db
        self.violation_service = ViolationService(db)
        self.emit_payload = emit_payload
        self.emit_error = emit_error
        self.emit_evidence = emit_evidence
        self.best_shot = BestShot()

        self.today_count = 0      # butun tizim bo'yicha (status satri uchun)
        self.camera_today = 0     # faqat shu kamera (kamera kartalari/statistika uchun)
        self.saved_violations: set[tuple[int, str]] = set()
        self.spatial_violations: deque[dict] = deque(maxlen=256)
        self.no_helmet_frames: dict[int, int] = {}
        self.access_frames: dict[int, int] = {}
        self.after_hours_frames: dict[int, int] = {}
        self._after_hours_last = float("-inf")     # shu kameradagi oxirgi xabar (monotonic)
        self.notifier = None
        self.backend = None
        self._running = False
        self._save_queue: Queue[dict | None] = Queue(
            maxsize=max(1, int(cfg.get("violation_save_queue_size", 64)))
        )
        self._save_thread: threading.Thread | None = None
        self._stop_writer_evt = threading.Event()
        # Oxirgi kadrda faol bo'lgan track ID lari (spatial duplicate uchun)
        self._active_ids: set[int] = set()
        # today_count / no_helmet_count cache — bir necha violation ketma-ket
        # kelganda DB ga ortiqcha COUNT(*) so'rovini oldini olish.
        self._today_cache_ts: float = 0.0
        self._cached_today: int = 0
        self._cached_no_helmet: int = 0

    def set_running(self, running: bool) -> None:
        self._running = running

    WRITER_DRAIN_TIMEOUT = 5.0  # to'xtatishda navbatdagi buzilishlarni yozib bo'lish uchun

    def start_writer(self, cam_id: int) -> None:
        self._stop_writer_evt.clear()
        if self._save_thread and self._save_thread.is_alive():
            return
        self._save_thread = threading.Thread(
            target=self._writer_loop,
            daemon=True,
            name=f"ViolationWriter-{cam_id}",
        )
        self._save_thread.start()

    def stop_writer(self, timeout: float | None = None) -> None:
        """Navbatdagi buzilishlarni yozib bo'lgach writer'ni to'xtatadi.

        Navbat bo'shaguncha ko'pi bilan `timeout` (standart 5 s) kutiladi —
        avval 1 s dan keyin navbatda qolgan buzilishlar yo'qolib ketardi."""
        thread = self._save_thread
        if not thread or not thread.is_alive():
            return
        timeout = self.WRITER_DRAIN_TIMEOUT if timeout is None else float(timeout)
        deadline = time.monotonic() + timeout
        # Writer navbat bo'shagach o'zi chiqadi (sentinel sig'masa ham)
        self._stop_writer_evt.set()
        try:
            self._save_queue.put(None, timeout=max(0.05, deadline - time.monotonic()))
        except Full:
            pass
        thread.join(timeout=max(0.0, deadline - time.monotonic()))
        if thread.is_alive():
            left = self._save_queue.qsize()
            if left:
                self.emit_error(f"{left} ta buzilish saqlanmay qoldi (to'xtatish vaqti tugadi)")

    def mark_no_helmet_candidates(self, persons: list[dict]) -> list[dict]:
        """Shlemsiz odamlarni belgilaydi.

        Buzilish `no_helmet_frames >= threshold` bo'lgan va hali saqlanmagan har
        bir kadrda "yangi" hisoblanadi (faqat aynan `== threshold` kadrida emas):
        o'sha kadr spatial-duplicate yoki boshqa sabab bilan o'tkazilsa ham,
        keyingi kadrlarda qayta baholanadi.
        """
        threshold = max(1, int(self.cfg.get("confirmation_threshold", 10)))
        active_ids = {p["track_id"] for p in persons}
        self._active_ids = active_ids
        self.no_helmet_frames = {
            key: value for key, value in self.no_helmet_frames.items() if key in active_ids
        }
        for person in persons:
            track_id = person["track_id"]
            if person.get("coasting"):
                # Detection qisqa tushib qolgan — hisob saqlanadi, lekin oshirilmaydi
                # (bashorat qilingan kadr dalil emas) va buzilish yozilmaydi
                person["is_new_violation"] = False
                continue
            if not person.get("track_confirmed", True):
                self.no_helmet_frames[track_id] = 0
                person["is_new_violation"] = False
                continue
            if person.get("has_helmet") is False:
                self.no_helmet_frames[track_id] = self.no_helmet_frames.get(track_id, 0) + 1
                key = (track_id, "no_helmet")
                person["is_new_violation"] = (
                    self.no_helmet_frames[track_id] >= threshold
                    and key not in self.saved_violations
                    and not self.is_spatial_duplicate(person, "no_helmet")
                )
            else:
                self.no_helmet_frames[track_id] = 0
                person["is_new_violation"] = False
        return persons

    def after_hours_active(self) -> bool:
        return curfew.camera_active(self.cfg, getattr(self.cfg, "camera_id", None))

    def _after_hours_cooling(self) -> bool:
        gap = 60.0 * max(0.0, float(self.cfg.get("after_hours_repeat_min", 5) or 0))
        return time.monotonic() - self._after_hours_last < gap

    def mark_after_hours_candidates(self, persons: list[dict]) -> list[dict]:
        """Taqiqlangan vaqt: tasdiqlangan har qanday odam — hodisa (shlemidan qat'i nazar).

        Bir odam bir marta yoziladi; bitta kameradan xabarlar `after_hours_repeat_min`
        daqiqadan tez-tez kelmaydi (track ID almashsa ham bezor qilmaydi)."""
        threshold = max(1, int(self.cfg.get("confirmation_threshold", 10)))
        self._active_ids = {p["track_id"] for p in persons}
        self.no_helmet_frames.clear()
        self.after_hours_frames = {
            k: v for k, v in self.after_hours_frames.items() if k in self._active_ids}
        cooling = self._after_hours_cooling()
        for person in persons:
            tid = person["track_id"]
            person["is_new_violation"] = False
            person["violation_type"] = AFTER_HOURS
            if person.get("coasting"):
                continue
            if not person.get("track_confirmed", True):
                self.after_hours_frames[tid] = 0
                continue
            self.after_hours_frames[tid] = self.after_hours_frames.get(tid, 0) + 1
            person["is_new_violation"] = (
                not cooling
                and self.after_hours_frames[tid] >= threshold
                and (tid, AFTER_HOURS) not in self.saved_violations
            )
        return persons

    def handle_violation(self, frame: np.ndarray, person: dict, violation_type: str = "no_helmet") -> None:
        track_id = person.get("track_id", -1)
        key = (track_id, violation_type)
        if key in self.saved_violations or self.is_spatial_duplicate(person, violation_type):
            return
        if violation_type == AFTER_HOURS and self._after_hours_cooling():
            return      # shu kadrdagi ikkinchi odam — bitta xabar yetarli
        self.saved_violations.add(key)
        self.remember_spatial_violation(person, violation_type)
        try:
            self._save_queue.put_nowait({
                "track_id": track_id,
                "violation_type": violation_type,
                "frame": frame.copy(),
                "person": dict(person),
                "camera_name": self.cfg.camera_name,
                "camera_id": getattr(self.cfg, "camera_id", None),
                "department_id": getattr(self.cfg, "department_id", None),
                "company_id": self.cfg.company_id,
                "violations_dir": self.cfg.violations_dir,
                "save_files": self.cfg.save_violations,
            })
            if violation_type == AFTER_HOURS:
                self._after_hours_last = time.monotonic()
            if self.cfg.save_violations:
                self.best_shot.start(track_id)
        except Full:
            self.saved_violations.discard(key)
            self.emit_error("Buzilish saqlash navbati to'lib qoldi")

    def flush_best_shots(self, *, everything: bool = False, live_ids: set[int] | None = None) -> None:
        """Yaxshiroq yuz kadrlarini yozish navbatiga beradi (hodisa yozuvidan keyin turadi)."""
        for shot in self.best_shot.due(time.monotonic(), everything=everything, live_ids=live_ids):
            try:
                self._save_queue.put_nowait({
                    "best_shot": shot, "camera_name": self.cfg.camera_name,
                    "camera_id": getattr(self.cfg, "camera_id", None),
                    "violations_dir": self.cfg.violations_dir})
            except Full:
                return      # dalil saqlangan; bu faqat qo'shimcha rasm

    def queue_identity(self, track_id: int, employee_id: str, name: str, confidence: float) -> None:
        """Keyinroq tanilgan xodimni hodisaga qo'shadi.

        Yozuv navbati orqali: hodisaning o'zi hali navbatda bo'lsa, undan keyin bajariladi."""
        try:
            self._save_queue.put_nowait({"identity": {
                "track_id": track_id, "camera_name": self.cfg.camera_name, "since": int(time.time()) - 900,
                "employee_id": employee_id, "employee_name": name, "identity_confidence": float(confidence)}})
        except Full:
            self.emit_error("Xodimni hodisaga qo'shib bo'lmadi: saqlash navbati to'la")

    def _save_identity(self, d: dict) -> None:
        n = self.db.update_violation_identity(
            d["track_id"], d["camera_name"], d["employee_id"], d["employee_name"],
            d["identity_confidence"], since_ts=d["since"])
        if n and self._running and self.emit_evidence is not None:
            self.emit_evidence(dict(d))

    def _save_best_shot(self, item: dict) -> None:
        shot = item["best_shot"]
        if shot["image"] is not None and not self._store_best_shot(item):
            return
        if shot["notify"] and self.notifier is not None:
            self.db.add_telegram_edit_jobs(shot["track_id"], item["camera_name"], shot["since"])

    def _store_best_shot(self, item: dict) -> bool:
        shot = item["best_shot"]
        path = self.violation_service.file_storage.save_face_image(
            shot["image"], item["violations_dir"], shot["track_id"], item["camera_id"])
        if not path:
            return False
        try:
            old = self.db.update_violation_face(
                shot["track_id"], item["camera_name"], path, shot["since"])
        except Exception:
            Path(path).unlink(missing_ok=True)
            raise
        for p in ([path] if old is None else old):   # None — hodisa saqlanmagan, rasm egasiz
            try:
                Path(p).unlink(missing_ok=True)
            except OSError:
                pass
        if old is not None and self._running and self.emit_evidence is not None:
            self.emit_evidence({"track_id": shot["track_id"], "camera_id": item["camera_id"],
                                "camera_name": item["camera_name"], "since": shot["since"],
                                "face_path": path})
        return old is not None

    def remember_spatial_violation(self, person: dict, violation_type: str) -> None:
        cx, cy, _ = self.box_center_size(person)
        self.spatial_violations.append({
            "ts": time.time(),
            "type": violation_type,
            "track_id": person.get("track_id"),
            "cx": cx,
            "cy": cy,
        })

    def is_spatial_duplicate(self, person: dict, violation_type: str) -> bool:
        """Yaqinda (cooldown ichida) shu joyda saqlangan buzilish bormi.

        Maqsad — track ID almashgan bitta odamni qayta yozmaslik. Agar o'sha
        buzilish egasi (boshqa track) hozir ham kadrda faol bo'lsa, demak bu
        yonida turgan BOShQA odam — u bloklanmaydi."""
        now = time.time()
        self.prune_spatial_violations(now)
        cx, cy, size = self.box_center_size(person)
        max_dist = max(48.0, size * 0.65)
        own_tid = person.get("track_id")
        for item in self.spatial_violations:
            if item["type"] != violation_type:
                continue
            other_tid = item.get("track_id")
            if (
                other_tid is not None
                and other_tid != own_tid
                and other_tid in self._active_ids
            ):
                continue
            dist = ((cx - item["cx"]) ** 2 + (cy - item["cy"]) ** 2) ** 0.5
            if dist <= max_dist:
                return True
        return False

    def prune_spatial_violations(self, now: float) -> None:
        cooldown = float(self.cfg.get("violation_cooldown", 10))
        while self.spatial_violations and now - float(self.spatial_violations[0]["ts"]) > cooldown:
            self.spatial_violations.popleft()

    def prune_tracks(self, live_ids: set[int]) -> None:
        """Tracker unutgan track'larga oid yozuvlarni o'chiradi (cheksiz o'smasin).

        Track ID lar qayta ishlatilmagani uchun o'lik track kaliti endi kerak emas."""
        # list(...) — writer thread set'ni parallel o'zgartirishi mumkin
        for key in list(self.saved_violations):
            if key[0] not in live_ids:
                self.saved_violations.discard(key)
        for tid in list(self.access_frames):
            if tid not in live_ids:
                self.access_frames.pop(tid, None)

    def reset_day(self, today_count: int, camera_today: int) -> None:
        """Yarim tundan keyin kunlik hisoblagichlarni yangi kun qiymatlariga o'rnatadi."""
        self.today_count = int(today_count)
        self.camera_today = int(camera_today)
        self._today_cache_ts = 0.0  # keyingi buzilishda DB dan qayta o'qilsin

    def clear(self) -> None:
        self.spatial_violations.clear()
        self.no_helmet_frames.clear()
        self.access_frames.clear()
        self.after_hours_frames.clear()

    def _writer_loop(self) -> None:
        while True:
            try:
                item = self._save_queue.get(timeout=0.2)
            except Empty:
                if self._stop_writer_evt.is_set():
                    break  # to'xtatish so'ralgan va navbat bo'sh
                continue

            if item is None:
                self._save_queue.task_done()
                break

            if "best_shot" in item or "identity" in item:
                try:
                    if "identity" in item:
                        self._save_identity(item["identity"])
                    else:
                        self._save_best_shot(item)
                except Exception as exc:
                    self.emit_error(f"Hodisani to'ldirishda xatolik: {exc}")
                finally:
                    self._save_queue.task_done()
                continue

            try:
                event = self.violation_service.register_violation(
                    frame=item["frame"],
                    person=item["person"],
                    camera_name=item["camera_name"],
                    company_id=item["company_id"],
                    violations_dir=item["violations_dir"],
                    save_files=item["save_files"],
                    violation_type=item.get("violation_type", "no_helmet"),
                    camera_id=item.get("camera_id"),
                    department_id=item.get("department_id"),
                    employee_id=item["person"].get("employee_id"),
                    employee_name=item["person"].get("employee_name", ""),
                    identity_confidence=float(item["person"].get("identity_confidence", 0.0) or 0.0),
                    notifier=self.notifier,
                    backend=self.backend,
                )
                now = time.time()
                # 2 sekundlik cache — yaqin vaqtda kelgan bir nechta violation
                # bir necha COUNT(*) emas, bitta query bilan ko'rsatiladi.
                if now - self._today_cache_ts > 2.0:
                    self._cached_today = self.db.get_today_count()
                    self._cached_no_helmet = self.db.get_today_count("no_helmet")
                    self._today_cache_ts = now
                else:
                    # Yangi violation kirgani uchun cache'ni inkrementlash
                    if item.get("violation_type") != AFTER_HOURS:
                        self._cached_today += 1
                    if item.get("violation_type", "no_helmet") == "no_helmet":
                        self._cached_no_helmet += 1
                self.today_count = self._cached_today
                if item.get("violation_type") != AFTER_HOURS:
                    self.camera_today += 1
                payload = event.to_payload()
                payload["today_count"] = self._cached_today
                payload["no_helmet_count"] = self._cached_no_helmet
                if self._running:
                    self.emit_payload(payload)
            except Exception as exc:
                track_id = int(item.get("track_id", -1))
                if track_id >= 0:
                    self.saved_violations.discard((track_id, item.get("violation_type", "no_helmet")))
                if item.get("violation_type") == AFTER_HOURS:
                    self._after_hours_last = float("-inf")   # saqlanmadi — keyingi kadrda qayta urinadi
                self.emit_error(f"Buzilishni saqlashda xatolik: {exc}")
            finally:
                self._save_queue.task_done()

    @staticmethod
    def box_center_size(person: dict) -> tuple[float, float, float]:
        box = person.get("box", person.get("bbox_xyxy", []))
        if len(box) != 4:
            return 0.0, 0.0, 1.0
        cx = (float(box[0]) + float(box[2])) * 0.5
        cy = (float(box[1]) + float(box[3])) * 0.5
        width = max(1.0, float(box[2]) - float(box[0]))
        height = max(1.0, float(box[3]) - float(box[1]))
        return cx, cy, max(width, height)
