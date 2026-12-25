"""Kamera workerlarini boshqaradigan runtime controller.

Bu modul GUI chizmaydi. Uning vazifasi: kameralarni ishga tushirish,
to'xtatish, qayta ulash, pauza qilish va workerlardan kelgan oxirgi holatlarni
cache qilib UIga signal orqali uzatish.

`MainWindow` bu controllerni yagona "worker egasi" sifatida ishlatadi —
worker dict, cache va lifecycle state-machine shu yerda yashaydi, UI esa faqat
signallarga ulanib sahifalarni yangilaydi.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from app.config.settings_manager import CameraConfigProxy
from app.shared.winsys import DISK_WARN_GB, free_gb
from app.workers.camera_service import svc_destroy, svc_healthy
from app.workers.cleanup_worker import CleanupWorker
from app.workers.detection_worker import DetectionWorker
from app.workers.notification_worker import NotificationWorker

_log = logging.getLogger(__name__)

# Tozalash har kuni bir marta (startdagidan tashqari)
_CLEANUP_INTERVAL_MS = 24 * 60 * 60 * 1000

# Eski worker shu vaqt ichida to'xtamasa ham kamera baribir qayta ochiladi
# (eski worker odatda RTSP ochishda osilib qolgan — kadr ishlamaydi).
_RESTART_FALLBACK_MS = 15000

_HEALTH_MS = 30_000            # AI va disk holati shu oraliqda tekshiriladi
_CRASH_RESTART_MS = 10_000     # kutilmagan xatodan keyin kamera shuncha kutib qayta ochiladi
_AI_RESTART_GAP_S = 900.0      # shu vaqt ichida ikkinchi marta buzilsa — butun dastur qayta ochiladi
_DISK_WARN_GAP_S = 86400.0     # disk ogohlantirishi kuniga bir marta

# Yopilishda vaqtida to'xtamagan threadlar — havola shu yerda qoladi.
_ORPHAN_THREADS: list = []


def running_orphan_threads() -> list:
    """Ilova yopilgandan keyin ham ishlayotgan QThread'lar (main.py tekshiradi)."""
    alive = []
    for t in _ORPHAN_THREADS:
        try:
            if t.isRunning():
                alive.append(t)
        except RuntimeError:  # C++ obyekt allaqachon o'chirilgan
            continue
    return alive


