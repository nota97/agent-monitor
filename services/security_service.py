from __future__ import annotations

from settings import get_settings


def is_allowed_user(user_id: str) -> bool:
    settings = get_settings()
    if settings.wechat.allow_file_helper and user_id in {"filehelper", "文件传输助手"}:
        return True
    if user_id in settings.wechat.whitelist:
        return True
    if user_id.startswith("tg:"):
        chat_id = user_id.removeprefix("tg:")
        return chat_id in settings.telegram.allowed_chat_ids
    return False


def find_forbidden_keyword(text: str) -> str | None:
    lower_text = text.lower()
    for keyword in get_settings().security.forbidden_keywords:
        if keyword.lower() in lower_text:
            return keyword
    return None
