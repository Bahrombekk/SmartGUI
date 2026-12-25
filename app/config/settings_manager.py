"""
ConfigManager — settings.json ni o'qish/yozish.
Ko'p kamera qo'llab-quvvatlash bilan.
"""

import copy
import json
import os
import shutil
import time
from pathlib import Path

import logging

from app.shared.paths import resolve_model_path

_log = logging.getLogger(__name__)

SMARTHELMET_DEFAULT = ""

# Ilova bilan birga keladigan shlem modellari (Sozlamalar → AI model'da tanlanadi).
# (nom, nisbiy yo'l, qisqa tavsif)
MODEL_PRESETS = (
    # v4 — standart: asl data qayta augment (uzoqlashtirish mozaikasi) bilan o'qitilgan;
    # kesishma kameralarida kichik/uzoq odamlarni v2 dan ~1.5 baravar ko'p topadi
    ("v4", r"app\models\helmet_v4.pt", "Tavsiya etiladi · kichik va uzoq odamlarni yaxshi topadi"),
    # v5 — YOLO26m, 1280 px da o'qitilgan (o'lcham PRESET_IMGSZ orqali birga tanlanadi)
    ("v5", r"app\models\helmet_v5.pt", "Eng aniq, og‘irroq · 1280"),
    ("YOLO26s", r"app\models\helmet_yolo26s.pt", "Aniqroq · 9.5M parametr"),
    ("YOLO26n", r"app\models\helmet_yolo26n.pt", "Yengil va tez · 2.4M parametr"),
    ("v3", r"app\models\helmet_v3.pt", "Odamni yaxshiroq topadi · kesishma kameralari uchun"),
    ("v1 (eski)", r"app\models\helmet_v1.pt", "Oldingi versiya modeli"),
    # Sarbon (D:\Sarbon, tijoriy litsenziya toza): yengil G, 8.7M, 1024 px
    ("Sarbon yengil", r"app\models\sarbon_safezone_light.pt", "Sarbon detektori · 8.7M parametr · 1024"),
)
DEFAULT_MODEL_PATH = MODEL_PRESETS[0][1]
# Muayyan kirish o'lchamini talab qiladigan modellar; qolganlari — foydalanuvchi sozlamasi
PRESET_IMGSZ = {r"app\models\helmet_v5.pt": 1280}
DEFAULT_IMGSZ = 1024
_LEGACY_MODEL_PATH = "app/models/best.pt"


def _norm_path(path: str) -> str:
    return str(path or "").replace("\\", "/").strip().lower()


def model_preset_index(path: str) -> int:
    """model_path qaysi presetga mos (-1 — foydalanuvchining boshqa fayli)."""
    norm = _norm_path(path)
    if not norm:
        return -1
    for i, (_, rel, _) in enumerate(MODEL_PRESETS):
        rel_n = _norm_path(rel)
        if norm == rel_n or norm.endswith("/" + rel_n):
            return i
    return -1

# Default bitta kamera (namunaviy qiymatlar — real parol/IP yo'q)
_DEFAULT_CAMERA = {
    "id": 1,
    "name": "Kamera 1",
    "rtsp_url": "rtsp://<login>:<parol>@<kamera-ip>:554/Streaming/Channels/101",
    "company_id": "",
    "department_id": 1,
    "enabled": True,
    "access_mode": "department",
    "allowed_department_ids": [],
    "allowed_employee_ids": [],
    "polygon_points": [],
    "polygon_color": "#f97316",
}

_DEFAULT_DEPARTMENT = {
    "id": 1,
    "name": "Asosiy bino",
    "expanded": True,
}

