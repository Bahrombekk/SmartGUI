"""Taqiqlangan vaqt oralig'i (masalan 22:00–05:00) — sof vaqt mantig'i."""
from __future__ import annotations

from datetime import datetime


def parse_hhmm(text) -> int | None:
    """"22:00" → 1320 (yarim tundan daqiqa). Noto'g'ri qiymat — None."""
    try:
        h, m = str(text).split(":")
        h, m = int(h), int(m)
    except (TypeError, ValueError):
        return None
    return h * 60 + m if 0 <= h < 24 and 0 <= m < 60 else None


def in_window(start, end, now: datetime) -> bool:
    """now [start, end) ichidami. start > end — yarim tundan o'tadi; teng bo'lsa — butun sutka."""
    a, b = parse_hhmm(start), parse_hhmm(end)
    if a is None or b is None:
        return False
    t = now.hour * 60 + now.minute
    if a == b:
        return True
    return a <= t < b if a < b else (t >= a or t < b)


def describe(start, end) -> str:
    a, b = parse_hhmm(start), parse_hhmm(end)
    if a is None or b is None:
        return "Vaqt noto‘g‘ri"
    if a == b:
        return "Butun sutka davomida"
    mins = (b - a) % 1440
    dur = f"{mins // 60} soat" + (f" {mins % 60} daqiqa" if mins % 60 else "")
    return f"Har kuni {start} dan {'ertasi kuni ' if a > b else ''}{end} gacha · {dur}"


def camera_active(cfg, camera_id, now: datetime | None = None) -> bool:
    """Shu kamerada hozir taqiqlangan vaqt nazorati ishlayaptimi."""
    if not cfg.get("after_hours_enabled", False):
        return False
    if camera_id in (cfg.get("after_hours_off_cameras", []) or []):
        return False
    return in_window(cfg.get("after_hours_start", "22:00"), cfg.get("after_hours_end", "05:00"),
                     now or datetime.now())
