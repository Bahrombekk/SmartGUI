"""
SQLite ma'lumotlar bazasi — buzilishlar jurnali.

Thread-local ulanishlar: har thread o'z connection'iga ega.
WAL mode: bir vaqtda ko'p o'qish + 1 yozish (Python lock kutilmaydi).
"""

import logging
import sqlite3
import threading
from datetime import datetime, date, timedelta
from pathlib import Path
import json
import time

from app.domain.violation_types import HELMET_STATS_SQL

_log = logging.getLogger(__name__)


DB_FILE = "smartgui.db"

# Backend'ga hali yetib bormagan buzilishlar — retention ularni o'chirmaydi.
UNSYNCED_STATUSES = ("queued", "local", "failed")

# Faqat shu xabarlar haqiqiy buzilish (corruption) belgisi. "database is
# locked", "readonly", "disk I/O error" kabi OperationalError'lar sog' bazada
# ham bo'ladi — ular uchun karantin qilinmaydi.
_CORRUPTION_MARKERS = ("malformed", "not a database", "file is encrypted")


def is_corruption_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _CORRUPTION_MARKERS)


class ViolationsDB:
    """Buzilishlar (violations) jurnalini SQLite da boshqarish."""

    def __init__(self, db_path: str = DB_FILE):
        self.db_path = db_path
        self._write_lock = threading.Lock()   # Faqat yozish uchun
        self._local = threading.local()        # Thread-local ulanishlar
        self.recovered_from_corruption = False
        self.recovery_backup_paths: list[str] = []
        try:
            self._init_db()
            self._ensure_healthy()
        except sqlite3.DatabaseError as exc:
            if not is_corruption_error(exc):
                # Band/faqat-o'qish/disk xatosi — baza sog', uni ko'chirmaymiz.
                _log.error("Ma'lumotlar bazasini ochib bo'lmadi (%s): %s", self.db_path, exc)
                self.close_current_thread()
                raise
            _log.error("Baza buzilgan (%s), karantinga olinadi: %s", self.db_path, exc)
            self._quarantine_corrupt_db()
            self._init_db()

    # ── Ulanish ────────────────────────────────────────────────────────────

    def _conn(self) -> sqlite3.Connection:
        """
        Thread-local persistent connection.
        Har thread o'z ulanishini bir marta yaratadi va qayta ishlatadi.
        WAL mode: o'qish operatsiyalari lock kutmaydi.
        """
        conn = getattr(self._local, 'conn', None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, check_same_thread=False)
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA busy_timeout=3000")  # 3s kutib turadi, error emas
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA cache_size=4000")
                conn.execute("PRAGMA temp_store=MEMORY")
            except sqlite3.Error:
                # Ochiq qolgan ulanish Windows'da faylni band qiladi — karantin
                # (fayl ko'chirish) ishlamay qoladi.
                conn.close()
                raise
            self._local.conn = conn
        return conn

    def close_current_thread(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    def _ensure_healthy(self) -> None:
        # quick_check — integrity_check'dan ancha tez (indeks mosligini
        # tekshirmaydi), har startda ishlatish uchun yetarli.
        conn = self._conn()
        row = conn.execute("PRAGMA quick_check").fetchone()
        result = row[0] if row else "quick_check failed"
        if result != "ok":
            raise sqlite3.DatabaseError(f"database disk image is malformed: {result}")

    def _quarantine_corrupt_db(self) -> None:
        self.close_current_thread()
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        main_moved = False
        for suffix in ("", "-wal", "-shm"):
            path = Path(f"{self.db_path}{suffix}")
            if not path.exists():
                continue
            backup = path.with_name(f"{path.name}.corrupt.{stamp}")
            try:
                path.replace(backup)
                self.recovery_backup_paths.append(str(backup))
                if suffix == "":
                    main_moved = True
            except OSError:
                pass
        if Path(str(self.db_path)).exists() and not main_moved:
            original = Path(str(self.db_path))
            self.db_path = str(original.with_name(f"{original.stem}_recovered{original.suffix}"))
        self.recovered_from_corruption = True
        time.sleep(0.05)

    def _init_db(self):
        """Jadvallarni yaratish (mavjud bo'lmasa)."""
        with self._write_lock:
            conn = self._conn()
            conn.execute("""
                CREATE TABLE IF NOT EXISTS violations (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp       INTEGER NOT NULL,
                    track_id        INTEGER NOT NULL,
                    crop_path       TEXT    DEFAULT '',
                    full_path       TEXT    DEFAULT '',
                    camera_name     TEXT    DEFAULT '',
                    confidence      REAL    DEFAULT 0.0,
                    created_at      TEXT    NOT NULL
                )
            """)
            self._ensure_column(conn, "violations", "violation_type", "TEXT DEFAULT 'no_helmet'")
            self._ensure_column(conn, "violations", "camera_id", "INTEGER")
            self._ensure_column(conn, "violations", "department_id", "INTEGER")
            self._ensure_column(conn, "violations", "employee_id", "TEXT")
            self._ensure_column(conn, "violations", "employee_name", "TEXT DEFAULT ''")
            self._ensure_column(conn, "violations", "identity_confidence", "REAL DEFAULT 0.0")
            self._ensure_column(conn, "violations", "sync_status", "TEXT DEFAULT 'queued'")
            # Hodisalar sahifasi: ko'rib chiqish holati (new | review | confirmed | rejected)
            self._ensure_column(conn, "violations", "review_status", "TEXT DEFAULT 'new'")
            # Odam yaqinlashganda olingan eng yaxshi yuz kadri (dalil rasmlari o'zgarmaydi)
            self._ensure_column(conn, "violations", "face_path", "TEXT DEFAULT ''")
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_violations_timestamp
                ON violations (timestamp)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_violations_camera_time
                ON violations (camera_name, timestamp)
            """)
            # Hodisalar sahifasi filtrlari (bo'lim / ko'rib chiqish holati) uchun
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_violations_dept_time
                ON violations (department_id, timestamp)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_violations_review_time
                ON violations (review_status, timestamp)
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS employees (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    employee_id     TEXT NOT NULL UNIQUE,
                    first_name      TEXT DEFAULT '',
                    last_name       TEXT DEFAULT '',
                    department_id   INTEGER,
                    photo_path      TEXT DEFAULT '',
                    active          INTEGER DEFAULT 1,
                    created_at      INTEGER NOT NULL,
                    updated_at      INTEGER NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS face_embeddings (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    employee_id     TEXT NOT NULL,
                    model_version   TEXT NOT NULL,
                    embedding       BLOB NOT NULL,
                    created_at      INTEGER NOT NULL,
                    UNIQUE(employee_id, model_version)
                )
            """)
            # Rasm(lar) imzosi — rasm almashtirilsa embedding qayta hisoblanadi
            self._ensure_column(conn, "face_embeddings", "source_sig", "TEXT DEFAULT ''")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS cameras (
                    id              INTEGER PRIMARY KEY,
                    name            TEXT NOT NULL,
                    rtsp_url        TEXT DEFAULT '',
                    company_id      TEXT DEFAULT '',
                    department_id   INTEGER,
                    enabled         INTEGER DEFAULT 1,
                    access_mode     TEXT DEFAULT 'department',
                    allowed_department_ids TEXT DEFAULT '[]',
                    allowed_employee_ids   TEXT DEFAULT '[]',
                    polygon_points  TEXT DEFAULT '[]',
                    updated_at      INTEGER NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS notification_jobs (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    channel         TEXT NOT NULL,
                    payload         TEXT NOT NULL,
                    status          TEXT NOT NULL DEFAULT 'pending',
                    retry_count     INTEGER NOT NULL DEFAULT 0,
                    last_error      TEXT DEFAULT '',
                    created_at      INTEGER NOT NULL,
                    updated_at      INTEGER NOT NULL,
                    sent_at         INTEGER
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_notification_jobs_status
                ON notification_jobs (status, created_at)
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS daily_stats (
                    date        TEXT NOT NULL,
                    camera_name TEXT NOT NULL,
                    detections  INTEGER DEFAULT 0,
                    PRIMARY KEY (date, camera_name)
                )
            """)
            conn.commit()

    def _ensure_column(self, conn: sqlite3.Connection, table: str, column: str, ddl: str):
        cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    # ── Yozish (write lock kerak) ──────────────────────────────────────────

    def add_violation(
        self,
        track_id: int,
        crop_path: str = "",
        full_path: str = "",
        camera_name: str = "",
        confidence: float = 0.0,
        timestamp: int = 0,
        violation_type: str = "no_helmet",
        camera_id: int | None = None,
        department_id: int | None = None,
        employee_id: str | None = None,
        employee_name: str = "",
        identity_confidence: float = 0.0,
        sync_status: str = "queued",
    ) -> int:
        """Yangi buzilish yozuvi qo'shish. Yangi record ID qaytaradi."""
        violation = dict(
            track_id=track_id, crop_path=crop_path, full_path=full_path,
            camera_name=camera_name, confidence=confidence, timestamp=timestamp,
            violation_type=violation_type, camera_id=camera_id,
            department_id=department_id, employee_id=employee_id,
            employee_name=employee_name, identity_confidence=identity_confidence,
            sync_status=sync_status,
        )
        with self._write_lock:
            conn = self._conn()
            vid = self._insert_violation(conn, violation)
            conn.commit()
            return vid

    @staticmethod
    def _insert_violation(conn: sqlite3.Connection, v: dict) -> int:
        timestamp = int(v.get("timestamp") or 0) or int(datetime.now().timestamp())
        created_at = datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")
        cur = conn.execute("""
            INSERT INTO violations
                (timestamp, track_id, crop_path, full_path,
                 camera_name, confidence, created_at, violation_type,
                 camera_id, department_id, employee_id, employee_name,
                 identity_confidence, sync_status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (timestamp, v.get("track_id", -1), v.get("crop_path", ""), v.get("full_path", ""),
              v.get("camera_name", ""), v.get("confidence", 0.0), created_at,
              v.get("violation_type", "no_helmet"), v.get("camera_id"), v.get("department_id"),
              v.get("employee_id"), v.get("employee_name", ""),
              v.get("identity_confidence", 0.0), v.get("sync_status", "queued")))
        return cur.lastrowid

    @staticmethod
    def _insert_job(conn: sqlite3.Connection, channel: str, payload: dict, now: int) -> int:
        cur = conn.execute("""
            INSERT INTO notification_jobs
                (channel, payload, status, retry_count, last_error, created_at, updated_at)
            VALUES (?, ?, 'pending', 0, '', ?, ?)
        """, (channel, json.dumps(payload, ensure_ascii=False), now, now))
        return cur.lastrowid

    def add_violation_with_jobs(self, violation: dict,
                                jobs: list[tuple[str, dict]]) -> tuple[int, list[int]]:
        """Buzilish + uning notification joblarini BITTA tranzaksiyada yozadi.

        Oraliqda dastur yiqilsa ham "yozuv bor, job yo'q" holati bo'lmaydi.
        Har job payload'iga `violation_id` qo'shiladi. (violation_id, job_ids)
        qaytaradi.
        """
        now = int(datetime.now().timestamp())
        with self._write_lock:
            conn = self._conn()
            try:
                vid = self._insert_violation(conn, violation)
                job_ids = [
                    self._insert_job(conn, channel, {**payload, "violation_id": vid}, now)
                    for channel, payload in jobs
                ]
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return vid, job_ids

    def add_notification_job(self, channel: str, payload: dict) -> int:
        now = int(datetime.now().timestamp())
        with self._write_lock:
            conn = self._conn()
            job_id = self._insert_job(conn, channel, payload, now)
            conn.commit()
            return job_id

    def claim_notification_job(self, job_id: int) -> bool:
        """Jobni atomar egallaydi: faqat 'pending' bo'lsa 'sending' qiladi.

        Boshqa worker/nusxa allaqachon olgan bo'lsa False — yubormaymiz.
        """
        now = int(datetime.now().timestamp())
        with self._write_lock:
            conn = self._conn()
            cur = conn.execute(
                "UPDATE notification_jobs SET status='sending', updated_at=?"
                " WHERE id=? AND status='pending'",
                (now, job_id),
            )
            conn.commit()
            return cur.rowcount == 1

    def reset_stale_sending_jobs(self) -> int:
        """Oldingi sessiyada yuborilayotganda qolib ketgan joblarni navbatga qaytaradi.

        Faqat startda chaqiriladi (yagona nusxa kafolatlangan holda).
        """
        now = int(datetime.now().timestamp())
        with self._write_lock:
            conn = self._conn()
            cur = conn.execute(
                "UPDATE notification_jobs SET status='pending', updated_at=?"
                " WHERE status='sending'",
                (now,),
            )
            conn.commit()
            return cur.rowcount

    def update_notification_job(self, job_id: int, **kwargs) -> None:
        allowed = {"status", "last_error", "sent_at", "payload"}
        data = {k: v for k, v in kwargs.items() if k in allowed}
        if not data:
            return
        if isinstance(data.get("payload"), dict):
            data["payload"] = json.dumps(data["payload"], ensure_ascii=False)
        data["updated_at"] = int(datetime.now().timestamp())
        assignments = ", ".join(f"{key}=?" for key in data)
        with self._write_lock:
            conn = self._conn()
            conn.execute(
                f"UPDATE notification_jobs SET {assignments} WHERE id=?",
                [*data.values(), job_id],
            )
            conn.commit()

    def increment_notification_retry(self, job_id: int, last_error: str) -> None:
        now = int(datetime.now().timestamp())
        with self._write_lock:
            conn = self._conn()
            conn.execute("""
                UPDATE notification_jobs
                SET status='pending',
                    retry_count=retry_count + 1,
                    last_error=?,
                    updated_at=?
                WHERE id=?
            """, (last_error, now, job_id))
            conn.commit()

    def get_pending_notification_jobs(self, limit: int = 50) -> list[dict]:
        conn = self._conn()
        rows = conn.execute("""
            SELECT * FROM notification_jobs
            WHERE status='pending'
            ORDER BY retry_count ASC, created_at ASC
            LIMIT ?
        """, (limit,)).fetchall()
        return [dict(r) for r in rows]

    def upsert_employee(
        self,
        *,
        employee_id: str,
        first_name: str = "",
        last_name: str = "",
        photo_path: str = "",
        department_id: int | None = None,
        active: bool = True,
    ) -> None:
        now = int(datetime.now().timestamp())
        with self._write_lock:
            conn = self._conn()
            conn.execute("""
                INSERT INTO employees
                    (employee_id, first_name, last_name, department_id, photo_path,
                     active, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(employee_id) DO UPDATE SET
                    first_name=excluded.first_name,
                    last_name=excluded.last_name,
                    department_id=excluded.department_id,
                    photo_path=excluded.photo_path,
                    active=excluded.active,
                    updated_at=excluded.updated_at
            """, (employee_id, first_name, last_name, department_id, photo_path,
                  1 if active else 0, now, now))
            conn.commit()

    def get_employee_by_employee_id(self, employee_id: str) -> dict | None:
        conn = self._conn()
        row = conn.execute(
            "SELECT * FROM employees WHERE employee_id=?",
            (employee_id,),
        ).fetchone()
        return dict(row) if row else None

    def upsert_face_embedding(
        self,
        *,
        employee_id: str,
        model_version: str,
        embedding: bytes,
        created_at: int,
        source_sig: str = "",
    ) -> None:
        with self._write_lock:
            conn = self._conn()
            conn.execute("""
                INSERT INTO face_embeddings
                    (employee_id, model_version, embedding, created_at, source_sig)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(employee_id, model_version) DO UPDATE SET
                    embedding=excluded.embedding,
                    created_at=excluded.created_at,
                    source_sig=excluded.source_sig
            """, (employee_id, model_version, embedding, created_at, source_sig))
            conn.commit()

    def delete_face_embedding(self, employee_id: str, model_version: str) -> None:
        with self._write_lock:
            conn = self._conn()
            conn.execute(
                "DELETE FROM face_embeddings WHERE employee_id=? AND model_version=?",
                (employee_id, model_version),
            )
            conn.commit()

    def get_face_embedding(self, employee_id: str, model_version: str) -> dict | None:
        conn = self._conn()
        row = conn.execute("""
            SELECT * FROM face_embeddings
            WHERE employee_id=? AND model_version=?
        """, (employee_id, model_version)).fetchone()
        return dict(row) if row else None

    def get_face_embeddings(self, model_version: str) -> list[dict]:
        conn = self._conn()
        rows = conn.execute("""
            SELECT * FROM face_embeddings
            WHERE model_version=?
        """, (model_version,)).fetchall()
        return [dict(r) for r in rows]

    def upsert_camera(self, camera: dict) -> None:
        now = int(datetime.now().timestamp())
        with self._write_lock:
            conn = self._conn()
            conn.execute("""
                INSERT INTO cameras
                    (id, name, rtsp_url, company_id, department_id, enabled, access_mode,
                     allowed_department_ids, allowed_employee_ids, polygon_points, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name,
                    rtsp_url=excluded.rtsp_url,
                    company_id=excluded.company_id,
                    department_id=excluded.department_id,
                    enabled=excluded.enabled,
                    access_mode=excluded.access_mode,
                    allowed_department_ids=excluded.allowed_department_ids,
                    allowed_employee_ids=excluded.allowed_employee_ids,
                    polygon_points=excluded.polygon_points,
                    updated_at=excluded.updated_at
            """, (
                camera.get("id"),
                camera.get("name", "Camera"),
                camera.get("rtsp_url", ""),
                camera.get("company_id", ""),
                camera.get("department_id"),
                1 if camera.get("enabled", True) else 0,
                camera.get("access_mode", "department"),
                json.dumps(camera.get("allowed_department_ids", []), ensure_ascii=False),
                json.dumps(camera.get("allowed_employee_ids", []), ensure_ascii=False),
                json.dumps(camera.get("polygon_points", []), ensure_ascii=False),
                now,
            ))
            conn.commit()

    def cleanup_old(self, keep_days: int = 365, keep_local: bool = True) -> int:
        """keep_days kundan eski buzilish yozuvlarini o'chiradi.

        Backend'ga hali yuborilmagan yozuvlar (queued/failed) hech qachon
        o'chirilmaydi — ular sync bo'lgach keyingi tozalashda ketadi.
        `local` (backend o'chiq paytda yozilgan) — faqat keep_local=True bo'lsa
        saqlanadi; backend ishlatilmasa ular ham muddati o'tgach o'chadi.
        O'chirilgan qatorlar sonini qaytaradi.
        """
        cutoff = int((datetime.now() - timedelta(days=max(1, int(keep_days)))).timestamp())
        protected = tuple(s for s in UNSYNCED_STATUSES if keep_local or s != "local")
        marks = ", ".join("?" for _ in protected)
        with self._write_lock:
            conn = self._conn()
            cur = conn.execute(
                "DELETE FROM violations WHERE timestamp < ?"
                f" AND COALESCE(sync_status, '') NOT IN ({marks})",
                (cutoff, *protected),
            )
            conn.commit()
            return cur.rowcount

    def get_unsynced_image_paths(self) -> set[str]:
        """Hali yuborilmagan buzilishlar rasmlari — fayl tozalash ularni o'chirmasin."""
        marks = ", ".join("?" for _ in UNSYNCED_STATUSES)
        rows = self._conn().execute(
            "SELECT crop_path, full_path FROM violations"
            f" WHERE COALESCE(sync_status, '') IN ({marks})",
            UNSYNCED_STATUSES,
        ).fetchall()
        return {str(p) for r in rows for p in (r[0], r[1]) if p}

    def cleanup_notification_jobs(self, keep_days: int = 7) -> int:
        """Yuborilgan/abadiy xato/rad etilgan joblarni keep_days kundan keyin o'chiradi.

        'pending'/'sending' joblar (hali navbatda) tegilmaydi. O'chirilgan
        qatorlar sonini qaytaradi.
        """
        cutoff = int((datetime.now() - timedelta(days=keep_days)).timestamp())
        with self._write_lock:
            conn = self._conn()
            cur = conn.execute(
                "DELETE FROM notification_jobs"
                " WHERE status IN ('sent', 'failed', 'rejected') AND updated_at < ?",
                (cutoff,),
            )
            conn.commit()
            return cur.rowcount

    def set_review_status(self, violation_id: int, status: str) -> bool:
        """Hodisaning ko'rib chiqish holatini yangilaydi (new/review/confirmed/rejected)."""
        if status not in ("new", "review", "confirmed", "rejected"):
            return False
        try:
            with self._write_lock:
                self._conn().execute("UPDATE violations SET review_status=? WHERE id=?",
                                     (status, int(violation_id)))
                self._conn().commit()
            return True
        except Exception as exc:
            _log.warning("review_status yangilanmadi: %s", exc)
            return False

    def update_violation_sync_status(
        self,
        track_id: int,
        timestamp: int,
        camera_name: str,
        sync_status: str,
    ) -> None:
        """Buzilish qatorining sync_status'ini yangilaydi (best-effort).

        notification job payload'ida violation id yo'q, shuning uchun
        (track_id, timestamp, camera_name) bo'yicha moslashtiriladi.
        """
        with self._write_lock:
            conn = self._conn()
            conn.execute(
                "UPDATE violations SET sync_status=?"
                " WHERE track_id=? AND timestamp=? AND camera_name=?",
                (sync_status, track_id, timestamp, camera_name),
            )
            conn.commit()

    def update_violation_identity(self, track_id: int, camera_name: str, employee_id: str,
                                  employee_name: str, confidence: float, since_ts: int) -> int:
        """Xodim keyinroq (bir necha kadrdan so'ng) tanilsa — shu track'ning yaqindagi
        xodimsiz buzilish yozuvlariga qo'shiladi. Yangilangan qatorlar sonini qaytaradi."""
        with self._write_lock:
            conn = self._conn()
            cur = conn.execute(
                "UPDATE violations SET employee_id=?, employee_name=?, identity_confidence=?"
                " WHERE track_id=? AND camera_name=? AND timestamp>=?"
                " AND (employee_id IS NULL OR employee_id='')",
                (employee_id, employee_name, float(confidence), track_id, camera_name, since_ts),
            )
            conn.commit()
            return cur.rowcount

    def update_violation_face(self, track_id: int, camera_name: str, face_path: str,
                              since_ts: int) -> list[str] | None:
        """Shu track hodisalariga yaxshiroq yuz kadrini qo'yadi. Almashtirilgan eski
        fayllar ro'yxatini qaytaradi; mos hodisa bo'lmasa — None."""
        where = " WHERE track_id=? AND camera_name=? AND timestamp>=?"
        key = (track_id, camera_name, since_ts)
        with self._write_lock:
            conn = self._conn()
            rows = conn.execute("SELECT face_path FROM violations" + where, key).fetchall()
            if not rows:
                return None
            conn.execute("UPDATE violations SET face_path=?" + where, (face_path, *key))
            conn.commit()
        return sorted({r["face_path"] for r in rows if r["face_path"] and r["face_path"] != face_path})

    def add_telegram_edit_jobs(self, track_id: int, camera_name: str, since_ts: int) -> int:
        """Telegramga ketgan (yoki navbatdagi) xabarlar rasmini yaqin kadrga almashtirish ishi.

        Hali bajarilmagan ish bo'lsa takrorlanmaydi: rasm yo'li yuborish paytida o'qiladi."""
        now = int(datetime.now().timestamp())
        with self._write_lock:
            conn = self._conn()
            ids = [r["id"] for r in conn.execute(
                "SELECT id FROM violations WHERE track_id=? AND camera_name=? AND timestamp>=?"
                " AND COALESCE(face_path,'') != ''", (track_id, camera_name, since_ts))]
            added = 0
            for vid in ids:
                if self._telegram_job(conn, "telegram", vid) is None:
                    continue
                job = self._telegram_job(conn, "telegram_edit", vid)
                if job is not None and job["status"] == "pending":
                    continue
                self._insert_job(conn, "telegram_edit", {"violation_id": vid}, now)
                added += 1
            conn.commit()
            return added

    @staticmethod
    def _telegram_job(conn: sqlite3.Connection, channel: str, violation_id: int):
        return conn.execute(
            "SELECT * FROM notification_jobs WHERE channel=?"
            " AND json_extract(payload, '$.violation_id')=? ORDER BY id DESC LIMIT 1",
            (channel, violation_id)).fetchone()

    def get_telegram_edit_context(self, violation_id: int) -> tuple[dict | None, dict | None]:
        """(hodisa, uning asl telegram job'i) — topilmasa None."""
        conn = self._conn()
        v = conn.execute("SELECT * FROM violations WHERE id=?", (violation_id,)).fetchone()
        job = self._telegram_job(conn, "telegram", violation_id)
        return (dict(v) if v else None), (dict(job) if job else None)

    def get_unsynced_violations(self, limit: int = 1000) -> list[dict]:
        """Hech qachon navbatga qo'yilmagan buzilishlar (eng eskisidan boshlab).

        'queued' — job yaratilgan, 'synced' — yuborilgan. Qolgani backfill
        uchun: 'local' (o'sha paytda backend o'chiq edi) va 'failed' (job
        retry'lari tugagan — masalan uzoq internet uzilishi). 'rejected' —
        backend uni abadiy rad etgan (4xx), qayta yuborilmaydi. 'internal' —
        backend'ga umuman yuborilmaydigan tur (taqiqlangan vaqt).
        """
        conn = self._conn()
        rows = conn.execute(
            "SELECT * FROM violations"
            " WHERE COALESCE(sync_status, '') NOT IN ('queued', 'synced', 'rejected', 'internal')"
            " ORDER BY timestamp ASC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    # ── O'qish (lock shart emas — WAL mode) ───────────────────────────────

    def get_violations(
        self,
        date_from: date = None,
        date_to: date = None,
        limit: int = 500,
        offset: int = 0,
        camera_name: str | None = None,
        violation_type: str | None = None,
        department_id: int | None = None,
    ) -> list[dict]:
        """
        Buzilishlarni filtrlangan holda olish.
        Lock kutilmaydi — WAL mode bir vaqtda ko'p o'qishga ruxsat beradi.
        """
        conditions = []
        params = []

        if date_from:
            ts_from = int(datetime.combine(date_from, datetime.min.time()).timestamp())
            conditions.append("timestamp >= ?")
            params.append(ts_from)

        if date_to:
            ts_to = int(datetime.combine(date_to, datetime.max.time()).timestamp())
            conditions.append("timestamp <= ?")
            params.append(ts_to)

        if camera_name:
            conditions.append("camera_name = ?")
            params.append(camera_name)

        if violation_type:
            conditions.append("violation_type = ?")
            params.append(violation_type)

        if department_id is not None:
            conditions.append("department_id = ?")
            params.append(department_id)

        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        params += [limit, offset]

        conn = self._conn()
        rows = conn.execute(f"""
            SELECT * FROM violations
            {where}
            ORDER BY timestamp DESC
            LIMIT ? OFFSET ?
        """, params).fetchall()
        return [dict(r) for r in rows]

    def get_today_count(self, violation_type: str | None = None) -> int:
        """Bugungi buzilishlar soni. Lock kutilmaydi."""
        today = date.today()
        ts_from = int(datetime.combine(today, datetime.min.time()).timestamp())
        ts_to   = int(datetime.combine(today, datetime.max.time()).timestamp())
        conditions = ["timestamp BETWEEN ? AND ?"]
        params: list = [ts_from, ts_to]
        if violation_type:
            conditions.append("violation_type = ?")
            params.append(violation_type)
        else:
            conditions.append(HELMET_STATS_SQL)     # taqiqlangan vaqt — buzilish emas, alohida hodisa
        conn = self._conn()
        row = conn.execute(
            "SELECT COUNT(*) as cnt FROM violations WHERE " + " AND ".join(conditions),
            params,
        ).fetchone()
        return row["cnt"] if row else 0

    def get_day_count(self, day: date, violation_type: str | None = None) -> int:
        """Berilgan kundagi buzilishlar soni (masalan, kecha bilan taqqoslash uchun)."""
        ts_from = int(datetime.combine(day, datetime.min.time()).timestamp())
        ts_to   = int(datetime.combine(day, datetime.max.time()).timestamp())
        conditions = ["timestamp BETWEEN ? AND ?"]
        params: list = [ts_from, ts_to]
        if violation_type:
            conditions.append("violation_type = ?")
            params.append(violation_type)
        row = self._conn().execute(
            "SELECT COUNT(*) as cnt FROM violations WHERE " + " AND ".join(conditions),
            params,
        ).fetchone()
        return row["cnt"] if row else 0

    def get_day_detections_total(self, day: date) -> int:
        """Berilgan kundagi barcha kameralar deteksiyalari yig'indisi."""
        row = self._conn().execute(
            "SELECT COALESCE(SUM(detections), 0) AS total FROM daily_stats WHERE date = ?",
            (day.isoformat(),),
        ).fetchone()
        return int(row["total"]) if row else 0

    def get_today_count_for_camera(self, camera_id=None, camera_name: str = "") -> int:
        """Shu kameraning bugungi buzilishlari (camera_id bo'lmasa nomi bo'yicha)."""
        today = date.today()
        ts_from = int(datetime.combine(today, datetime.min.time()).timestamp())
        ts_to = int(datetime.combine(today, datetime.max.time()).timestamp())
        if camera_id is not None:
            cond, param = "camera_id = ?", camera_id
        else:
            cond, param = "camera_name = ?", camera_name
        row = self._conn().execute(
            f"SELECT COUNT(*) AS cnt FROM violations WHERE timestamp BETWEEN ? AND ? AND {cond} AND {HELMET_STATS_SQL}",
            (ts_from, ts_to, param),
        ).fetchone()
        return int(row["cnt"]) if row else 0

    def get_today_counts_by_camera(self) -> dict[int, int]:
        today = date.today()
        ts_from = int(datetime.combine(today, datetime.min.time()).timestamp())
        ts_to = int(datetime.combine(today, datetime.max.time()).timestamp())
        conn = self._conn()
        rows = conn.execute(f"""
            SELECT camera_id, COUNT(*) AS cnt
            FROM violations
            WHERE timestamp BETWEEN ? AND ? AND camera_id IS NOT NULL AND {HELMET_STATS_SQL}
            GROUP BY camera_id
        """, (ts_from, ts_to)).fetchall()
        return {int(row["camera_id"]): int(row["cnt"]) for row in rows}

    # ── Kunlik deteksiya statistikasi ─────────────────────────────────────

    def get_daily_detections(self, camera_name: str) -> int:
        """Bugungi saqlangan deteksiya sonini qaytaradi."""
        today_str = date.today().isoformat()
        row = self._conn().execute(
            "SELECT detections FROM daily_stats WHERE date = ? AND camera_name = ?",
            (today_str, camera_name),
        ).fetchone()
        return int(row["detections"]) if row else 0

    def set_daily_detections(self, camera_name: str, count: int):
        """Bugungi deteksiya sonini saqlaydi (upsert)."""
        today_str = date.today().isoformat()
        with self._write_lock:
            self._conn().execute(
                "INSERT INTO daily_stats (date, camera_name, detections) VALUES (?, ?, ?)"
                " ON CONFLICT(date, camera_name) DO UPDATE SET detections = excluded.detections",
                (today_str, camera_name, int(count)),
            )
            self._conn().commit()

    def get_total_count(self) -> int:
        """Jami buzilishlar soni."""
        conn = self._conn()
        row = conn.execute("SELECT COUNT(*) as cnt FROM violations").fetchone()
        return row["cnt"] if row else 0

    def get_count_between(
        self,
        ts_from: int,
        ts_to: int,
        camera_name: str | None = None,
        department_id: int | None = None,
    ) -> int:
        """Berilgan timestamp oralig'idagi buzilishlar soni."""
        conditions = ["timestamp BETWEEN ? AND ?"]
        params: list = [ts_from, ts_to]
        if camera_name:
            conditions.append("camera_name = ?")
            params.append(camera_name)
        if department_id is not None:
            conditions.append("department_id = ?")
            params.append(department_id)
        conn = self._conn()
        row = conn.execute(
            "SELECT COUNT(*) as cnt FROM violations WHERE " + " AND ".join(conditions),
            params,
        ).fetchone()
        return row["cnt"] if row else 0

    @staticmethod
    def _date_range_ts(date_from: date = None, date_to: date = None) -> tuple[int | None, int | None]:
        ts_from = int(datetime.combine(date_from, datetime.min.time()).timestamp()) if date_from else None
        ts_to = int(datetime.combine(date_to, datetime.max.time()).timestamp()) if date_to else None
        return ts_from, ts_to

    @staticmethod
    def _filter_sql(
        *,
        ts_from: int | None = None,
        ts_to: int | None = None,
        camera_name: str | None = None,
        department_id: int | None = None,
    ) -> tuple[str, list]:
        conditions = []
        params: list = []
        if ts_from is not None:
            conditions.append("timestamp >= ?")
            params.append(ts_from)
        if ts_to is not None:
            conditions.append("timestamp <= ?")
            params.append(ts_to)
        if camera_name:
            conditions.append("camera_name = ?")
            params.append(camera_name)
        if department_id is not None:
            conditions.append("department_id = ?")
            params.append(department_id)
        return ("WHERE " + " AND ".join(conditions)) if conditions else "", params

    def get_violations_count(
        self,
        date_from: date = None,
        date_to: date = None,
        camera_name: str | None = None,
        department_id: int | None = None,
    ) -> int:
        ts_from, ts_to = self._date_range_ts(date_from, date_to)
        where, params = self._filter_sql(
            ts_from=ts_from,
            ts_to=ts_to,
            camera_name=camera_name,
            department_id=department_id,
        )
        conn = self._conn()
        row = conn.execute(f"SELECT COUNT(*) AS cnt FROM violations {where}", params).fetchone()
        return row["cnt"] if row else 0

    def get_group_counts(
        self,
        field: str,
        *,
        date_from: date = None,
        date_to: date = None,
        camera_name: str | None = None,
        department_id: int | None = None,
        limit: int = 10,
    ) -> list[dict]:
        allowed = {"camera_name", "department_id", "violation_type"}
        if field not in allowed:
            raise ValueError(f"Unsupported group field: {field}")
        ts_from, ts_to = self._date_range_ts(date_from, date_to)
        where, params = self._filter_sql(
            ts_from=ts_from,
            ts_to=ts_to,
            camera_name=camera_name,
            department_id=department_id,
        )
        conn = self._conn()
        rows = conn.execute(
            f"""
            SELECT {field} AS key, COUNT(*) AS cnt
            FROM violations
            {where}
            GROUP BY {field}
            ORDER BY cnt DESC
            LIMIT ?
            """,
            params + [limit],
        ).fetchall()
        return [{"key": row["key"], "count": row["cnt"]} for row in rows]

    def get_peak_hour(
        self,
        *,
        date_from: date = None,
        date_to: date = None,
        camera_name: str | None = None,
        department_id: int | None = None,
    ) -> dict:
        ts_from, ts_to = self._date_range_ts(date_from, date_to)
        where, params = self._filter_sql(
            ts_from=ts_from,
            ts_to=ts_to,
            camera_name=camera_name,
            department_id=department_id,
        )
        conn = self._conn()
        row = conn.execute(
            f"""
            SELECT CAST(strftime('%H', datetime(timestamp, 'unixepoch', 'localtime')) AS INTEGER) AS hour,
                   COUNT(*) AS cnt
            FROM violations
            {where}
            GROUP BY hour
            ORDER BY cnt DESC
            LIMIT 1
            """,
            params,
        ).fetchone()
        return {"hour": row["hour"], "count": row["cnt"]} if row else {"hour": 14, "count": 0}

    def get_daily_counts(
        self,
        days: int = 30,
        camera_name: str | None = None,
        department_id: int | None = None,
    ) -> list[dict]:
        """Oxirgi N kun uchun kunlik buzilishlar soni. 1 ta GROUP BY query."""
        today = date.today()
        cutoff = today - timedelta(days=days - 1)
        ts_from = int(datetime.combine(cutoff, datetime.min.time()).timestamp())
        ts_to   = int(datetime.combine(today, datetime.max.time()).timestamp())
        extra_cond = ""
        extra_params: list = []
        if camera_name:
            extra_cond += " AND camera_name = ?"
            extra_params.append(camera_name)
        if department_id is not None:
            extra_cond += " AND department_id = ?"
            extra_params.append(department_id)
        conn = self._conn()
        rows = conn.execute(
            f"SELECT date(timestamp,'unixepoch','localtime') AS day, COUNT(*) AS cnt,"
            f" SUM(CASE WHEN COALESCE(violation_type,'no_helmet')='no_helmet' THEN 1 ELSE 0 END) AS nh"
            f" FROM violations WHERE timestamp BETWEEN ? AND ?{extra_cond} GROUP BY day",
            [ts_from, ts_to] + extra_params,
        ).fetchall()
        raw = {row["day"]: (row["cnt"], row["nh"] or 0) for row in rows}
        out = []
        for i in range(days - 1, -1, -1):
            day = today - timedelta(days=i)
            cnt, nh = raw.get(day.strftime("%Y-%m-%d"), (0, 0))
            out.append({"date": day.strftime("%m/%d"), "count": cnt,
                        "no_helmet": nh, "other": cnt - nh})
        return out

    def get_hourly_counts(self, target_date: date = None) -> list[dict]:
        """Berilgan kun uchun soatlik taqsimot. 1 ta GROUP BY query."""
        if target_date is None:
            target_date = date.today()
        ts_from = int(datetime.combine(target_date, datetime.min.time()).timestamp())
        ts_to   = int(datetime.combine(target_date, datetime.max.time()).timestamp())
        conn = self._conn()
        rows = conn.execute(f"""
            SELECT CAST(strftime('%H', datetime(timestamp, 'unixepoch', 'localtime')) AS INTEGER) AS hour,
                   COUNT(*) AS cnt
            FROM violations
            WHERE timestamp BETWEEN ? AND ? AND {HELMET_STATS_SQL}
            GROUP BY hour
        """, (ts_from, ts_to)).fetchall()
        raw = {row["hour"]: row["cnt"] for row in rows}
        return [{"hour": h, "count": raw.get(h, 0)} for h in range(24)]

    def get_hourly_counts_filtered(
        self,
        target_date: date = None,
        camera_name: str | None = None,
        department_id: int | None = None,
    ) -> list[dict]:
        if target_date is None:
            target_date = date.today()
        ts_from = int(datetime.combine(target_date, datetime.min.time()).timestamp())
        ts_to = int(datetime.combine(target_date, datetime.max.time()).timestamp())
        where, params = self._filter_sql(
            ts_from=ts_from,
            ts_to=ts_to,
            camera_name=camera_name,
            department_id=department_id,
        )
        conn = self._conn()
        rows = conn.execute(
            f"""
            SELECT CAST(strftime('%H', datetime(timestamp, 'unixepoch', 'localtime')) AS INTEGER) AS hour,
                   COUNT(*) AS cnt
            FROM violations
            {where}
            GROUP BY hour
            """,
            params,
        ).fetchall()
        raw = {row["hour"]: row["cnt"] for row in rows}
        return [{"hour": h, "count": raw.get(h, 0)} for h in range(24)]

    def get_weekly_counts(
        self,
        weeks: int = 8,
        camera_name: str | None = None,
        department_id: int | None = None,
    ) -> list[dict]:
        """Oxirgi N hafta uchun haftalik buzilishlar soni. Bitta aggregate query."""
        today = date.today()
        ranges = []
        for idx in range(weeks):
            i = weeks - 1 - idx
            week_end = today - timedelta(weeks=i)
            week_start = week_end - timedelta(days=6)
            ranges.append((week_start, week_end, f"W{week_end.isocalendar()[1]}"))
        ts_from = int(datetime.combine(ranges[0][0], datetime.min.time()).timestamp())
        ts_to = int(datetime.combine(ranges[-1][1], datetime.max.time()).timestamp())
        where, params = self._filter_sql(
            ts_from=ts_from,
            ts_to=ts_to,
            camera_name=camera_name,
            department_id=department_id,
        )
        conn = self._conn()
        rows = conn.execute(
            f"""
            SELECT timestamp
            FROM violations
            {where}
            """,
            params,
        ).fetchall()
        counts = [0] * len(ranges)
        for row in rows:
            dt = datetime.fromtimestamp(row["timestamp"]).date()
            for idx, (week_start, week_end, _label) in enumerate(ranges):
                if week_start <= dt <= week_end:
                    counts[idx] += 1
                    break
        return [
            {"week": label, "count": counts[idx]}
            for idx, (_start, _end, label) in enumerate(ranges)
        ]

    def get_distinct_camera_names(self) -> list[str]:
        """Violations jadvalidagi barcha unikal kamera nomlarini qaytaradi."""
        conn = self._conn()
        rows = conn.execute(
            "SELECT DISTINCT camera_name FROM violations"
            " WHERE camera_name IS NOT NULL AND camera_name != ''"
            " ORDER BY camera_name"
        ).fetchall()
        return [r["camera_name"] for r in rows]
