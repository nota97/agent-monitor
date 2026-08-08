from __future__ import annotations

from datetime import datetime

import psutil

from schemas import AgentStatus
from settings import get_settings


def get_agent_status(agent_name: str) -> AgentStatus:
    settings = get_settings()
    cfg = settings.agent.get(agent_name)
    if cfg is None:
        raise KeyError(f"unknown agent: {agent_name}")

    candidates: list[psutil.Process] = []
    for proc in psutil.process_iter(["pid", "name", "create_time", "memory_info"]):
        try:
            name = proc.info.get("name") or ""
            if cfg.process_name.lower() in name.lower():
                candidates.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    if not candidates:
        return AgentStatus(running=False)

    proc = sorted(candidates, key=lambda item: item.info.get("create_time") or 0)[0]
    try:
        create_time = float(proc.info.get("create_time") or proc.create_time())
        started_at = datetime.fromtimestamp(create_time).astimezone()
        memory_mb = round(proc.memory_info().rss / 1024 / 1024, 1)
        cpu = round(proc.cpu_percent(interval=0.05), 1)
        return AgentStatus(
            running=True,
            pid=proc.pid,
            cpu=cpu,
            memory=memory_mb,
            started_at=started_at,
            uptime_seconds=int(datetime.now().astimezone().timestamp() - started_at.timestamp()),
        )
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return AgentStatus(running=False)


def get_all_agent_statuses() -> dict[str, AgentStatus]:
    return {name: get_agent_status(name) for name in get_settings().agent}
