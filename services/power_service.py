from __future__ import annotations

import subprocess


def wake_display() -> str:
    subprocess.run(["caffeinate", "-u", "-t", "3"], check=True, timeout=5)
    return "已发送唤醒信号"


def sleep_display() -> str:
    subprocess.run(["pmset", "displaysleepnow"], check=True, timeout=5)
    return "已执行息屏"
