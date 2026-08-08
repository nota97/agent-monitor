from types import SimpleNamespace

from services import pi_workbench_service


def settings():
    return SimpleNamespace(
        telegram=SimpleNamespace(enabled=False, bot_token=None, allowed_chat_ids=[]),
        wechat=SimpleNamespace(enabled=True, whitelist=["user"]),
    )


def test_macos_notification_is_used_when_wechat_push_fails(monkeypatch):
    calls = []
    monkeypatch.setattr(pi_workbench_service, "get_settings", settings)
    monkeypatch.setattr("providers.wechaty_provider.push_message", lambda user_id, message: False)
    monkeypatch.setattr(pi_workbench_service, "_notify_macos", lambda message: calls.append(message) or True)

    pi_workbench_service._notify("任务已阻塞")

    assert calls == ["任务已阻塞"]


def test_macos_notification_is_skipped_when_wechat_push_succeeds(monkeypatch):
    calls = []
    monkeypatch.setattr(pi_workbench_service, "get_settings", settings)
    monkeypatch.setattr("providers.wechaty_provider.push_message", lambda user_id, message: True)
    monkeypatch.setattr(pi_workbench_service, "_notify_macos", lambda message: calls.append(message) or True)

    pi_workbench_service._notify("任务已阻塞")

    assert calls == []


def test_macos_notification_passes_message_as_argument(monkeypatch):
    captured = {}

    def run(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs

    monkeypatch.setattr(pi_workbench_service.subprocess, "run", run)

    assert pi_workbench_service._notify_macos('任务“测试”已阻塞') is True
    assert captured["command"][-2:] == ["--", '任务“测试”已阻塞']
    assert captured["kwargs"]["check"] is True
