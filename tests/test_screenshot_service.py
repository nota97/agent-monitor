import subprocess
from unittest.mock import patch

import pytest

from services.screenshot_service import _window_bounds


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
