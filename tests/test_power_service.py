from services import power_service


def test_wake_display(monkeypatch):
    calls = []

    def fake_run(cmd, check, timeout):
        calls.append((cmd, check, timeout))

    monkeypatch.setattr(power_service.subprocess, "run", fake_run)
    assert power_service.wake_display() == "已发送唤醒信号"
    assert calls[0][0] == ["caffeinate", "-u", "-t", "3"]


def test_sleep_display(monkeypatch):
    calls = []

    def fake_run(cmd, check, timeout):
        calls.append((cmd, check, timeout))

    monkeypatch.setattr(power_service.subprocess, "run", fake_run)
    assert power_service.sleep_display() == "已执行息屏"
    assert calls[0][0] == ["pmset", "displaysleepnow"]
