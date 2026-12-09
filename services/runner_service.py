from __future__ import annotations

import json
import time
from datetime import timedelta
from sqlalchemy import update

from database.session import SessionLocal, init_db
from logger import logger
from models.workbench import RunnerCommand, now
from services.pi_workbench_service import process_runner_command, shutdown_pi_runtimes
from services.runner_identity import RUNNER_ID
from settings import get_settings


def process_commands_once(limit: int = 20) -> int:
    commands: list[dict[str, str | None]] = []
    with SessionLocal() as db:
        stale_before = now() - timedelta(seconds=get_settings().workbench.runner_lease_seconds)
        db.execute(
            update(RunnerCommand)
            .where(RunnerCommand.status == "running", RunnerCommand.started_at < stale_before)
            .values(status="queued", runner_id=None, started_at=None, error="Runner 租约过期，重新排队")
        )
        candidates = (
            db.query(RunnerCommand)
            .filter(RunnerCommand.status == "queued")
            .order_by(RunnerCommand.created_at)
            .limit(limit)
            .all()
        )
        for command in candidates:
            claimed = db.execute(
                update(RunnerCommand)
                .where(RunnerCommand.id == command.id, RunnerCommand.status == "queued")
                .values(status="running", runner_id=RUNNER_ID, started_at=now())
            ).rowcount
            if claimed == 1:
                commands.append({
                    "id": command.id,
                    "work_item_id": command.work_item_id,
                    "command": command.command,
                    "payload": command.payload,
                })
        db.commit()

    for command in commands:
        try:
            payload = json.loads(command["payload"] or "{}")
            process_runner_command(command["command"] or "", command["work_item_id"], payload)
            status, error = "done", None
        except Exception as exc:
            logger.exception("Runner command failed: {}", command["command"])
            status, error = "failed", str(exc)[:2000]
        with SessionLocal() as db:
            current = db.get(RunnerCommand, command["id"])
            if current is not None:
                current.status = status
                current.error = error
                current.ended_at = now()
                db.commit()
    return len(commands)


def run_forever() -> None:
    init_db()
    try:
        while True:
            processed = process_commands_once()
            if not processed:
                time.sleep(get_settings().workbench.runner_poll_seconds)
    finally:
        shutdown_pi_runtimes()