DEFAULT_SETTINGS = {
    # SmartHelmet yo'li
    "smarthelmet_path": SMARTHELMET_DEFAULT,

    # Ko'p kamera ro'yxati
    "departments": [dict(_DEFAULT_DEPARTMENT)],
    "cameras": [dict(_DEFAULT_CAMERA)],
    "users": [],

    # Qayta ulanish (barcha kameralar uchun umumiy)
    "reconnect_delay": 3,
    "max_reconnects": 20,

    # Model
    "ai_model_enabled": False,
    "model_path": DEFAULT_MODEL_PATH,
    "confidence": 0.25,
    "yolo_imgsz": DEFAULT_IMGSZ,
    "person_class_id": 0,
    "use_gpu": True,
    "half_precision": False,
    "process_every_n": 1,

    # Detection
    "helmet_zone_bottom": 0.35,
    "helmet_iou_threshold": 0.15,
    "no_helmet_iou_threshold": 0.05,
    "confirmation_window": 10,
    "confirmation_threshold": 10,
    "violation_cooldown": 10,
    "helmet_class_ids": [1],
    "no_helmet_class_ids": [2],

    # Taqiqlangan vaqt: shu oraliqda odamning o'zi hodisa (boshlanish > tugash — tundan o'tadi)
    "after_hours_enabled": False,
    "after_hours_start": "22:00",
    "after_hours_end": "05:00",
    "after_hours_repeat_min": 5,       # bitta kameradan xabarlar orasidagi eng kam vaqt
    "after_hours_off_cameras": [],     # nazorat ishlamaydigan kamera id lari

    # Telegram
    "telegram_enabled": False,
    "telegram_token": "",
    "telegram_chat_ids": [],

    # Backend API (company_id endi kamera ichida)
    "backend_enabled": False,
    "backend_url": "",
    "backend_login": "",
    "backend_password": "",

    # Saqlash
    "save_violations": True,
    "violations_dir": "",
    "keep_files_days": 7,
    "cleanup_files": False,
    "keep_db_days": 365,          # bazadagi yozuvlar (yuborilmaganlar o'chirilmaydi)

    # FaceID / access roster
    "faceid_enabled": False,
    "faceid_threshold": 0.42,
    "faceid_min_face_px": 24,
    "access_roster_enabled": False,

    # Polygon
    "use_polygon": False,
    "polygon_points": [],

    # Interfeys
    "theme": "dark",
    "language": "uz",
    "display_max_width": 1280,
    "video_fps_limit": 25,
    "ai_fps_limit": 10,
    "inference_batch_size": 3,
    "cameras_per_model": 3,
    "violation_save_queue_size": 64,
    "show_fps": True,
    "show_stats": True,

    # Tracker
    "tracker_config": "",
    "tracking_strictness": "balanced",
    "tracker_iou_threshold": 0.15,
    "tracker_center_threshold": 1.25,
    "tracker_max_age": 150,
    "tracker_min_hits": 3,
    "helmet_status_window": 50,
    "helmet_status_threshold": 30,
}


MAX_CAMERAS = 32


