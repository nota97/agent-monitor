from settings import get_settings
from services.security_service import is_allowed_user


def test_telegram_user_allowed(monkeypatch):
    settings = get_settings()
    old_ids = list(settings.telegram.allowed_chat_ids)
    settings.telegram.allowed_chat_ids = ["123"]
    try:
        assert is_allowed_user("tg:123") is True
        assert is_allowed_user("tg:456") is False
    finally:
        settings.telegram.allowed_chat_ids = old_ids
