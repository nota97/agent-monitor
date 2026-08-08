from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from schemas import LogHealth
from services.log_service import get_log_health, read_tail

router = APIRouter(prefix="/api/logs", tags=["logs"])


class LogTailOut(BaseModel):
    agent: str
    lines: int
    content: str


@router.get("/{agent_name}", response_model=LogTailOut)
def tail(agent_name: str, lines: int = Query(default=100, ge=1, le=500)) -> LogTailOut:
    try:
        return LogTailOut(agent=agent_name, lines=lines, content=read_tail(agent_name, lines))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/{agent_name}/health", response_model=LogHealth)
def health(agent_name: str) -> LogHealth:
    return get_log_health(agent_name)
