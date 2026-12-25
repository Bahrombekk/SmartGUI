"""DAS UTY AI backend API mijozi (`POST /api/camera/create`).

Backend JWT talab qiladi va faqat JSON qabul qiladi:

    POST /api/auth/device-login {login, password}          -> access + refresh
    POST /api/camera/create     {cameraName, time, companyXId,
                                 definedImageBase64, fullPictureBase64}

Rasmlar JSON ichida base64 sifatida ketadi — endpoint multipart o'qimaydi.

Qurilma login'i ishlamasa brauzer oqimiga tushamiz:
/api/auth/login -> /api/auth/select-role.

DTO qat'iy whitelist bilan himoyalangan — boshqa maydon nomlari 400 qaytaradi.
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import re
import threading
import time
import uuid
from datetime import datetime, timezone

_log = logging.getLogger(__name__)

_CREATE_PATH = "/api/camera/create"
_DEVICE_LOGIN_PATH = "/api/auth/device-login"
_LOGIN_PATH = "/api/auth/login"
_SELECT_ROLE_PATH = "/api/auth/select-role"
_REFRESH_PATH = "/api/auth/refresh"

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)

# Tokenni muddati tugashidan shuncha sekund oldin yangilaymiz.
_TOKEN_SKEW = 60.0


def make_idempotency_key(camera_name, track_id, timestamp, violation_type="") -> str:
    """Buzilish uchun barqaror (deterministik) idempotency kaliti.

    Bir xil buzilish — qayta urinishda ham, backfill qayta navbatga qo'ysa ham —
    bir xil kalit oladi, shuning uchun server ReadTimeout'dan keyingi retry'ni
    dublikat deb taniy oladi.
    """
    name = f"safezone:{camera_name or ''}:{track_id}:{timestamp}:{violation_type or ''}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, name))


class BackendClient:
    def __init__(self, api_url: str, login: str, password: str, timeout: float = 15.0):
        self.base_url = self._normalize_base(api_url)
        self.login = login
        self.password = password
        # Ilova yopilayotganda worker buni kichraytiradi — so'rov tez tugasin
        self.timeout = float(timeout)

        self._lock = threading.Lock()
        self._access = ""
        self._access_exp = 0.0
        self._refresh = ""
        self._warned_company_ids: set[str] = set()

    # ── URL ──────────────────────────────────────────────────────────────────

    @staticmethod
    def _normalize_base(api_url: str) -> str:
        """Sozlamadagi URL ni host ildiziga keltiradi.

        Foydalanuvchi ham `https://host/`, ham to'liq `.../api/camera/create`
        yozishi mumkin — ikkalasi ham ishlasin.
        """
        url = (api_url or "").strip().rstrip("/")
        if not url:
            return ""
        if "://" not in url:
            # Foydalanuvchi ko'pincha sxemasiz yozadi ("ai-project.das-uty.uz").
            url = "https://" + url
        if url.endswith(_CREATE_PATH):
            url = url[: -len(_CREATE_PATH)]
        elif url.endswith("/api"):
            url = url[: -len("/api")]
        return url.rstrip("/")

    @property
    def api_url(self) -> str:
        """Eski kod shu atributga qarab 'sozlanganmi' deb tekshiradi."""
        return f"{self.base_url}{_CREATE_PATH}" if self.base_url else ""

    # ── Auth ─────────────────────────────────────────────────────────────────

    @staticmethod
    def _jwt_expiry(token: str) -> float:
        """JWT payload'idan `exp` ni oladi; o'qib bo'lmasa 0 qaytaradi."""
        try:
            payload = token.split(".")[1]
            payload += "=" * (-len(payload) % 4)
            return float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
        except (IndexError, ValueError, KeyError, TypeError, binascii.Error):
            return 0.0

    def _store_tokens(self, data: dict) -> None:
        # device-login: {"data": {"token": {...}}}, qolganlari: {...}
        data = data.get("data", data)
        data = data.get("token", data)
        self._access = data.get("access", "")
        self._refresh = data.get("refresh", self._refresh)
        exp = self._jwt_expiry(self._access)
        # exp o'qilmasa 25 daqiqa deb hisoblaymiz (server 30 daqiqa beradi).
        self._access_exp = exp if exp else time.time() + 25 * 60

    def _full_login(self, requests) -> None:
        try:
            r = requests.post(
                f"{self.base_url}{_DEVICE_LOGIN_PATH}",
                json={"login": self.login, "password": self.password},
                timeout=self.timeout,
            )
            r.raise_for_status()
            self._store_tokens(r.json())
            if self._access:
                return
        except Exception as e:
            _log.info("device-login ishlamadi, oddiy login: %s", self.redact(e))

        r = requests.post(
            f"{self.base_url}{_LOGIN_PATH}",
            json={"login": self.login, "password": self.password},
            timeout=self.timeout,
        )
        r.raise_for_status()
        data = r.json()
        roles = data.get("accountRoles") or []
        if not roles:
            raise RuntimeError("Backend: hisobda hech qanday rol yo'q")

        r2 = requests.post(
            f"{self.base_url}{_SELECT_ROLE_PATH}",
            json={"accountRoleId": roles[0]["id"], "tempToken": data["tempToken"]},
            timeout=self.timeout,
        )
        r2.raise_for_status()
        self._store_tokens(r2.json())

    def _try_refresh(self, requests) -> bool:
        if not self._refresh:
            return False
        try:
            r = requests.post(
                f"{self.base_url}{_REFRESH_PATH}",
                json={"refresh": self._refresh},
                timeout=self.timeout,
            )
            r.raise_for_status()
            self._store_tokens(r.json())
            return bool(self._access)
        except Exception as e:
            _log.info("Backend refresh ishlamadi, qayta login qilinadi: %s", self.redact(e))
            self._refresh = ""
            return False

    def _access_token(self, requests, *, force: bool = False) -> str:
        with self._lock:
            if not force and self._access and time.time() < self._access_exp - _TOKEN_SKEW:
                return self._access
            if force:
                self._access = ""
            if not self._try_refresh(requests):
                self._full_login(requests)
            return self._access

    # ── Payload ──────────────────────────────────────────────────────────────

    def _build_payload(self, camera_name: str, company_id: str, timestamp=None,
                       crop_bytes: bytes | None = None,
                       full_bytes: bytes | None = None) -> dict:
        when = (datetime.fromtimestamp(float(timestamp), tz=timezone.utc)
                if timestamp else datetime.now(timezone.utc))
        # UTC bilan yuboramiz: backend qiymatni Z deb saqlaydi va frontend uni
        # mahalliy vaqtga o'giradi. Tz'siz yuborilsa ko'rsatilgan vaqt +5 soat
        # siljib ketadi.
        payload = {"cameraName": camera_name or "", "time": when.isoformat()}

        cid = (company_id or "").strip()
        if _UUID_RE.match(cid):
            payload["companyXId"] = cid
        elif cid and cid not in self._warned_company_ids:
            self._warned_company_ids.add(cid)
            _log.warning(
                "Kamera '%s' uchun Company ID UUID emas (%r) — companyXId yuborilmaydi, "
                "yozuv kompaniyaga bog'lanmaydi.",
                camera_name, cid,
            )

        if crop_bytes:
            payload["definedImageBase64"] = base64.b64encode(crop_bytes).decode()
        if full_bytes:
            payload["fullPictureBase64"] = base64.b64encode(full_bytes).decode()
        return payload

    def _post_event(self, requests, payload: dict, idempotency_key: str | None = None):
        try:
            token = self._access_token(requests)
        except Exception as exc:
            # Login muvaffaqiyatsiz — bu buzilish yozuvining aybi emas, sozlama
            # (login/parol/URL) tuzatilgach qayta yuborilishi kerak.
            exc.permanent = False
            raise
        url = f"{self.base_url}{_CREATE_PATH}"

        def headers(tok):
            h = {"Authorization": f"Bearer {tok}"}
            if idempotency_key:
                # Retry'da ham o'zgarmaydi — server dublikatni taniy oladi
                h["Idempotency-Key"] = idempotency_key
            return h

        resp = requests.post(url, json=payload, headers=headers(token), timeout=self.timeout)
        if resp.status_code == 401:
            # Token muddati tugagan bo'lishi mumkin — yangilab bir marta qayta urinamiz.
            try:
                token = self._access_token(requests, force=True)
            except Exception as exc:
                exc.permanent = False
                raise
            resp = requests.post(url, json=payload, headers=headers(token), timeout=self.timeout)
        resp.raise_for_status()
        return resp

    def redact(self, text) -> str:
        """Xato matnidan parol/tokenlarni olib tashlaydi (log va last_error uchun)."""
        s = str(text)
        for secret in (self.password, self._access, self._refresh):
            if secret and len(str(secret)) >= 4:
                s = s.replace(str(secret), "***")
        return s

    # ── Ommaviy API ──────────────────────────────────────────────────────────

    @staticmethod
    def _jpeg(frame) -> bytes | None:
        """Kadrni JPEG baytlariga o'giradi."""
        if frame is None or getattr(frame, "size", 0) == 0:
            return None
        import cv2

        ok, buf = cv2.imencode(".jpg", frame)
        return buf.tobytes() if ok else None

    def send_violation(self, camera_name: str, company_id: str, crop_frame, full_frame,
                       timestamp=None):
        """Fon rejimida yuboradi (xatolar faqat logga tushadi)."""
        if not self.base_url:
            return
        threading.Thread(
            target=self._send_quiet,
            args=(camera_name, company_id, timestamp,
                  self._jpeg(crop_frame), self._jpeg(full_frame)),
            daemon=True,
        ).start()

    def _send_quiet(self, camera_name, company_id, timestamp=None,
                    crop_bytes=None, full_bytes=None):
        try:
            self.send_event(camera_name, company_id, timestamp, crop_bytes, full_bytes)
        except Exception as e:
            _log.error("Yuborish xatosi: %s", self.redact(e))

    def send_event(self, camera_name: str, company_id: str, timestamp=None,
                   crop_bytes: bytes | None = None,
                   full_bytes: bytes | None = None,
                   idempotency_key: str | None = None) -> None:
        """Sinxron yuborish. Xatoda istisno ko'taradi — queue worker retry qiladi."""
        if not self.base_url:
            raise RuntimeError("Backend URL yo'q")
        import requests

        payload = self._build_payload(camera_name, company_id, timestamp,
                                      crop_bytes, full_bytes)
        resp = self._post_event(requests, payload, idempotency_key)
        _log.info(
            "Backend'ga yuborildi: %s (%s)%s",
            payload["cameraName"], resp.status_code,
            "" if crop_bytes or full_bytes else " [rasmsiz]",
        )

    def send_image_bytes(self, camera_name: str, company_id: str, image_bytes: bytes,
                         timestamp=None) -> None:
        """Bitta rasm bilan sinxron yuborish (eski chaqiruvlar uchun)."""
        self.send_event(camera_name, company_id, timestamp, crop_bytes=image_bytes)
