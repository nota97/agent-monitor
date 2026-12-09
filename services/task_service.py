from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime
from itertools import count
from pathlib import Path

from sqlalchemy import desc
from sqlalchemy.orm import Session

from database.session import SessionLocal
from logger import logger
from models.task import Task
from models.workbench import Project, WorkItem
from providers.telegram_push import push_telegram_message
from providers.wechaty_provider import push_message
from services.format_service import divider, format_duration, truncate_text
from services.security_service import find_forbidden_keyword
from services.state_service import get_agent_session, get_work_dir, set_agent_session
from settings import get_settings
from services.workbench_service import add_event, new_id

_counter = count(1)
_running_processes: dict[str, subprocess.Popen[str]] = {}
TASK_TIMEOUT_SECONDS = 60 * 60
COMMON_BIN_DIRS = [
    "/opt/homebrew/bin",
    "/usr/local/bin",
    str(Path.home() / ".local" / "bin"),
    "/Applications/ChatGPT.app/Contents/Resources",
]


def _new_task_id() -> str:
    return f"{datetime.now():%Y%m%d%H%M%S}{next(_counter):03d}"


def create_task(db: Session, agent: str, prompt: str, requester: str) -> Task:
    forbidden = find_forbidden_keyword(prompt)
    if forbidden:
        raise ValueError(f"任务包含危险关键词: {forbidden}")
    if agent not in {"claude", "codex"}:
        raise ValueError("当前仅支持 claude/codex 任务")

    task = Task(id=_new_task_id(), agent=agent, prompt=prompt.strip(), requester=requester, status="pending")
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def submit_legacy_task(db: Session, agent: str, prompt: str, requester: str) -> Task:
    """Compatibility adapter. New chat submissions enter the WorkItem queue."""
    forbidden = find_forbidden_keyword(prompt)
    if forbidden:
        raise ValueError(f"任务包含危险关键词: {forbidden}")
    if agent not in {"claude", "codex"}:
        raise ValueError("当前仅支持 claude/codex 任务")
    work_dir = get_work_dir()
    projects = list(db.query(Project).filter(Project.active.is_(True)).all())
    project = next((entry for entry in projects if work_dir and Path(entry.repo_path).resolve() == work_dir.resolve()), None)
    if project is None and len(projects) == 1:
        project = projects[0]
    if project is None:
        raise ValueError("请先使用 /dir 设置一个已登记的项目目录")
    prompt = prompt.strip()
    item = WorkItem(
        id=new_id(),
        project_id=project.id,
        title=f"{agent}：{prompt[:100]}",
        description=prompt,
        source_type="wechat_legacy",
        status="queued",
        mode="conversation" if agent == "codex" else "change",
        executor="codex" if agent == "codex" else "pi",
        reviewer_enabled=agent != "codex",
        prompt=prompt,
    )
    db.add(item)
    db.flush()
    add_event(db, item.id, "created", "由旧消息入口转换为 WorkItem 任务")
    task = Task(
        id=_new_task_id(),
        agent=agent,
        prompt=prompt,
        requester=requester,
        status="pending",
        work_item_id=item.id,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def list_tasks(db: Session, limit: int = 10) -> list[Task]:
    tasks = list(db.query(Task).order_by(desc(Task.created_at)).limit(limit).all())
    for task in tasks:
        _sync_legacy_task(db, task)
    db.commit()
    return tasks


def _sync_legacy_task(db: Session, task: Task) -> None:
    if not task.work_item_id:
        return
    item = db.get(WorkItem, task.work_item_id)
    if item is None:
        return
    status = {
        "queued": "pending",
        "running": "running",
        "blocked": "running",
        "review": "success",
        "done": "success",
        "failed": "failed",
        "sync_failed": "failed",
    }.get(item.status)
    if status:
        task.status = status
    task.result_summary = item.result_summary
    task.error = item.error
    if item.completed_at:
        task.ended_at = item.completed_at
        created_at = task.created_at
        completed_at = item.completed_at
        if created_at.tzinfo is None and completed_at.tzinfo is not None:
            created_at = created_at.replace(tzinfo=completed_at.tzinfo)
        elif completed_at.tzinfo is None and created_at.tzinfo is not None:
            completed_at = completed_at.replace(tzinfo=created_at.tzinfo)
        task.duration_seconds = int((completed_at - created_at).total_seconds())


def list_running_tasks(db: Session, requester: str | None = None) -> list[Task]:
    query = db.query(Task).filter(Task.status.in_(["pending", "running"]))
    if requester:
        query = query.filter(Task.requester == requester)
    tasks = list(query.order_by(desc(Task.created_at)).all())
    for task in tasks:
        _sync_legacy_task(db, task)
    db.commit()
    return tasks


def get_task(db: Session, task_id: str) -> Task | None:
    return db.get(Task, task_id)


def cancel_task(db: Session, requester: str, task_id: str | None = None) -> Task | None:
    task = db.get(Task, task_id) if task_id else (list_running_tasks(db, requester) or [None])[0]
    if task is None or task.status not in {"pending", "running"}:
        return None

    if task.work_item_id:
        from services.pi_workbench_service import cancel_work_item

        cancel_work_item(task.work_item_id)
        task.status = "cancelled"
        task.error = "用户取消"
        db.commit()
        db.refresh(task)
        return task

    proc = _running_processes.get(task.id)
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    now = datetime.now().astimezone()
    task.status = "cancelled"
    task.ended_at = now
    if task.started_at:
        task.duration_seconds = int((now - task.started_at).total_seconds())
    task.error = "用户取消"
    db.commit()
    db.refresh(task)
    return task


def _summary(text: str, limit: int = 12000) -> str:
    text = text.strip()
    return text[:limit] if len(text) > limit else text


def _agent_executable(name: str) -> str:
    env_name = f"{name.upper()}_BIN"
    if os.getenv(env_name):
        return os.environ[env_name]

    configured = getattr(get_settings().workbench, f"{name}_bin", None)
    if configured:
        configured_path = Path(configured).expanduser()
        if configured_path.exists():
            return str(configured_path)

    path = os.environ.get("PATH", "")
    search_path = os.pathsep.join([path, *COMMON_BIN_DIRS])
    return shutil.which(name, path=search_path) or name


def _notify_task(task: Task) -> None:
    agent_name = "Claude" if task.agent == "claude" else "Codex"
    title = {"success": f"{agent_name}任务完成", "failed": f"{agent_name}任务失败", "cancelled": f"{agent_name}任务已取消"}.get(task.status)
    if not title:
        return

    detail = task.result_summary if task.status == "success" else task.error
    icon = {"success": "✅", "failed": "❌", "cancelled": "🛑"}.get(task.status, "•")
    message = (
        f"{icon} {title}\n"
        f"{divider()}\n"
        f"任务ID  {task.id}\n"
        f"Agent   {task.agent}\n"
        f"状态    {task.status}\n"
        f"耗时    {format_duration(task.duration_seconds)}\n\n"
        f"结果\n{truncate_text(detail or '', 12000)}"
    )
    if task.requester.startswith("tg:"):
        push_telegram_message(task.requester.removeprefix("tg:"), message)
    else:
        push_message(task.requester, message)


def _latest_claude_session_id(started_at: datetime, work_dir: Path | None) -> str | None:
    base = Path.home() / ".claude" / "projects"
    if not base.exists():
        return None

    expected_cwd = str(work_dir) if work_dir else None
    candidates = [path for path in base.rglob("*.jsonl") if path.is_file() and path.stat().st_mtime >= started_at.timestamp() - 2]
    for path in sorted(candidates, key=lambda item: item.stat().st_mtime, reverse=True):
        try:
            for line in path.open("r", encoding="utf-8", errors="replace"):
                payload = json.loads(line)
                session_id = payload.get("sessionId")
                cwd = payload.get("cwd")
                if session_id and (expected_cwd is None or cwd == expected_cwd):
                    return str(session_id)
        except (OSError, json.JSONDecodeError):
            continue
    return None


def _latest_codex_session_id(started_at: datetime) -> str | None:
    sessions_dir = Path.home() / ".codex" / "sessions"
    if not sessions_dir.exists():
        return None

    candidates = [
        path
        for path in sessions_dir.rglob("rollout-*.jsonl")
        if path.is_file() and path.stat().st_mtime >= started_at.timestamp() - 2
    ]
    for path in sorted(candidates, key=lambda item: item.stat().st_mtime, reverse=True):
        try:
            first_line = path.open("r", encoding="utf-8", errors="replace").readline()
            payload = json.loads(first_line).get("payload", {})
        except (OSError, json.JSONDecodeError):
            continue
        if payload.get("originator") == "codex_exec" and payload.get("id"):
            return str(payload["id"])
    return None


def _build_agent_command(agent: str, prompt: str, requester: str) -> list[str]:
    work_dir = get_work_dir()
    if agent == "claude":
        claude = _agent_executable("claude")
        session_id = get_agent_session("claude", requester)
        if session_id:
            return [claude, "-p", "--resume", session_id, prompt]
        return [claude, "-p", prompt]
    if agent == "codex":
        codex = _agent_executable("codex")
        session_id = get_agent_session("codex", requester)
        if session_id:
            return [codex, "-a", "never", "exec", "resume", "--skip-git-repo-check", session_id, prompt]

        cmd = [codex, "-a", "never", "exec", "--skip-git-repo-check"]
        if work_dir:
            cmd.extend(["-C", str(work_dir)])
        cmd.append(prompt)
        return cmd
    raise ValueError(f"unsupported agent: {agent}")


def _task_cwd(agent: str) -> str | None:
    work_dir = get_work_dir()
    return str(work_dir) if work_dir and agent in {"claude", "codex"} else None


def run_agent_task(task_id: str) -> None:
    db = SessionLocal()
    task = db.get(Task, task_id)
    if task is None:
        db.close()
        return

    if task.work_item_id:
        from services.pi_workbench_service import start_work_item

        db.close()
        start_work_item(task.work_item_id)
        return

    started_at = datetime.now().astimezone()
    task.status = "running"
    task.started_at = started_at
    db.commit()

    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            _build_agent_command(task.agent, task.prompt, task.requester),
            cwd=_task_cwd(task.agent),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        _running_processes[task.id] = proc
        stdout, stderr = proc.communicate(timeout=TASK_TIMEOUT_SECONDS)

        db.refresh(task)
        if task.status == "cancelled":
            return

        task.ended_at = datetime.now().astimezone()
        task.duration_seconds = int((task.ended_at - started_at).total_seconds())
        if proc.returncode == 0:
            task.status = "success"
            task.result_summary = _summary(stdout or "任务完成")
            if task.agent == "claude":
                work_dir = get_work_dir()
                session_id = get_agent_session("claude", task.requester) or _latest_claude_session_id(started_at, work_dir)
                if session_id:
                    set_agent_session("claude", task.requester, session_id)
            if task.agent == "codex":
                session_id = get_agent_session("codex", task.requester) or _latest_codex_session_id(started_at)
                if session_id:
                    set_agent_session("codex", task.requester, session_id)
        else:
            task.status = "failed"
            task.error = _summary(stderr or f"{task.agent} exited with {proc.returncode}")
    except subprocess.TimeoutExpired:
        if proc and proc.poll() is None:
            proc.kill()
        task.ended_at = datetime.now().astimezone()
        task.duration_seconds = int((task.ended_at - started_at).total_seconds())
        task.status = "failed"
        task.error = f"任务超时：{format_duration(TASK_TIMEOUT_SECONDS)}"
    except Exception as exc:
        logger.exception("Agent task failed: {}", task_id)
        task.ended_at = datetime.now().astimezone()
        task.duration_seconds = int((task.ended_at - started_at).total_seconds())
        task.status = "failed"
        task.error = str(exc)
    finally:
        _running_processes.pop(task_id, None)
        db.commit()
        db.refresh(task)
        _notify_task(task)
        db.close()


def run_claude_task(task_id: str) -> None:
    run_agent_task(task_id)
