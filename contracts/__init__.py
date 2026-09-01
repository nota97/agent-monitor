"""工作台 ↔ Pi 双端契约（workbench-contract.json）的 Python 读取入口。

双端硬编码的环境变量名、会话 entry 类型、通知文本、工作包文件名等一律从
contracts/workbench-contract.json 取值，不在代码里写字面量；
与 Pi 全局扩展（gali-workflow.ts）的一致性由 tests/test_workbench_contract.py 校验。
"""
from __future__ import annotations

import json
from pathlib import Path

CONTRACT_PATH = Path(__file__).resolve().parent / "workbench-contract.json"
CONTRACT: dict = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
