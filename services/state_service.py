from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from settings import BASE_DIR

STATE_PATH = BASE_DIR / "database" / "runtime_state.json"


def _read_state() -> dict[str, Any]:
    if not STATE_PATH.exists():
        return {}
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def _write_state(state: dict[str, Any]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def get_work_dir() -> Path | None:
    value = _read_state().get("work_dir")
    return Path(value) if value else None


def set_work_dir(value: str | None) -> Path | None:
    state = _read_state()
    if value is None or value.strip() in {"", "reset", "默认"}:
        state.pop("work_dir", None)
        _write_state(state)
        return None

    path = Path(value).expanduser().resolve()
    if not path.exists() or not path.is_dir():
        raise ValueError(f"目录不存在: {path}")

    state["work_dir"] = str(path)
    _write_state(state)
    return path


def get_agent_session(agent: str, requester: str) -> str | None:
    sessions = _read_state().get("agent_sessions", {})
    if not isinstance(sessions, dict):
        return None
    key = f"{agent}:{requester}"
    value = sessions.get(key)
    return str(value) if value else None


def set_agent_session(agent: str, requester: str, session_id: str | None) -> str | None:
    state = _read_state()
    sessions = state.get("agent_sessions", {})
    if not isinstance(sessions, dict):
        sessions = {}
    key = f"{agent}:{requester}"
    if session_id:
        sessions[key] = session_id
    else:
        sessions.pop(key, None)
    state["agent_sessions"] = sessions
    _write_state(state)
    return session_id
