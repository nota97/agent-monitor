from __future__ import annotations

import threading
import time

from sqlalchemy import desc, or_, update

from database.session import SessionLocal
from logger import logger
from models.workbench import ExecutionRun, WorkItem, now
from services.agent_workbench_service import AgentExecutor, ConversationExecutor
from services.codex_app_server import CodexAppServer
from services.pi_workbench_service import shutdown_pi_runtimes, start_work_item
from services.workbench_service import (
    add_event, archive_stale_work_packages, project_lock_filter, work_item_executor, work_item_mode,
)
from services.work_item_state import transition_work_item
from settings import get_settings


codex_executor = ConversationExecutor(CodexAppServer, lambda: get_settings().workbench.codex_turn_timeout_seconds)
EXECUTORS = {
    "pi": AgentExecutor(start_work_item, shutdown_pi_runtimes),
    "codex": AgentExecutor(codex_executor.start, codex_executor.shutdown, codex_executor.read_history),
}


class WorkbenchScheduler:
    def __init__(self) -> None:
        self.running = False
        self.thread: threading.Thread | None = None
        self.stop_event = threading.Event()
        self._archive_sweep_at = 0.0

    def start(self) -> None:
        if self.running or not get_settings().workbench.enabled:
            return
        codex_executor.stopping.clear()
        self._recover()
        self.running = True
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._loop, name="workbench-scheduler", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.running = False
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=3)
        for executor in EXECUTORS.values():
            executor.shutdown()
        self.thread = None

    def _recover(self) -> None:
        db = SessionLocal()
        try:
            cutoff = now()
            running_runs = db.query(ExecutionRun).filter(ExecutionRun.status == "running").all()
            active_pi_items = set()
            for run in running_runs:
                if run.lease_expires_at is not None and run.lease_expires_at.timestamp() > cutoff.timestamp():
                    active_pi_items.add(run.work_item_id)
                    continue
                run.status = "interrupted"
                run.error = "工作台服务重启"
                run.ended_at = now()
            for item in db.query(WorkItem).filter(WorkItem.status == "running").all():
                if work_item_mode(item) == "conversation":
                    transition_work_item(item, "failed", expected={"running"})
                    item.error = "工作台重启中断了本轮，发送新消息可继续会话。"
                    add_event(db, item.id, "interrupted", item.error)
                    continue
                if item.id in active_pi_items or (
                    item.lease_expires_at is not None and item.lease_expires_at.timestamp() > cutoff.timestamp()
                ):
                    continue
                prior_recoveries = (
                    db.query(ExecutionRun)
                    .filter(
                        ExecutionRun.work_item_id == item.id,
                        ExecutionRun.status == "interrupted",
                        ExecutionRun.error == "工作台服务重启",
                    )
                    .count()
                )
                if prior_recoveries >= 2:
                    transition_work_item(item, "blocked", expected={"running"})
                    item.error = "工作台连续恢复失败，已暂停自动重试，请人工检查后再启动。"
                    item.next_prompt = "请检查工作台服务和当前 Pi 会话，确认环境稳定后再使用重试或新会话重启。"
                    add_event(db, item.id, "recovery_blocked", "工作台连续恢复失败，已暂停自动派发", {"attempts": prior_recoveries})
                    continue
                transition_work_item(item, "queued", expected={"running"})
                item.next_prompt = "工作台服务曾重启，请检查当前工作区后继续任务。"
            db.commit()
        finally:
            db.close()

    def _loop(self) -> None:
        delay = max(0.5, get_settings().workbench.poll_seconds)
        while self.running:
            try:
                self._recover_expired_leases()
                self._dispatch()
            except Exception:
                logger.exception("Workbench scheduler failed")
            if time.time() >= self._archive_sweep_at:
                self._archive_sweep_at = time.time() + 86400
                try:
                    self._archive_sweep()
                except Exception:
                    logger.exception("Work package archive sweep failed")
            if self.stop_event.wait(delay):
                break

    def _recover_expired_leases(self) -> None:
        current = now()
        db = SessionLocal()
        try:
            runs = (
                db.query(ExecutionRun)
                .join(WorkItem, WorkItem.id == ExecutionRun.work_item_id)
                .filter(WorkItem.executor == "pi", ExecutionRun.status == "running",
                        or_(ExecutionRun.lease_expires_at <= current, ExecutionRun.lease_expires_at.is_(None)))
                .all()
            )
            for run in runs:
                # Recheck in the write so a fresh heartbeat wins over a stale read.
                interrupted = db.execute(
                    update(ExecutionRun)
                    .where(ExecutionRun.id == run.id, ExecutionRun.status == "running",
                           or_(ExecutionRun.lease_expires_at <= current, ExecutionRun.lease_expires_at.is_(None)))
                    .values(status="interrupted", error="Runner 租约已过期，执行进程已停止或失联",
                            ended_at=current, heartbeat_at=None, lease_expires_at=None)
                    .execution_options(synchronize_session=False)
                ).rowcount
                if not interrupted:
                    continue
                item = db.get(WorkItem, run.work_item_id)
                newer_run = db.query(ExecutionRun.id).filter(
                    ExecutionRun.work_item_id == run.work_item_id,
                    ExecutionRun.started_at > run.started_at,
                ).first()
                if item is not None and item.status == "running" and newer_run is None:
                    transition_work_item(item, "failed", expected={"running"})
                    item.error = "Runner 租约已过期，任务未完成，可重试"
                    add_event(db, item.id, "runner_lease_expired", item.error, {"run_id": run.id})
            if runs:
                db.commit()
        finally:
            db.close()

    def _archive_sweep(self) -> None:
        db = SessionLocal()
        try:
            archived = archive_stale_work_packages(db)
            if archived:
                logger.info("工作包证据归档完成: {} 个包压缩为 evidence.tar.gz", archived)
        finally:
            db.close()

    def _dispatch(self) -> None:
        db = SessionLocal()
        try:
            active_items = db.query(WorkItem).filter(project_lock_filter()).all()
            candidates = (
                db.query(WorkItem)
                .filter(WorkItem.status == "queued")
                .order_by(desc(WorkItem.priority), WorkItem.created_at)
                .all()
            )
            selected: list[tuple[str, str]] = []
            for item in candidates:
                if _has_module_conflict(item, active_items):
                    continue
                active_items.append(item)
                selected.append((item.id, work_item_executor(item)))
        finally:
            db.close()
        for item_id, executor in selected:
            EXECUTORS[executor].start(item_id)

def _has_module_conflict(candidate: WorkItem, active_items: list[WorkItem]) -> bool:
    for active in active_items:
        if active.project_id != candidate.project_id:
            continue
        if active.module_key is None or candidate.module_key is None or active.module_key == candidate.module_key:
            return True
    return False


scheduler = WorkbenchScheduler()
