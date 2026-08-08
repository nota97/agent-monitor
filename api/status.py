from __future__ import annotations

from fastapi import APIRouter, HTTPException

from schemas import AgentStatus, SystemStatus
from services.monitor_service import get_system_status
from services.process_service import get_agent_status, get_all_agent_statuses

router = APIRouter(prefix="/api/status", tags=["status"])


@router.get("", response_model=SystemStatus)
def status() -> SystemStatus:
    return get_system_status()


@router.get("/agents", response_model=dict[str, AgentStatus])
def agents() -> dict[str, AgentStatus]:
    return get_all_agent_statuses()


@router.get("/agents/{agent_name}", response_model=AgentStatus)
def agent(agent_name: str) -> AgentStatus:
    try:
        return get_agent_status(agent_name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
