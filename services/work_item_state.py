from __future__ import annotations

from datetime import timedelta

from models.workbench import WorkItem, now
from settings import get_settings


WORK_ITEM_STATUSES = {
    "queued",
    "running",
    "blocked",
    "review",
    "done",
    "failed",
    "sync_failed",
    "archived",
}

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "queued": {"queued", "running", "failed", "blocked"},
    "running": {"running", "blocked", "review", "done", "failed", "queued", "sync_failed"},
    "blocked": {"blocked", "running", "queued", "failed"},
    "review": {"review", "queued", "done", "sync_failed", "failed"},
    "sync_failed": {"sync_failed", "queued", "done", "failed"},
    "failed": {"failed", "queued", "blocked"},
    "done": {"done", "archived", "queued"},
    "archived": {"archived", "queued"},
}


class WorkItemStateConflict(ValueError):
    pass


def _lease_expiry() -> object:
    return now() + timedelta(seconds=get_settings().workbench.runner_lease_seconds)


def transition_work_item(
    item: WorkItem,
    target: str,
    *,
    expected: set[str] | None = None,
    lease_owner: str | None = None,
    keep_lease: bool = False,
) -> None:
    """Apply a checked state transition to the aggregate in the current transaction."""
    current = item.status
    if target not in WORK_ITEM_STATUSES:
        raise WorkItemStateConflict(f"未知任务状态：{target}")
    if expected is not None and current not in expected:
        raise WorkItemStateConflict(f"任务当前状态为 {current}，期望 {sorted(expected)}")
    if target not in ALLOWED_TRANSITIONS.get(current, set()):
        raise WorkItemStateConflict(f"禁止任务状态转移：{current} -> {target}")
    if target != current:
        item.state_version = (item.state_version or 0) + 1
    item.status = target
    if target == "running":
        item.lease_owner = lease_owner or item.lease_owner
        item.heartbeat_at = now()
        item.lease_expires_at = _lease_expiry()
    elif not keep_lease and target != "running":
        item.lease_owner = None
        item.heartbeat_at = None
        item.lease_expires_at = None


def touch_work_item_lease(item: WorkItem, owner: str | None = None) -> None:
    if owner and item.lease_owner not in {None, owner}:
        raise WorkItemStateConflict("任务租约已被其他 Runner 持有")
    item.heartbeat_at = now()
    item.lease_expires_at = _lease_expiry()
    if owner:
        item.lease_owner = owner


def release_work_item_lease(item: WorkItem) -> None:
    item.lease_owner = None
    item.heartbeat_at = None
    item.lease_expires_at = None
