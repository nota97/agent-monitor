from __future__ import annotations

import socket
import urllib.request

import psutil

from schemas import SystemStatus
from services.format_service import divider
from services.process_service import get_all_agent_statuses


def _public_ip() -> str:
    try:
        with urllib.request.urlopen("https://api.ipify.org", timeout=3) as response:
            return response.read().decode("utf-8").strip() or "Unavailable"
    except Exception:
        return "Unavailable"


def _network_status() -> str:
    try:
        socket.create_connection(("1.1.1.1", 53), timeout=2).close()
        return "Online"
    except OSError:
        return "Offline"


def get_system_status() -> SystemStatus:
    memory = psutil.virtual_memory()
    disk = psutil.disk_usage("/")
    battery_info = psutil.sensors_battery()
    battery = None
    if battery_info is not None:
        battery = f"{int(battery_info.percent)}%" + (" Charging" if battery_info.power_plugged else "")

    return SystemStatus(
        cpu_percent=round(psutil.cpu_percent(interval=0.1), 1),
        memory_used_gb=round(memory.used / 1024**3, 1),
        memory_total_gb=round(memory.total / 1024**3, 1),
        memory_percent=round(memory.percent, 1),
        disk_percent=round(disk.percent, 1),
        battery=battery,
        network=_network_status(),
        public_ip=_public_ip(),
        agents=get_all_agent_statuses(),
    )


def format_status_text(status: SystemStatus) -> str:
    network_icon = "🟢" if status.network == "Online" else "🔴"
    lines = [
        "🖥 Mac Monitor",
        divider(),
        f"CPU      {status.cpu_percent}%",
        f"Memory   {status.memory_used_gb} / {status.memory_total_gb} GB  ({status.memory_percent}%)",
        f"Disk     {status.disk_percent}%",
        f"Network  {network_icon} {status.network}",
        f"PublicIP {status.public_ip}",
    ]
    if status.battery:
        lines.append(f"Battery  {status.battery}")

    lines.extend(["", "🤖 Agents", divider()])
    for name, agent in status.agents.items():
        icon = "🟢" if agent.running else "⚪"
        detail = f"pid={agent.pid} cpu={agent.cpu}% mem={agent.memory}MB" if agent.running else "stopped"
        lines.append(f"{icon} {name:<7} {detail}")
    return "\n".join(lines)
