from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from api import logs, screenshot, status, wechat, workbench
from database.session import SessionLocal, init_db
from logger import logger
from services.pi_workbench_service import scheduler
from services.workbench_service import cleanup_review_images
from settings import BASE_DIR


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    init_db()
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
