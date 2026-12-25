"""Kuzatuvchi: ilovani bola jarayon sifatida ochadi, qulasa yoki qotib qolsa qayta ochadi.

Zavodda kompyuter yonida doim odam bo'lmaydi — tunda qulagan dastur ertalabgacha o'chiq
qolmasligi kerak. Faqat standart kutubxona ishlatiladi (torch/Qt yuklanmaydi).
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

CHILD_ENV = "SAFEZONE_CHILD"
EXIT_NO_RESTART = 3      # xato foydalanuvchiga ko'rsatilgan (masalan oyna ochilmadi)
EXIT_RESTART = 75        # ilova o'zini qaytadan ochishni so'radi (AI tiklanmadi)

POLL_S = 5.0
# Yurak urishi shuncha tekshiruvda o'zgarmasa — oyna qotgan. Vaqt emas, tekshiruvlar soni
# sanaladi: kompyuter uyqudan uyg'onganda yolg'on "qotdi" chiqmasin.
HANG_POLLS = 36
_DELAYS = (3, 10, 30, 60, 300)   # ketma-ket qulasa — kutish uzayadi
_STABLE_S = 600                  # shuncha ishlagan bo'lsa, hisob noldan boshlanadi


def is_child() -> bool:
    return os.environ.get(CHILD_ENV) == "1"


def heartbeat_path(data_dir: Path) -> Path:
    return Path(data_dir) / "logs" / "heartbeat"


def beat(path: Path) -> None:
    try:
        path.write_text(str(time.time()), encoding="ascii")
    except OSError:
        pass


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="ascii")
    except (OSError, ValueError):
        return ""


def _log(data_dir: Path, text: str) -> None:
    try:
        p = Path(data_dir) / "logs" / "supervisor.log"
        p.parent.mkdir(parents=True, exist_ok=True)
        mode = "w" if p.exists() and p.stat().st_size > 1_000_000 else "a"
        with open(p, mode, encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")
    except OSError:
        pass


def _run_once(cmd: list[str], env: dict, hb: Path) -> tuple[int, bool]:
    """Bolani tugaguncha kuzatadi. Qaytaradi: (chiqish kodi, qotgani uchun o'chirildimi)."""
    first = last = _read(hb)
    still = 0
    proc = subprocess.Popen(cmd, env=env)
    while True:
        try:
            return proc.wait(POLL_S), False
        except subprocess.TimeoutExpired:
            pass
        now = _read(hb)
        if now != last or now == first:      # urib turibdi yoki hali birinchi marta urmagan
            last, still = now, 0
            continue
        still += 1
        if still >= HANG_POLLS:
            proc.kill()
            return proc.wait(), True


def supervise(cmd: list[str], data_dir: Path) -> int:
    env = dict(os.environ, **{CHILD_ENV: "1", "PYINSTALLER_RESET_ENVIRONMENT": "1"})
    fails = 0
    while True:
        started = time.monotonic()
        try:
            code, hung = _run_once(cmd, env, heartbeat_path(data_dir))
        except KeyboardInterrupt:
            return 0
        if not hung and code in (0, EXIT_NO_RESTART):
            return code
        fails = 0 if time.monotonic() - started > _STABLE_S else fails
        delay = _DELAYS[min(fails, len(_DELAYS) - 1)]
        fails += 1
        why = "qotib qoldi" if hung else f"kutilmaganda yopildi (kod {code & 0xFFFFFFFF:#x})"
        _log(data_dir, f"Ilova {why} — {delay} s dan keyin qayta ochiladi")
        try:
            time.sleep(delay)
        except KeyboardInterrupt:
            return 0


def command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, *sys.argv[1:]]
    return [sys.executable, os.path.abspath(sys.argv[0]), *sys.argv[1:]]
