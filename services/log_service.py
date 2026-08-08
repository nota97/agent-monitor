from __future__ import annotations

from collections import deque
import json
from datetime import datetime

from schemas import LogHealth
from settings import get_settings
from pathlib import Path


def read_tail(agent_name: str, lines: int = 100) -> str:
    cfg = get_settings().agent.get(agent_name)
    if cfg is None or not cfg.log_path:
        raise FileNotFoundError(f"{agent_name} 未配置日志路径")

    path = get_settings().resolve_path(cfg.log_path)
    if not path.exists():
        raise FileNotFoundError(f"日志文件不存在: {path}")

    with path.open("r", encoding="utf-8", errors="replace") as file:
        return "".join(deque(file, maxlen=lines))


def get_log_health(agent_name: str) -> LogHealth:
    cfg = get_settings().agent.get(agent_name)
    if cfg is None or not cfg.log_path:
        return LogHealth(agent=agent_name, status="unknown")

    path = get_settings().resolve_path(cfg.log_path)
    if not path.exists():
        return LogHealth(agent=agent_name, status="unknown")

    last_output_at = datetime.fromtimestamp(path.stat().st_mtime).astimezone()
    idle_minutes = int((datetime.now().astimezone() - last_output_at).total_seconds() // 60)
    status = "stuck" if idle_minutes >= cfg.stuck_threshold_minutes else "running"
    return LogHealth(agent=agent_name, status=status, last_output_at=last_output_at, idle_minutes=idle_minutes)


def _latest_claude_jsonl() -> Path | None:
    base = Path.home() / ".claude" / "projects"
    if not base.exists():
        return None
    files = [path for path in base.rglob("*.jsonl") if path.is_file()]
    return max(files, key=lambda item: item.stat().st_mtime) if files else None


def _extract_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            elif item.get("type") == "tool_use":
                name = item.get("name") or "tool"
                command = (item.get("input") or {}).get("command") if isinstance(item.get("input"), dict) else None
                parts.append(f"[tool] {name}: {command or item.get('input') or ''}")
            elif item.get("type") == "tool_result":
                parts.append(f"[result] {item.get('content') or ''}")
        return "\n".join(part for part in parts if part)
    return ""


def read_claude_activity(lines: int = 100) -> str:
    path = _latest_claude_jsonl()
    if path is None:
        return "未找到 Claude Code JSONL 记录：~/.claude/projects/**/*.jsonl"

    entries: deque[str] = deque(maxlen=lines)
    with path.open("r", encoding="utf-8", errors="replace") as file:
        for raw in file:
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            msg = obj.get("message")
            timestamp = obj.get("timestamp", "")
            if isinstance(msg, dict):
                role = msg.get("role") or obj.get("type")
                text = _extract_text(msg.get("content"))
                if text:
                    entries.append(f"{timestamp} {role}: {text}")
            elif obj.get("type") == "system" and obj.get("content"):
                entries.append(f"{timestamp} system: {obj.get('content')}")

    if not entries:
        return f"Claude JSONL 无可读文本：{path}"
    return "\n\n".join(entries)
