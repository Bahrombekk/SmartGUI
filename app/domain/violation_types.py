"""Hodisa turlari va ularning yagona nomlari (UI, Telegram, SQL filtrlari)."""
from __future__ import annotations

NO_HELMET = "no_helmet"
AFTER_HOURS = "after_hours"          # taqiqlangan vaqt oralig'ida odam aniqlandi

# Shlem statistikasi (muvofiqlik, buzilishlar soni) uchun: taqiqlangan vaqt hodisalarisiz
HELMET_STATS_SQL = f"COALESCE(violation_type,'') != '{AFTER_HOURS}'"


def is_after_hours(v: dict) -> bool:
    return (v or {}).get("violation_type") == AFTER_HOURS


def short_label(v: dict) -> str:
    return "Taqiqlangan vaqtda odam" if is_after_hours(v) else "Shlem yo‘q"


def badge(v: dict) -> str:
    return "TAQIQLANGAN VAQT" if is_after_hours(v) else "SHLEM YO‘Q"
