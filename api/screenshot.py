from __future__ import annotations

from fastapi import APIRouter, HTTPException

from schemas import ScreenshotResult
from services.screenshot_service import capture_desktop, capture_desktop_screens, capture_window

router = APIRouter(prefix="/api/screenshot", tags=["screenshot"])


@router.post("/desktop", response_model=ScreenshotResult)
def desktop() -> ScreenshotResult:
    try:
        return capture_desktop()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/screens", response_model=list[ScreenshotResult])
def screens() -> list[ScreenshotResult]:
    try:
        return capture_desktop_screens()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/window/{agent_name}", response_model=ScreenshotResult)
def window(agent_name: str) -> ScreenshotResult:
    try:
        return capture_window(agent_name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
