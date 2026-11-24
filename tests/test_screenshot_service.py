import subprocess
from unittest.mock import patch

import pytest

from services.screenshot_service import _wait_for_complete_screenshot, _window_bounds


@patch("services.screenshot_service.subprocess.run")
def test_window_bounds_uses_bundle_id(mock_run):
    mock_run.side_effect = [
        subprocess.CompletedProcess([], 0, "", ""),
        subprocess.CompletedProcess([], 0, "1512,25,1920,1055\n", ""),
    ]

    assert _window_bounds("iTerm2", "com.googlecode.iterm2") == (1512, 25, 1920, 1055)
    assert mock_run.call_args_list[0].args[0] == ["open", "-b", "com.googlecode.iterm2"]
    assert mock_run.call_args_list[1].kwargs["env"]["WINDOW_BUNDLE_ID"] == "com.googlecode.iterm2"


@patch("services.screenshot_service.subprocess.run")
def test_window_bounds_rejects_unexpected_output(mock_run):
    mock_run.side_effect = [
        subprocess.CompletedProcess([], 0, "", ""),
        subprocess.CompletedProcess([], 0, "unexpected\n", ""),
    ]

    with pytest.raises(RuntimeError, match="窗口坐标解析失败"):
        _window_bounds("iTerm2", "com.googlecode.iterm2")


@patch("services.screenshot_service.subprocess.run")
def test_window_bounds_retries_open_when_window_is_not_ready(mock_run):
    mock_run.side_effect = [
        subprocess.CompletedProcess([], 0, "", ""),
        subprocess.CompletedProcess([], 3, "", "未找到可见窗口: ChatGPT"),
        subprocess.CompletedProcess([], 0, "", ""),
        subprocess.CompletedProcess([], 0, "1512,25,1920,1055\n", ""),
    ]

    assert _window_bounds("ChatGPT", "com.openai.codex") == (1512, 25, 1920, 1055)
    assert mock_run.call_args_list[2].args[0] == ["open", "-b", "com.openai.codex"]


def test_wait_for_complete_screenshot_requires_stable_file_size(monkeypatch):
    class GrowingPath:
        sizes = iter([100, 200, 300, 300, 300, 300, 300, 300])

        def exists(self):
            return True

        def stat(self):
            return type("Stat", (), {"st_size": next(self.sizes)})()

    sleeps = []
    monkeypatch.setattr("services.screenshot_service.time.sleep", lambda seconds: sleeps.append(seconds))

    _wait_for_complete_screenshot(GrowingPath(), 10)

    assert len(sleeps) == 7
