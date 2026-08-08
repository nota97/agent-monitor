from __future__ import annotations

import os
from pathlib import Path

import requests

from logger import logger
from settings import get_settings
from providers.telegram_text import split_telegram_text


def _load_env_token() -> str | None:
    env_path = Path(__file__).resolve().parents[1] / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("TELEGRAM_BOT_TOKEN="):
                return line.split("=", 1)[1].strip() or None
    return None


def push_telegram_message(chat_id: str, text: str) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN") or get_settings().telegram.bot_token or _load_env_token()
    if not token:
        logger.warning("Telegram token 未配置，无法推送任务通知")
        return False

    try:
        for chunk in split_telegram_text(text):
            response = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": chunk},
                timeout=20,
            )
            response.raise_for_status()
        return True
    except Exception as exc:
        logger.warning("Telegram任务通知失败: {}", str(exc).replace(token, "<telegram-token>"))
        return False
