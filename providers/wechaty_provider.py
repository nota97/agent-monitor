from __future__ import annotations

import requests

from logger import logger
from settings import get_settings


def push_message(user_id: str, content: str, message_type: str = "text", path: str | None = None) -> bool:
    url = get_settings().wechat.push_url
    if not url:
        logger.warning("Wechaty push_url 未配置")
        return False

    try:
        response = requests.post(
            url,
            json={"user_id": user_id, "content": content, "type": message_type, "path": path},
            timeout=5,
        )
        response.raise_for_status()
        return True
    except Exception as exc:
        logger.warning("微信主动推送失败: {}", exc)
        return False
