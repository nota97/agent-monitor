#!/usr/bin/env python3
from __future__ import annotations

import os

os.environ["AGENT_MONITOR_PROCESS_ROLE"] = "runner"

from services.runner_service import run_forever


if __name__ == "__main__":
    run_forever()
