from pathlib import Path
import subprocess

from providers.telegram_provider import TelegramProvider


def test_app_screenshot_is_sent_as_compressed_photo():
    provider = object.__new__(TelegramProvider)
    provider.offset = 0
    provider.allowed_chat_ids = {"chat-1"}
    provider._handle_block_command = lambda chat_id, text: False
    provider._handle_review_command = lambda chat_id, text: False
    provider._call_agent_monitor = lambda chat_id, text: {
        "type": "image",
        "path": "/tmp/chrome.png",
        "content": "chrome截图",
    }
    sent = []
    provider._send_photo = lambda chat_id, path, caption: sent.append((chat_id, path, caption))
    provider._send_document = lambda *args: (_ for _ in ()).throw(AssertionError("不应发送原始 PNG"))

    provider._handle_update(
        {"update_id": 1, "message": {"chat": {"id": "chat-1"}, "text": "chrome截图"}}
    )

    assert sent == [("chat-1", "/tmp/chrome.png", "chrome截图")]


def test_send_photo_uses_curl_network_retries(tmp_path, monkeypatch):
    image = tmp_path / "preview.jpg"
    image.write_bytes(b"image")
    provider = object.__new__(TelegramProvider)
    provider.telegram_base = "https://api.telegram.org/bottest"
    provider._make_telegram_preview = lambda path: Path(image)
    calls = []
    monkeypatch.setattr(
        "providers.telegram_provider.subprocess.run",
        lambda command, **kwargs: calls.append((command, kwargs)) or subprocess.CompletedProcess(command, 0, "{}", ""),
    )

    provider._send_photo("chat-1", str(image), "截图")

    command, kwargs = calls[0]
    assert command[0] == "curl"
    assert "--retry-all-errors" in command
    assert f"photo=@{image};type=image/jpeg" in command
    assert "bottest" not in " ".join(command)
    assert "bottest/sendPhoto" in kwargs["input"]
    assert kwargs["timeout"] == 60
