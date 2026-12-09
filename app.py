from __future__ import annotations

import os
import fcntl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

os.environ.setdefault("AGENT_MONITOR_PROCESS_ROLE", "api")

from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from api import logs, screenshot, status, wechat, workbench
from database.session import SessionLocal, init_db
from logger import logger
from services.workbench_scheduler import scheduler
from services.workbench_service import cleanup_review_images
from settings import BASE_DIR


_BACKEND_LOCK_PATH = BASE_DIR / ".pids" / "backend.lock"
_backend_lock_handle = None


def _acquire_backend_lock() -> bool:
    """Keep failed duplicate uvicorn instances from running task recovery."""
    global _backend_lock_handle
    _BACKEND_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    handle = _BACKEND_LOCK_PATH.open("a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return False
    _backend_lock_handle = handle
    return True


def _release_backend_lock() -> None:
    global _backend_lock_handle
    if _backend_lock_handle is None:
        return
    fcntl.flock(_backend_lock_handle.fileno(), fcntl.LOCK_UN)
    _backend_lock_handle.close()
    _backend_lock_handle = None


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    # Schema upgrades are required for every serving process, even if another one owns task scheduling.
    init_db()
    if not _acquire_backend_lock():
        logger.warning("Agent Monitor 已有其他实例运行，本实例跳过工作台调度器")
        yield
        return
    db = SessionLocal()
    try:
        cleanup_review_images(db)
        db.commit()
    finally:
        db.close()
    scheduler_enabled = os.getenv("AGENT_MONITOR_TESTING") != "1"
    if scheduler_enabled:
        scheduler.start()
    logger.info("Agent Monitor started")
    yield
    if scheduler_enabled:
        scheduler.stop()
    _release_backend_lock()


app = FastAPI(title="WeChat Agent Monitor", version="0.1.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse("/workbench")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


app.include_router(status.router)
app.include_router(screenshot.router)
app.include_router(logs.router)
app.include_router(wechat.router)
app.include_router(workbench.router)
