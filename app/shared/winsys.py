"""Windows bilan bog'liq kichik amallar: avtomatik ochilish, uyquni to'sish, disk joyi."""
from __future__ import annotations

import logging
import shutil
import sys
from pathlib import Path

from app.shared.paths import FROZEN, RESOURCE_DIR

_log = logging.getLogger(__name__)
_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_RUN_NAME = "SafeZone"

DISK_WARN_GB = 10.0     # shundan kam qolsa — ogohlantirish
DISK_STOP_GB = 1.0      # shundan kam qolsa — rasm yozilmaydi (baza ishlashda davom etsin)


def autostart_command() -> str:
    if FROZEN:
        return f'"{sys.executable}"'
    return f'"{RESOURCE_DIR / "venv" / "Scripts" / "pythonw.exe"}" "{RESOURCE_DIR / "main.py"}"'


def autostart_enabled() -> bool:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as k:
            return bool(winreg.QueryValueEx(k, _RUN_NAME)[0])
    except (ImportError, OSError):
        return False


def set_autostart(on: bool) -> bool:
    try:
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as k:
            if on:
                winreg.SetValueEx(k, _RUN_NAME, 0, winreg.REG_SZ, autostart_command())
            else:
                try:
                    winreg.DeleteValue(k, _RUN_NAME)
                except FileNotFoundError:
                    pass
        return True
    except (ImportError, OSError) as exc:
        _log.warning("Avtomatik ochilishni sozlab bo'lmadi: %s", exc)
        return False


def keep_awake() -> None:
    """Dastur ishlab turganda kompyuter uyquga ketmaydi (ekran o'chishi mumkin)."""
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)


def free_gb(path) -> float | None:
    """`path` turgan diskdagi bo'sh joy (papka hali yo'q bo'lsa — ustidagisi bo'yicha)."""
    p = Path(path).absolute()
    for d in (p, *p.parents):
        if d.exists():
            try:
                return shutil.disk_usage(d).free / 1024 ** 3
            except OSError:
                return None
    return None
