from __future__ import annotations

from loguru import logger
from settings import BASE_DIR

LOG_DIR = BASE_DIR / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)

logger.remove()
logger.add(LOG_DIR / "app.log", rotation="10 MB", retention="14 days", encoding="utf-8", backtrace=True, diagnose=True)
logger.add(lambda msg: print(msg, end=""), level="INFO")

__all__ = ["logger"]
