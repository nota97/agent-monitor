from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

from database.session import SessionLocal
from models.workbench import RunnerCommand, now


def enqueue_runner_command(command: str, work_item_id: str | None = None, payload: dict[str, Any] | None = None) -> str:
    command_id = uuid4().hex[:16]
    with SessionLocal() as db:
        db.add(
            RunnerCommand(
                id=command_id,
                work_item_id=work_item_id,
                command=command,
                payload=json.dumps(payload or {}, ensure_ascii=False),
                status="queued",
                created_at=now(),
            )
        )
        db.commit()
    return command_id


def has_pending_runner_command(command: str, work_item_id: str | None) -> bool:
    with SessionLocal() as db:
        query = db.query(RunnerCommand.id).filter(
            RunnerCommand.command == command,
            RunnerCommand.status.in_(("queued", "running")),
        )
        if work_item_id is None:
            query = query.filter(RunnerCommand.work_item_id.is_(None))
        else:
            query = query.filter(RunnerCommand.work_item_id == work_item_id)
        return query.first() is not None