class CameraRuntimeController(QObject):
    """Barcha kamera workerlari uchun yagona lifecycle boshqaruvchisi."""

    frame_ready = pyqtSignal(int, object)
    violation_detected = pyqtSignal(dict)
    evidence_updated = pyqtSignal(dict)
    face_recognized = pyqtSignal(int, dict)
    stats_updated = pyqtSignal(int, dict)
    status_changed = pyqtSignal(int, str)
    error_occurred = pyqtSignal(int, str)
    model_loaded = pyqtSignal(int)
    runtime_status = pyqtSignal(str)
    cleanup_status = pyqtSignal(str)
    pause_changed = pyqtSignal(bool)
    all_started = pyqtSignal()
    system_warning = pyqtSignal(str)
    relaunch_needed = pyqtSignal(str)
    # Ichki: to'xtatilgan eski worker tugadi (worker thread'idan emit qilinadi,
    # GUI thread'dagi slotga queued yetkaziladi).
    _old_worker_finished = pyqtSignal(int)

    def __init__(self, config_manager, db, parent=None):
        super().__init__(parent)
        self.cfg = config_manager
        self.db = db

        self._workers: dict[int, DetectionWorker] = {}
        # To'xtatilgan, lekin hali tugamagan threadlar (kamera/notification/cleanup).
        # finished signalida olib tashlanadi — ungacha havola GC'dan himoya qiladi.
        self._stopping_workers: list = []
        self._cleanup_timer = QTimer(self)
        self._cleanup_timer.setInterval(_CLEANUP_INTERVAL_MS)
        self._cleanup_timer.timeout.connect(self.start_cleanup)
        self._health_timer = QTimer(self)
        self._health_timer.setInterval(_HEALTH_MS)
        self._health_timer.timeout.connect(self._check_health)
        self._ai_restarted_at = float("-inf")
        self._disk_warned_at = float("-inf")
        self._cleanup_worker: CleanupWorker | None = None
        self._notification_worker: NotificationWorker | None = None
        self.persons_per_cam: dict[int, int] = {}
        self.latest_stats: dict[int, dict] = {}
        self.latest_status: dict[int, str] = {}
        self.latest_errors: dict[int, str] = {}
        self.model_loaded_cameras: set[int] = set()

        # Faqat Dashboard/Cameras sahifasida frame emit qilish uchun joriy holat.
        self._emit_frames = True
        self._focus_cam: int | None = None

        # Non-blocking restart state-machine
        self._restart_in_progress = False
        self._restart_wait_cycles = 0
        self._service_stop_done: threading.Event | None = None
        self._rebuild_pages_cb: Callable[[], None] | None = None
        # Bitta kamera restart'i: eski worker tugashini kutayotgan cam_id -> kechikish
        self._pending_restarts: dict[int, int] = {}
        self._old_worker_finished.connect(self._on_old_worker_finished)

    @property
    def worker_count(self) -> int:
        return len(self._workers)

    def has_workers(self) -> bool:
        return bool(self._workers)

    def is_paused(self) -> bool:
        first = next(iter(self._workers.values()), None)
        return bool(first and first.is_paused())

    # ── Ishga tushirish ────────────────────────────────────────────────────

    def start_camera(self, cam: dict) -> bool:
        """Bitta kamera uchun DetectionWorker yaratadi va signallarni ulaydi."""
        cam_id = cam.get("id")
        if cam_id in self._workers and self._workers[cam_id].isRunning():
            return False

        proxy = CameraConfigProxy(self.cfg, cam)
        worker = DetectionWorker(proxy, self.db)
        # Kadr/holat signallari faqat joriy worker'dan o'tadi: to'xtatilayotgan
        # eski worker (restart paytida) UI'ga eskirgan holat yubormasin.
        # Buzilishlar esa haqiqatan saqlangan — ular doim uzatiladi.
        cur = self._is_current
        worker.frame_ready.connect(
            lambda frame, cid=cam_id, w=worker: cur(cid, w) and self.frame_ready.emit(cid, frame))
        worker.violation_detected.connect(self.violation_detected.emit)
        worker.evidence_updated.connect(self.evidence_updated.emit)
        worker.face_recognized.connect(
            lambda data, cid=cam_id, w=worker: cur(cid, w) and self.face_recognized.emit(cid, data))
        worker.stats_updated.connect(
            lambda stats, cid=cam_id, w=worker: cur(cid, w) and self._on_stats(cid, stats))
        worker.status_changed.connect(
            lambda text, cid=cam_id, w=worker: cur(cid, w) and self._on_status(cid, text))
        worker.error_occurred.connect(
            lambda msg, cid=cam_id, w=worker: cur(cid, w) and self._on_error(cid, msg))
        worker.model_loaded.connect(
            lambda cid=cam_id, w=worker: cur(cid, w) and self._on_model_loaded(cid))
        worker.finished.connect(lambda w=worker: self._forget_stopping_worker(w))
        worker.finished.connect(lambda cid=cam_id, w=worker: self._on_worker_finished(cid, w))

        worker.set_emit_frames(self._emit_frames)
        self._apply_display_width(cam_id, worker)
        worker.start()
        self._workers[cam_id] = worker
        return True

    def start_all(self) -> bool:
        cameras = self.cfg.get_enabled_cameras()
        if not cameras:
            self.runtime_status.emit("Faol kamera yo'q")
            return False

        if self.cfg.ai_model_enabled:
            self.runtime_status.emit(f"{len(cameras)} ta kamera uchun model yuklanmoqda...")
        else:
            self.runtime_status.emit(f"{len(cameras)} ta kameraga ulanmoqda...")

        for cam in cameras:
            self.start_camera(cam)
        self._health_timer.start()
        self.pause_changed.emit(False)
        self.all_started.emit()
        return True

    # ── To'xtatish ──────────────────────────────────────────────────────────

    def stop_all_blocking(self, total_timeout_ms: int = 5000) -> None:
        """Bloklovchi to'xtatish — faqat ilova yopilganda (closeEvent) ishlatiladi.

        Barcha threadlar (kamera, notification, cleanup, oldin "fon rejimida"
        qolganlar) umumiy `total_timeout_ms` ichida kutiladi. Hali ishlayotgan
        QThread hech qachon GC qilinmaydi — havola `_stopping_workers` da
        qoladi (aks holda "QThread: Destroyed while thread is still running").
        """
        self._cleanup_timer.stop()
        self._health_timer.stop()
        self._pending_restarts.clear()   # yopilishda kutilayotgan restartlar bekor
        self._restart_in_progress = True  # kechikkan timerlar kamera ochmasin
        running = [w for w in self._workers.values() if w and w.isRunning()]
        for worker in running:
            worker.request_stop()
        self._park(running)

        self._workers.clear()
        self.persons_per_cam.clear()
        self.pause_changed.emit(False)

        notif = self._notification_worker
        if notif is not None:
            notif.request_stop()          # HTTP timeout qisqaradi, sikl to'xtaydi
            self._park([notif])
            self._notification_worker = None
        if self._cleanup_worker is not None:
            self._park([self._cleanup_worker])
            self._cleanup_worker = None

        self.wait_parked(total_timeout_ms)
        svc_destroy()

    def _park(self, threads) -> None:
        """Ishlayotgan threadlarni tugaguncha havolada ushlab turadi."""
        for t in threads:
            if t is not None and t.isRunning() and t not in self._stopping_workers:
                self._stopping_workers.append(t)

    def wait_parked(self, total_timeout_ms: int = 5000) -> bool:
        """Barcha "to'xtayotgan" threadlarni umumiy timeout ichida kutadi."""
        deadline = time.monotonic() + max(0, total_timeout_ms) / 1000.0
        for t in list(self._stopping_workers):
            left_ms = int((deadline - time.monotonic()) * 1000)
            if left_ms <= 0:
                break
            t.wait(left_ms)
        still = [t for t in self._stopping_workers if t.isRunning()]
        self._stopping_workers[:] = still
        if still:
            # Havolalar saqlanib qoladi (modul darajasida ham) — interpreter
            # chiqishida ham ishlayotgan QThread o'chirilmaydi.
            _ORPHAN_THREADS.extend(t for t in still if t not in _ORPHAN_THREADS)
            _log.warning("%s ta thread %s ms ichida to'xtamadi", len(still), total_timeout_ms)
        return not still

    def _request_stop_all(self) -> None:
        for worker in self._workers.values():
            if worker:
                worker.request_stop()

    # ── Non-blocking restart state-machine ──────────────────────────────────

    def restart_all(self, rebuild_pages: Callable[[], None] | None = None) -> None:
        """UI threadni bloklamasdan barcha kameralarni qayta ishga tushiradi.

        rebuild_pages — to'liq to'xtagandan keyin (start dan oldin) UI threadda
        chaqiriladigan callback; UI sahifalarni yangi kamera ro'yxati bilan
        qayta quradi.
        """
        if self._restart_in_progress:
            return
        self._restart_in_progress = True
        self._restart_wait_cycles = 0
        self._rebuild_pages_cb = rebuild_pages

        self._request_stop_all()
        self.runtime_status.emit("Kameralar to'xtatilmoqda...")
        self.pause_changed.emit(False)
        QTimer.singleShot(150, self._restart_finish_stop)

    def _restart_finish_stop(self) -> None:
        pending = [w for w in self._workers.values() if w and w.isRunning()]
        if pending:
            self._restart_wait_cycles += 1
            if self._restart_wait_cycles < 25:
                QTimer.singleShot(120, self._restart_finish_stop)
                return
            self._stopping_workers.extend(w for w in pending if w not in self._stopping_workers)
            self.runtime_status.emit("Kameralar fon rejimida to'xtatilmoqda...")

        self._workers.clear()
        self.persons_per_cam.clear()
        self._restart_destroy_service()

    def _restart_destroy_service(self) -> None:
        done = threading.Event()
        self._service_stop_done = done

        def stop_service():
            try:
                svc_destroy()
            finally:
                done.set()

        threading.Thread(target=stop_service, daemon=True).start()
        QTimer.singleShot(100, self._restart_wait_service)

    def _restart_wait_service(self) -> None:
        if self._service_stop_done is not None and not self._service_stop_done.is_set():
            self.runtime_status.emit("AI servis to'xtatilmoqda...")
            QTimer.singleShot(120, self._restart_wait_service)
            return
        self._service_stop_done = None
        if self._rebuild_pages_cb is not None:
            self._rebuild_pages_cb()
            self._rebuild_pages_cb = None
        self.runtime_status.emit("Kameralar qayta ishga tushirilmoqda...")
        QTimer.singleShot(500, self._restart_start)

    def _restart_start(self) -> None:
        self._restart_in_progress = False
        self._restart_wait_cycles = 0
        self.start_all()

    # ── Bitta kamerani qayta ulash ───────────────────────────────────────────

    def reconnect_camera(self, cam_id: int) -> bool:
        """
        Yengil qayta ulanish — worker to'xtatilmaydi, faqat backoff reset qilinadi.
        Worker allaqachon to'xtatilgan bo'lsa to'liq restart qilinadi.
        """
        worker = self._workers.get(cam_id)
        if worker and worker.isRunning() and worker.reconnect():
            self.runtime_status.emit(f"Kamera {cam_id:02d}: qayta ulanmoqda...")
            return True
        return self.restart_camera(cam_id)

    def restart_camera(self, cam_id: int, after_ms: int = 250) -> bool:
        """Bitta kamerani GUI'ni bloklamasdan qayta ishga tushiradi.

        Eski worker'ga faqat to'xtash so'rovi yuboriladi; yangisi eski worker
        haqiqatan tugagandan keyin yaratiladi — bitta kamera uchun ikki worker
        parallel ishlab, buzilishlarni takror yozmasligi uchun."""
        cam_id = int(cam_id)
        old = self._workers.pop(cam_id, None)
        old_running = bool(old and old.isRunning())
        if old_running:
            old.request_stop()
            self._park([old])

        cam = self.cfg.get_camera_by_id(cam_id)
        if not cam or not cam.get("enabled", True):
            self._pending_restarts.pop(cam_id, None)
            self.runtime_status.emit(f"Kamera {cam_id:02d}: faol emas")
            return False

        self.runtime_status.emit(f"Kamera {cam_id:02d}: qayta ulanmoqda...")
        if not old_running:
            QTimer.singleShot(after_ms, lambda c=cam_id: self._start_camera_if_idle(c))
            return True

        if cam_id not in self._pending_restarts:
            old.finished.connect(lambda c=cam_id: self._old_worker_finished.emit(c))
        self._pending_restarts[cam_id] = after_ms
        QTimer.singleShot(_RESTART_FALLBACK_MS,
                          lambda c=cam_id: self._on_old_worker_finished(c, fallback=True))
        return True

    def _on_old_worker_finished(self, cam_id: int, fallback: bool = False) -> None:
        after_ms = self._pending_restarts.pop(cam_id, None)
        if after_ms is None:
            return  # allaqachon ishga tushirilgan (yoki bekor qilingan)
        if fallback:
            _log.warning("Kamera %s: eski worker %s ms ichida to'xtamadi, yangisi ochilmoqda",
                         cam_id, _RESTART_FALLBACK_MS)
        QTimer.singleShot(after_ms, lambda c=cam_id: self._start_camera_if_idle(c))

    def _start_camera_if_idle(self, cam_id: int) -> None:
        """Kamera sozlamasini yangidan o'qib, hali worker bo'lmasa ishga tushiradi."""
        if self._restart_in_progress:
            return  # restart_all hammasini o'zi ishga tushiradi
        cam = self.cfg.get_camera_by_id(cam_id)
        if cam and cam.get("enabled", True):
            self.start_camera(cam)

    # ── O'zini tiklash ───────────────────────────────────────────────────────

    def _on_worker_finished(self, cam_id: int, worker) -> None:
        """Kutilmagan xato bilan tugagan kamera o'zi qayta ochiladi."""
        if not getattr(worker, "crashed", False) or not self._is_current(cam_id, worker):
            return
        _log.warning("Kamera %s kutilmaganda to'xtadi — qayta ochiladi", cam_id)

        def reopen():
            if not self._is_current(cam_id, worker) or worker.isRunning():
                return      # bu orada qo'lda qayta ochilgan
            paused = worker.is_paused()
            self._start_camera_if_idle(cam_id)
            new = self._workers.get(cam_id)
            if paused and new is not None and new is not worker:
                new.pause()
        QTimer.singleShot(_CRASH_RESTART_MS, reopen)

    def _check_health(self) -> None:
        now = time.monotonic()
        if now - self._disk_warned_at >= _DISK_WARN_GAP_S:
            free = free_gb(self.cfg.violations_dir)
            if free is not None and free < DISK_WARN_GB:
                self._disk_warned_at = now
                _log.warning("Diskda %.1f GB joy qoldi", free)
                self.system_warning.emit(
                    f"Diskda {free:.1f} GB joy qoldi. Sozlamalarda eski rasmlarni tozalashni yoqing")
        if self._restart_in_progress or svc_healthy():
            return
        if now - self._ai_restarted_at < _AI_RESTART_GAP_S:
            _log.error("AI qayta ishga tushirish yordam bermadi — dastur qayta ochilishi kerak")
            self._ai_restarted_at = now
            self.relaunch_needed.emit("AI tiklanmadi")
            return
        self._ai_restarted_at = now
        _log.error("AI to'xtab qoldi — qayta ishga tushirilmoqda")
        self.restart_all()

    def _is_current(self, cam_id: int, worker) -> bool:
        return self._workers.get(cam_id) is worker

    # ── Cleanup ───────────────────────────────────────────────────────────────

    def start_notifications(self) -> None:
        """Notification queue drain worker'ini ishga tushiradi (ilova umrida 1 marta).

        Kamera restart'larida to'xtatilmaydi — u mustaqil navbatni yuritadi va
        startda offline to'plangan joblarni drain qiladi.
        """
        if self._notification_worker and self._notification_worker.isRunning():
            return
        worker = NotificationWorker(self.db, self.cfg)
        worker.finished.connect(lambda w=worker: self._forget_stopping_worker(w))
        self._notification_worker = worker
        worker.start()

    def start_cleanup(self) -> None:
        """Tozalashni ishga tushiradi: startda va keyin har 24 soatda.

        Sozlamalar har safar yangidan o'qiladi (foydalanuvchi o'zgartirgan bo'lishi mumkin).
        """
        if not self._cleanup_timer.isActive():
            self._cleanup_timer.start()
        if self._cleanup_worker and self._cleanup_worker.isRunning():
            return
        worker = CleanupWorker(
            self.db,
            self.cfg,
            keep_days=int(self.cfg.get("keep_files_days", 7) or 7),
            cleanup_files=bool(self.cfg.get("cleanup_files", False)),
            keep_db_days=int(self.cfg.get("keep_db_days", 365) or 365),
        )
        worker.finished_cleanup.connect(
            lambda info: self.cleanup_status.emit(
                f"Tozalash bajarildi: {info.get('deleted_rows', 0)} yozuv, "
                f"{info.get('deleted_files')} fayl"
            )
        )
        worker.error_occurred.connect(
            lambda msg: self.cleanup_status.emit(f"Tozalash xatosi: {msg[:60]}")
        )
        worker.finished.connect(lambda w=worker: self._forget_stopping_worker(w))
        self._cleanup_worker = worker
        worker.start()

    # ── Pauza / frame emission ──────────────────────────────────────────────

    def toggle_pause_all(self) -> bool | None:
        if not self._workers:
            return None
        paused = not self.is_paused()
        self.set_paused(paused)
        return paused

    def set_paused(self, paused: bool) -> None:
        for worker in self._workers.values():
            if paused:
                worker.pause()
            else:
                worker.resume()
        self.pause_changed.emit(paused)

    def set_focus_camera(self, cam_id: int | None) -> None:
        """Katta oynada ko'rsatilayotgan kamera to'liq sifatda (display_focus_width),
        qolganlari display_max_width da uzatiladi — CPU/QImage trafigi tejaladi."""
        self._focus_cam = int(cam_id) if cam_id is not None else None
        for cid, worker in self._workers.items():
            self._apply_display_width(cid, worker)

    def _apply_display_width(self, cam_id, worker) -> None:
        if not hasattr(worker, "set_display_width"):
            return
        focus = getattr(self, "_focus_cam", None)
        if focus is not None and int(cam_id) == focus:
            worker.set_display_width(int(self.cfg.get("display_focus_width", 1920)))
        else:
            worker.set_display_width(None)

    def set_frame_emission(self, enabled: bool) -> None:
        """Faqat Dashboard/Cameras sahifasi ko'rinib turganda True."""
        self._emit_frames = bool(enabled)
        for worker in self._workers.values():
            if hasattr(worker, "set_emit_frames"):
                worker.set_emit_frames(self._emit_frames)

    # ── Worker signallari ────────────────────────────────────────────────────

    def _on_stats(self, cam_id: int, stats: dict) -> None:
        self.latest_stats[cam_id] = dict(stats)
        if stats.get("connected", False):
            self.latest_errors.pop(cam_id, None)
        self.persons_per_cam[cam_id] = stats.get("active_persons", 0)
        self.stats_updated.emit(cam_id, stats)

    def _on_status(self, cam_id: int, text: str) -> None:
        self.latest_status[cam_id] = text
        self.status_changed.emit(cam_id, text)

    def _on_error(self, cam_id: int, msg: str) -> None:
        self.latest_errors[cam_id] = msg
        self.error_occurred.emit(cam_id, msg)

    def _on_model_loaded(self, cam_id: int) -> None:
        self.model_loaded_cameras.add(cam_id)
        self.model_loaded.emit(cam_id)

    def _forget_stopping_worker(self, worker) -> None:
        if worker in self._stopping_workers:
            self._stopping_workers.remove(worker)
        if worker in _ORPHAN_THREADS:
            _ORPHAN_THREADS.remove(worker)
