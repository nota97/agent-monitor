from __future__ import annotations

from datetime import datetime


def divider() -> str:
    return "━━━━━━━━━━━━━━"


def format_duration(seconds: int | None) -> str:
    if seconds is None:
        return "-"
    if seconds < 60:
        return f"{seconds}秒"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}分{sec}秒"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}小时{minutes}分"


def format_dt(value: datetime | None) -> str:
    return value.strftime("%m-%d %H:%M:%S") if value else "-"


def truncate_text(text: str, limit: int = 3000) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "\n\n...已截断"
