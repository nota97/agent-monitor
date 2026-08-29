import subprocess

from providers.telegram_provider import TelegramProvider
from providers.telegram_text import TELEGRAM_TEXT_LIMIT, split_telegram_text


def test_short_telegram_text_not_split():
    assert split_telegram_text("hello") == ["hello"]


def test_long_telegram_text_is_split_with_index():
    text = "a" * (TELEGRAM_TEXT_LIMIT + 10)
    chunks = split_telegram_text(text)
    assert len(chunks) == 2
    assert chunks[0].startswith("(1/2)")
    assert chunks[1].startswith("(2/2)")
    assert all(len(chunk) <= TELEGRAM_TEXT_LIMIT + 10 for chunk in chunks)


def test_telegram_text_prefers_line_breaks():
    text = ("第一行\n" * 1200).strip()
    chunks = split_telegram_text(text)
    assert len(chunks) > 1
    assert "第一行" in chunks[0]


def test_send_text_uses_curl_network_retries(monkeypatch):
    provider = object.__new__(TelegramProvider)
    provider.telegram_base = "https://api.telegram.org/bottest"
    calls = []
    monkeypatch.setattr(
        "providers.telegram_provider.subprocess.run",
        lambda command, **kwargs: calls.append((command, kwargs)) or subprocess.CompletedProcess(command, 0, "{}", ""),
    )

    provider._send_text("chat-1", "复核详情")

    command, kwargs = calls[0]
    assert command[0] == "curl"
    assert "--retry-all-errors" in command
    assert "text=复核详情" in command
    assert "bottest" not in " ".join(command)
    assert "bottest/sendMessage" in kwargs["input"]
    assert kwargs["timeout"] == 60


def test_get_updates_uses_curl_network_retries(monkeypatch):
    provider = object.__new__(TelegramProvider)
    provider.telegram_base = "https://api.telegram.org/bottest"
    provider.offset = 42
    calls = []
    monkeypatch.setattr(
        "providers.telegram_provider.subprocess.run",
        lambda command, **kwargs: calls.append((command, kwargs))
        or subprocess.CompletedProcess(command, 0, '{"ok":true,"result":[{"update_id":42}]}', ""),
    )

    updates = provider._get_updates()

    command, kwargs = calls[0]
    assert updates == [{"update_id": 42}]
    assert "--retry-all-errors" in command
    assert "offset=42" in command
    assert "bottest" not in " ".join(command)
    assert "bottest/getUpdates" in kwargs["input"]
    assert kwargs["timeout"] == 60
