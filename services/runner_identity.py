from __future__ import annotations

import os
import socket
from uuid import uuid4


RUNNER_ID = os.getenv("AGENT_MONITOR_RUNNER_ID") or f"{socket.gethostname()}-{uuid4().hex[:12]}"


def in_runner_process() -> bool:
    return os.getenv("AGENT_MONITOR_PROCESS_ROLE") == "runner" or os.getenv("AGENT_MONITOR_RUNNER") == "1"


def api_process() -> bool:
    return os.getenv("AGENT_MONITOR_PROCESS_ROLE") == "api" and os.getenv("AGENT_MONITOR_TESTING") != "1"
