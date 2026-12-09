from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import ContextManager, Protocol

from sqlalchemy import update

from database.session import SessionLocal
from logger import logger
from models.workbench import ExecutionRun, Project, WorkItem, now
from services.workbench_service import add_event, new_id
from services.runner_identity import RUNNER_ID
from settings import get_settings
from services.work_item_state import transition_work_item


@dataclass(frozen=True)
class AgentExecutor:
    start: Callable[[str], None]
    shutdown: Callable[[], None]
    history: Callable[[str, str | None], dict] | None = None


def claim_queued_work_item(db, item_id: str) -> bool:
    result = db.execute(
        update(WorkItem)
        .where(WorkItem.id == item_id, WorkItem.status == "queued")
        .values(
            status="running",
            error=None,
            state_version=WorkItem.state_version + 1,
            lease_owner=RUNNER_ID,
            heartbeat_at=now(),
            lease_expires_at=now() + timedelta(seconds=get_settings().workbench.runner_lease_seconds),
        )
    ).rowcount == 1
    return result == 1


def queue_conversation_message(db, item_id: str, message: str) -> bool:
    return db.execute(
        update(WorkItem)
        .where(WorkItem.id == item_id, WorkItem.mode == "conversation", WorkItem.status.in_(("review", "done", "failed")))
        .values(
            status="queued",
            next_prompt=message,
            error=None,
            completed_at=None,
            state_version=WorkItem.state_version + 1,
            lease_owner=None,
            heartbeat_at=None,
            lease_expires_at=None,
        )
    ).rowcount == 1


def complete_conversation(db, item_id: str, review_updated_at: datetime) -> bool:
    return db.execute(
        update(WorkItem)
        .where(
            WorkItem.id == item_id,
            WorkItem.mode == "conversation",
            WorkItem.status == "review",
            WorkItem.updated_at == review_updated_at,
        )
        .values(
            status="done",
            completed_at=now(),
            state_version=WorkItem.state_version + 1,
            lease_owner=None,
            heartbeat_at=None,
            lease_expires_at=None,
        )
    ).rowcount == 1


class ConversationClient(Protocol):
    def open_thread(self, cwd: str, session_id: str | None, stopped: threading.Event) -> str: ...
    def start_turn(self, session_id: str, run_id: str, prompt: str, stopped: threading.Event) -> str: ...
    def set_thread_title(self, session_id: str, title: str, stopped: threading.Event) -> None: ...
    def finish_turn(self, session_id: str, turn_id: str, timeout: float, stopped: threading.Event) -> tuple[str, str, str | None]: ...
    def read_history(self, session_id: str, cursor: str | None) -> dict: ...


class ConversationExecutor:
    def __init__(self, connection: Callable[[], ContextManager[ConversationClient]], timeout: Callable[[], float]):
        self.connection = connection
        self.timeout = timeout
        self.stopping = threading.Event()
        self.workers: set[threading.Thread] = set()
        self.lock = threading.Lock()

    def start(self, item_id: str) -> None:
        with self.lock:
            if self.stopping.is_set():
                return
            worker = threading.Thread(target=self._run, args=(item_id,), name=f"conversation-{item_id}", daemon=True)
            self.workers.add(worker)
            worker.start()

    def shutdown(self) -> None:
        with self.lock:
            self.stopping.set()
            workers = list(self.workers)
        for worker in workers:
            worker.join(timeout=3)

    def _run(self, item_id: str) -> None:
        try:
            self._run_turn(item_id)
        finally:
            with self.lock:
                self.workers.discard(threading.current_thread())

    def _run_turn(self, item_id: str) -> None:
        run_id = new_id()
        claimed = False
        try:
            with SessionLocal() as db:
                if not claim_queued_work_item(db, item_id):
                    return
                db.commit()
                claimed = True
                item = db.get(WorkItem, item_id)
                project = db.get(Project, item.project_id)
                if not project or not Path(project.repo_path).is_dir():
                    raise RuntimeError("项目目录不存在")
                cwd, session_id, title = project.repo_path, item.session_id, item.title
                prompt = item.next_prompt or item.prompt or item.description
            with self.connection() as client:
                thread_id = client.open_thread(cwd, session_id, self.stopping)
                if session_id and thread_id != session_id:
                    raise RuntimeError("Agent 返回了另一个会话 ID")
                with SessionLocal() as db:
                    item = db.get(WorkItem, item_id)
                    item.session_id = thread_id
                    item.next_prompt = None
                    db.add(ExecutionRun(id=run_id, work_item_id=item_id, session_id=thread_id, prompt=prompt))
                    add_event(db, item_id, "started", "Agent 开始对话", {"run_id": run_id, "executor": item.executor})
                    db.commit()
                turn_id = client.start_turn(thread_id, run_id, prompt, self.stopping)
                status, text, error = client.finish_turn(thread_id, turn_id, self.timeout(), self.stopping)
                if not session_id:
                    try:
                        client.set_thread_title(thread_id, title, self.stopping)
                    except (OSError, RuntimeError) as exc:
                        logger.debug("Unable to set conversation title: {}", exc)
            if status == "completed":
                self._settle(item_id, run_id, "success", text)
            else:
                state = "interrupted" if status == "interrupted" else "failed"
                self._settle(item_id, run_id, state, text, error or "Agent 轮次未完成")
        except InterruptedError as exc:
            if claimed:
                self._settle(item_id, run_id, "interrupted", error=str(exc))
        except Exception as exc:
            logger.warning("Conversation execution failed for {}: {}", item_id, type(exc).__name__)
            if claimed:
                self._settle(item_id, run_id, "failed", error=str(exc)[:2000])

    def _settle(self, item_id: str, run_id: str, status: str, text: str = "", error: str | None = None) -> None:
        with SessionLocal() as db:
            item = db.get(WorkItem, item_id)
            run = db.get(ExecutionRun, run_id)
            if item is None or item.status != "running" or (run and run.status != "running"):
                return
            timestamp = now()
            if run:
                run.status = status
                run.final_text = text or None
                run.error = error
                run.ended_at = timestamp
            transition_work_item(item, "review" if status == "success" else "failed", expected={"running"})
            item.completed_at = None
            item.error = error
            if text:
                item.result_summary = text
            if status == "success":
                add_event(db, item_id, "review_ready", "Agent 已回复，等待你的复核", {"run_id": run_id})
            else:
                add_event(db, item_id, status, error or "Agent 轮次未完成", {"run_id": run.id if run else None})
            db.commit()

    def read_history(self, session_id: str, cursor: str | None) -> dict:
        with self.connection() as client:
            return client.read_history(session_id, cursor)