class ConfigManager:
    """Ilova sozlamalarini boshqaruvchi klass."""

    def __init__(self, settings_file: str = "settings.json"):
        self.settings_file = Path(settings_file)
        self.last_save_error = ""
        # settings.json buzilgan bo'lsa — UI uchun tushunarli ogohlantirish (bo'sh = hammasi joyida)
        self.load_warning = ""
        self._settings: dict = {}
        self._load()

    @property
    def backup_file(self) -> Path:
        return self.settings_file.with_name(self.settings_file.name + ".bak")

    @staticmethod
    def _read_json_dict(path: Path) -> dict:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("settings fayli JSON obyekt emas")
        return data

    def _quarantine_corrupt_file(self) -> Path | None:
        """Buzilgan settings.json ni settings.json.bad.<vaqt> ga nusxalaydi —
        keyingi save() uni ustidan yozib, kamera/foydalanuvchi/tokenlarni yo'qotmasin."""
        stamp = time.strftime("%Y%m%d_%H%M%S")
        bad = self.settings_file.with_name(f"{self.settings_file.name}.bad.{stamp}")
        n = 1
        while bad.exists():
            bad = self.settings_file.with_name(f"{self.settings_file.name}.bad.{stamp}_{n}")
            n += 1
        try:
            shutil.copy2(self.settings_file, bad)
            return bad
        except OSError as exc:
            _log.error("Buzilgan settings nusxasini saqlab bo'lmadi: %s", exc)
            return None

    # ── Yuklash / Saqlash ─────────────────────────────────────────────────

    def _load(self):
        # deepcopy: standart ro'yxatlar (cameras, departments) nusxalar orasida
        # umumiy bo'lib qolmasin — aks holda add_camera DEFAULT_SETTINGS ni o'zgartiradi
        self.is_new = not self.settings_file.exists()
        if not self.is_new:
            try:
                saved = self._read_json_dict(self.settings_file)
                self._settings = {**copy.deepcopy(DEFAULT_SETTINGS), **saved}
                # Eski o'rnatishlar: kamera haqiqiy bo'lsa ustani qayta ko'rsatmaymiz
                self._settings.setdefault("setup_completed", True)
            except Exception as e:
                _log.error("settings.json o'qishda xatolik: %s", e)
                bad = self._quarantine_corrupt_file()
                bad_note = f" Buzilgan fayl nusxasi: {bad.name}." if bad else ""
                try:
                    saved = self._read_json_dict(self.backup_file)
                    self._settings = {**copy.deepcopy(DEFAULT_SETTINGS), **saved}
                    self._settings.setdefault("setup_completed", True)
                    self.load_warning = (
                        "Sozlamalar fayli buzilgan edi — oxirgi zaxira nusxadan "
                        f"({self.backup_file.name}) tiklandi.{bad_note}"
                    )
                    _log.warning("settings.json zaxiradan tiklandi: %s", self.backup_file)
                except Exception as bak_exc:
                    _log.error("settings.json.bak ham o'qilmadi: %s", bak_exc)
                    self._settings = copy.deepcopy(DEFAULT_SETTINGS)
                    self.load_warning = (
                        "Sozlamalar fayli buzilgan va zaxira topilmadi — standart "
                        f"sozlamalar yuklandi.{bad_note}"
                    )
        else:
            self._settings = copy.deepcopy(DEFAULT_SETTINGS)
            self._settings["setup_completed"] = False
            self.save()

        self._migrate_cameras()
        self._migrate_users()
        self._migrate_class_ids()
        self._migrate_faceid_threshold()
        self._migrate_model_path()

    @property
    def needs_setup_wizard(self) -> bool:
        """Birinchi ishga tushirish yoki kamera hali namuna (<kamera-ip>) holida."""
        if not self._settings.get("setup_completed", False):
            return True
        return any("<kamera-ip>" in str(c.get("rtsp_url", "")) for c in self.get_cameras())

    def _migrate_faceid_threshold(self):
        """Eski standart 0.72 SFace uchun juda baland edi (deyarli hech kim tanilmasdi)."""
        if abs(float(self._settings.get("faceid_threshold", 0.42)) - 0.72) < 1e-6:
            self._settings["faceid_threshold"] = 0.42
        # 40 px eski standart: endi kichik yuzlar bir necha kadr birlashtirilib ishlatiladi
        if int(self._settings.get("faceid_min_face_px", 24)) == 40:
            self._settings["faceid_min_face_px"] = 24

    def _migrate_model_path(self):
        """Eski `app\\models\\best.pt` endi yo'q — standart YOLO26s ga o'tkaziladi.
        Foydalanuvchi best.pt ni o'zi qo'ygan bo'lsa (fayl mavjud) — tegilmaydi."""
        raw = str(self._settings.get("model_path", "") or "")
        if _norm_path(raw) == _LEGACY_MODEL_PATH and not resolve_model_path(raw).exists():
            self._settings["model_path"] = DEFAULT_MODEL_PATH

    def _migrate_class_ids(self):
        """Eski helmet_class_ids:[0]/no_helmet_class_ids:[1] → [1]/[2] ga ko'chirish."""
        if self._settings.get("helmet_class_ids") == [0]:
            self._settings["helmet_class_ids"] = [1]
        if self._settings.get("no_helmet_class_ids") == [1]:
            self._settings["no_helmet_class_ids"] = [2]

    def _migrate_cameras(self):
        """
        Eski single-camera formatini (rtsp_url, camera_name, company_id)
        yangi cameras ro'yxatiga ko'chirish.
        """
        departments = self._settings.get("departments", [])
        if not departments:
            departments = [dict(_DEFAULT_DEPARTMENT)]
            self._settings["departments"] = departments
        for i, dep in enumerate(departments):
            if "id" not in dep:
                dep["id"] = i + 1
            if "expanded" not in dep:
                dep["expanded"] = True

        default_dep_id = departments[0].get("id", 1)
        cameras = self._settings.get("cameras", [])
        if cameras:
            # Har bir kamerada id bo'lishini ta'minlash
            for i, cam in enumerate(cameras):
                if "id" not in cam:
                    cam["id"] = i + 1
                if "department_id" not in cam:
                    cam["department_id"] = default_dep_id
                if "access_mode" not in cam:
                    cam["access_mode"] = "department"
                if "allowed_department_ids" not in cam:
                    cam["allowed_department_ids"] = []
                if "allowed_employee_ids" not in cam:
                    cam["allowed_employee_ids"] = []
                if "polygon_points" not in cam:
                    cam["polygon_points"] = []
                if "polygon_color" not in cam:
                    cam["polygon_color"] = "#f97316"
            return

        # Eski formatdan migration
        old_url     = self._settings.get("rtsp_url", "")
        old_name    = self._settings.get("camera_name", "Kamera 1")
        old_company = self._settings.get("company_id", "")

        self._settings["cameras"] = [{
            "id": 1,
            "name": old_name or "Kamera 1",
            "rtsp_url": old_url,
            "company_id": old_company,
            "department_id": default_dep_id,
            "enabled": True,
            "access_mode": "department",
            "allowed_department_ids": [],
            "allowed_employee_ids": [],
            "polygon_points": [],
        }]

    def _migrate_users(self):
        users = self._settings.get("users", [])
        if not isinstance(users, list):
            users = []
        default_dep = self.get_departments()[0].get("id", 1)
        for i, user in enumerate(users):
            if "id" not in user:
                user["id"] = i + 1
            if "employee_id" not in user:
                user["employee_id"] = str(user.get("id", i + 1))
            if "first_name" not in user:
                user["first_name"] = ""
            if "last_name" not in user:
                user["last_name"] = ""
            if "photo_path" not in user:
                user["photo_path"] = ""
            if "department_id" not in user:
                user["department_id"] = default_dep
            if "active" not in user:
                user["active"] = True
        self._settings["users"] = users

    def save(self) -> bool:
        """
        settings.json ga atomik yozadi (avval .tmp, keyin almashtirish) —
        yozish o'rtasida uzilsa ham eski fayl buzilmaydi.
        Muvaffaqiyatsiz bo'lsa False qaytaradi, sababi `last_save_error` da.
        """
        tmp = self.settings_file.with_name(self.settings_file.name + ".tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._settings, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            self._backup_previous()
            os.replace(tmp, self.settings_file)
            self.last_save_error = ""
            return True
        except Exception as e:
            self.last_save_error = self._friendly_save_error(e)
            _log.error("Saqlashda xatolik: %s (%s)", self.settings_file.resolve(), e)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return False

    def _backup_previous(self) -> None:
        """Joriy (yaroqli) settings.json ni .bak ga atomik nusxalaydi.

        Buzilgan fayl .bak ga yozilmaydi — oxirgi yaxshi zaxira saqlanib qoladi.
        Zaxira xatosi saqlashni to'xtatmaydi."""
        if not self.settings_file.exists():
            return
        try:
            self._read_json_dict(self.settings_file)
        except Exception:
            return
        bak_tmp = self.backup_file.with_name(self.backup_file.name + ".tmp")
        try:
            shutil.copy2(self.settings_file, bak_tmp)
            os.replace(bak_tmp, self.backup_file)
        except OSError as exc:
            _log.warning("settings.json zaxirasini yozib bo'lmadi: %s", exc)
            try:
                bak_tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def _friendly_save_error(self, exc: Exception) -> str:
        folder = str(self.settings_file.resolve().parent)
        if isinstance(exc, PermissionError):
            return f"papkaga yozishga ruxsat yo'q ({folder})"
        if isinstance(exc, FileNotFoundError):
            return f"papka topilmadi ({folder})"
        if getattr(exc, "errno", None) == 28:
            return "diskda bo'sh joy qolmagan"
        return str(exc)

    # ── Get / Set ─────────────────────────────────────────────────────────

    def get(self, key: str, default=None):
        return self._settings.get(key, default)

    def set(self, key: str, value):
        self._settings[key] = value

    def update(self, data: dict):
        self._settings.update(data)

    def get_all(self) -> dict:
        return dict(self._settings)

    # ── Kamera boshqaruvi ─────────────────────────────────────────────────

    def get_cameras(self) -> list:
        """Barcha kameralar ro'yxati."""
        return self._settings.get("cameras", [])

    def get_departments(self) -> list:
        """Barcha bo'limlar ro'yxati."""
        return self._settings.get("departments", [])

    def get_department_by_id(self, dep_id: int) -> dict | None:
        for d in self.get_departments():
            if d.get("id") == dep_id:
                return d
        return None

    def add_department(self, name: str) -> dict:
        departments = self.get_departments()
        name = name.strip()
        if not name:
            raise ValueError("Bo'lim nomi kiritilishi shart")
        if any(d.get("name", "").strip().lower() == name.lower() for d in departments):
            raise ValueError("Bunday nomli bo'lim allaqachon bor")

        existing_ids = {d.get("id", 0) for d in departments}
        new_id = 1
        while new_id in existing_ids:
            new_id += 1

        dep = {"id": new_id, "name": name, "expanded": True}
        departments.append(dep)
        self._settings["departments"] = departments
        return dep

    def update_department(self, dep_id: int, **kwargs):
        departments = self.get_departments()
        for dep in departments:
            if dep.get("id") == dep_id:
                dep.update(kwargs)
                break
        self._settings["departments"] = departments

    def remove_department(self, dep_id: int) -> bool:
        departments = self.get_departments()
        if len(departments) <= 1:
            return False
        self._settings["departments"] = [
            d for d in departments if d.get("id") != dep_id
        ]
        remaining = self._settings["departments"][0].get("id", 1)
        for cam in self.get_cameras():
            if cam.get("department_id") == dep_id:
                cam["department_id"] = remaining
        for user in self.get_users():
            if user.get("department_id") == dep_id:
                user["department_id"] = remaining
        return True

    # в"?в"? Hodimlar boshqaruvi в"?в"?в"?в"?в"?в"?в"?в"?в"?в"?в"?в"?в"?в"?в"?в"?в"?в"?в"?в"?в"?в"?в"?в"?в"?в"?в"?в"?

    def get_users(self) -> list:
        return self._settings.get("users", [])

    def add_user(self, first_name: str, last_name: str, employee_id: str,
                 photo_path: str = "", department_id: int | None = None,
                 photo_paths: list[str] | None = None) -> dict:
        first_name = (first_name or "").strip()
        last_name = (last_name or "").strip()
        employee_id = (employee_id or "").strip()
        if not first_name:
            raise ValueError("Ism kiritilishi shart")
        if not last_name:
            raise ValueError("Familiya kiritilishi shart")
        if not employee_id:
            raise ValueError("Xodim ID kiritilishi shart")

        users = self.get_users()
        if any(str(u.get("employee_id", "")).lower() == employee_id.lower() for u in users):
            raise ValueError("Bunday ID bilan xodim allaqachon bor")

        existing_ids = {u.get("id", 0) for u in users}
        new_id = 1
        while new_id in existing_ids:
            new_id += 1

        dep_id = department_id or self.get_departments()[0].get("id", 1)
        user = {
            "id": new_id,
            "first_name": first_name,
            "last_name": last_name,
            "employee_id": employee_id,
            "photo_path": photo_path or (photo_paths[0] if photo_paths else ""),
            "photo_paths": list(photo_paths or ([photo_path] if photo_path else [])),
            "department_id": dep_id,
            "active": True,
        }
        users.append(user)
        self._settings["users"] = users
        return user

    def update_user(self, user_id: int, **kwargs):
        users = self.get_users()
        for user in users:
            if user.get("id") == user_id:
                user.update(kwargs)
                break
        self._settings["users"] = users

    def remove_user(self, user_id: int) -> bool:
        users = self.get_users()
        before = len(users)
        self._settings["users"] = [u for u in users if u.get("id") != user_id]
        return len(self._settings["users"]) != before

    def get_enabled_cameras(self) -> list:
        """Faqat yoqilgan kameralar."""
        return [c for c in self.get_cameras() if c.get("enabled", True)]

    def get_camera_by_id(self, cam_id: int) -> dict | None:
        for c in self.get_cameras():
            if c.get("id") == cam_id:
                return c
        return None

    def add_camera(self, name: str, rtsp_url: str, company_id: str,
                   enabled: bool = True, department_id: int | None = None) -> dict:
        """Yangi kamera qo'shish. Maksimal MAX_CAMERAS ta."""
        cameras = self.get_cameras()
        if len(cameras) >= MAX_CAMERAS:
            raise ValueError(f"Maksimal {MAX_CAMERAS} ta kamera qo'shish mumkin")

        existing_ids = {c.get("id", 0) for c in cameras}
        new_id = 1
        while new_id in existing_ids:
            new_id += 1

        cam = {
            "id": new_id,
            "name": name,
            "rtsp_url": rtsp_url,
            "company_id": company_id,
            "department_id": department_id or self.get_departments()[0].get("id", 1),
            "enabled": enabled,
            "access_mode": "department",
            "allowed_department_ids": [],
            "allowed_employee_ids": [],
            "polygon_points": [],
        }
        cameras.append(cam)
        self._settings["cameras"] = cameras
        return cam

    def update_camera(self, cam_id: int, **kwargs):
        """Mavjud kamerani yangilash."""
        cameras = self.get_cameras()
        for cam in cameras:
            if cam.get("id") == cam_id:
                cam.update(kwargs)
                break
        self._settings["cameras"] = cameras

    def remove_camera(self, cam_id: int) -> bool:
        """Kamerani o'chirish. Kamida 1 ta qolishi kerak."""
        cameras = self.get_cameras()
        if len(cameras) <= 1:
            return False
        self._settings["cameras"] = [c for c in cameras if c.get("id") != cam_id]
        return True

    # ── Qulay xususiyatlar (birinchi kamera asosida) ───────────────────────

    @property
    def rtsp_url(self) -> str:
        cams = self.get_cameras()
        return cams[0].get("rtsp_url", "") if cams else ""

    @property
    def camera_name(self) -> str:
        cams = self.get_cameras()
        return cams[0].get("name", "Kamera") if cams else "Kamera"

    @property
    def company_id(self) -> str:
        cams = self.get_cameras()
        return cams[0].get("company_id", "") if cams else ""

    @property
    def model_path(self) -> str:
        raw = self._settings.get("model_path", "")
        return str(resolve_model_path(raw)) if raw else ""

    @property
    def ai_model_enabled(self) -> bool:
        return bool(self._settings.get("ai_model_enabled", False))

    @property
    def confidence(self) -> float:
        return float(self._settings.get("confidence", 0.6))

    @property
    def telegram_enabled(self) -> bool:
        return bool(self._settings.get("telegram_enabled", True))

    @property
    def telegram_token(self) -> str:
        return self._settings.get("telegram_token", "")

    @property
    def telegram_chat_ids(self) -> list:
        ids = self._settings.get("telegram_chat_ids", [])
        if isinstance(ids, str):
            return [x.strip() for x in ids.split(",") if x.strip()]
        return ids

    @property
    def backend_enabled(self) -> bool:
        return bool(self._settings.get("backend_enabled", False))

    @property
    def save_violations(self) -> bool:
        return bool(self._settings.get("save_violations", True))

    @property
    def violations_dir(self) -> Path:
        d = self._settings.get("violations_dir", "")
        return Path(d) if d else Path("violations")

    @property
    def smarthelmet_path(self) -> str:
        return self._settings.get("smarthelmet_path", SMARTHELMET_DEFAULT)

    @property
    def use_polygon(self) -> bool:
        return bool(self._settings.get("use_polygon", False))

    @property
    def polygon_points(self) -> list:
        return self._settings.get("polygon_points", [])

    def get_tracker_config(self) -> str:
        cfg = self._settings.get("tracker_config", "")
        if cfg and os.path.exists(cfg):
            return cfg
        sh = Path(self.smarthelmet_path)
        default = sh / "config" / "botsort_custom.yaml"
        if default.exists():
            return str(default)
        return "botsort.yaml"


# ── CameraConfigProxy ──────────────────────────────────────────────────────

class CameraConfigProxy:
    """
    Bitta kamera uchun ConfigManager wrapper.
    Kamera-specific qiymatlarni (rtsp_url, camera_name, company_id) override qiladi,
    qolgan barcha sozlamalarni base ConfigManager dan oladi.
    """

    def __init__(self, base: ConfigManager, camera: dict):
        self._base = base
        self._cam = camera

    # get/set/update/save → base ga yo'naltirish
    def get(self, key: str, default=None):
        if key == "rtsp_url":
            return self._cam.get("rtsp_url", self._base.get(key, default))
        if key == "camera_name":
            return self._cam.get("name", self._base.get(key, default))
        if key == "company_id":
            return self._cam.get("company_id", self._base.get(key, default))
        return self._base.get(key, default)

    def set(self, key, value):
        self._base.set(key, value)

    def update(self, data: dict):
        self._base.update(data)

    def save(self) -> bool:
        return self._base.save()

    @property
    def last_save_error(self) -> str:
        return self._base.last_save_error

    def get_all(self) -> dict:
        return self._base.get_all()

    # Kamera-specific xususiyatlar
    @property
    def camera_id(self) -> int | None:
        return self._cam.get("id")

    @property
    def rtsp_url(self) -> str:
        return self._cam.get("rtsp_url", self._base.rtsp_url)

    @property
    def camera_name(self) -> str:
        return self._cam.get("name", self._base.camera_name)

    @property
    def company_id(self) -> str:
        return self._cam.get("company_id", self._base.company_id)

    @property
    def department_id(self) -> int | None:
        return self._cam.get("department_id")

    @property
    def camera(self) -> dict:
        return dict(self._cam)

    # Qolgan xususiyatlar → base
    @property
    def model_path(self) -> str:
        return self._base.model_path

    @property
    def ai_model_enabled(self) -> bool:
        return self._base.ai_model_enabled

    @property
    def confidence(self) -> float:
        return self._base.confidence

    @property
    def telegram_enabled(self) -> bool:
        return self._base.telegram_enabled

    @property
    def telegram_token(self) -> str:
        return self._base.telegram_token

    @property
    def telegram_chat_ids(self) -> list:
        return self._base.telegram_chat_ids

    @property
    def backend_enabled(self) -> bool:
        return self._base.backend_enabled

    @property
    def save_violations(self) -> bool:
        return self._base.save_violations

    @property
    def violations_dir(self) -> Path:
        return self._base.violations_dir

    @property
    def smarthelmet_path(self) -> str:
        return self._base.smarthelmet_path

    @property
    def use_polygon(self) -> bool:
        return len(self._cam.get("polygon_points", [])) >= 3

    @property
    def polygon_points(self) -> list:
        return self._cam.get("polygon_points", [])

    @property
    def polygon_color(self) -> str:
        return self._cam.get("polygon_color", "#f97316")

    def get_tracker_config(self) -> str:
        return self._base.get_tracker_config()
