from __future__ import annotations

import json
import os
import signal
import shutil
import subprocess
import threading
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from sqlalchemy import desc

from database.session import SessionLocal
from logger import logger
from models.workbench import Blocker, ExecutionRun, Project, Review, WorkItem
from services.workbench_service import ACTIVE_PROJECT_STATUSES, add_event, build_task_prompt, new_id
from settings import BASE_DIR, get_settings


def now() -> datetime:
    return datetime.now().astimezone()


def _pi_executable() -> str:
    configured = get_settings().workbench.pi_bin
    if Path(configured).expanduser().exists():
        return str(Path(configured).expanduser())
    path = os.pathsep.join(
        [
            os.environ.get("PATH", ""),
            str(Path.home() / ".local" / "bin"),
            "/opt/homebrew/bin",
            "/usr/local/bin",
        ]
    )
    return shutil.which(configured, path=path) or configured


def _assistant_text(message: dict) -> str:
    if message.get("role") != "assistant":
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(
        str(part.get("text", ""))
        for part in content
        if isinstance(part, dict) and part.get("type") == "text"
    ).strip()


def _git_output(repo_path: str, args: list[str], limit: int = 60000) -> str:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc)
    output = (result.stdout or result.stderr).strip()
    return output[:limit]


def collect_review(repo_path: str) -> tuple[str, str, str]:
    if not (Path(repo_path) / ".git").exists():
        note = "当前目录不是 Git 仓库，无法生成差异。"
        return note, "", note
    status = _git_output(repo_path, ["status", "--short"])
    stat = _git_output(repo_path, ["diff", "HEAD", "--stat", "--"])
    diff = _git_output(repo_path, ["diff", "HEAD", "--no-color", "--"])
    changed_files = "\n".join(line[3:] if len(line) > 3 else line for line in status.splitlines())
    return stat or "没有已跟踪文件差异", changed_files, diff or "没有已跟踪文件差异"


class PiRuntime:
    def __init__(self, item_id: str, run_id: str, project: Project, session_id: str, prompt: str) -> None:
        self.item_id = item_id
        self.run_id = run_id
        self.project = project
        self.session_id = session_id
        self.prompt = prompt
        self.process: subprocess.Popen[str] | None = None
        self.write_lock = threading.Lock()
        self.final_text = ""
        self.last_error = ""
        self.settled = False
        self.restarting = False

    def start(self) -> None:
        command = [
            _pi_executable(),
            "--mode",
            "rpc",
            "--session-id",
            self.session_id,
            "--name",
            f"Workbench {self.item_id}",
            "--extension",
            str(BASE_DIR / "extensions" / "workbench-gate.ts"),
            "--approve",
        ]
        self.process = subprocess.Popen(
            command,
            cwd=self.project.repo_path,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        threading.Thread(target=self._read_stdout, name=f"pi-out-{self.item_id}", daemon=True).start()
        threading.Thread(target=self._read_stderr, name=f"pi-err-{self.item_id}", daemon=True).start()
        self.send({"id": "task-prompt", "type": "prompt", "message": self.prompt})

    def send(self, payload: dict) -> None:
        if self.process is None or self.process.stdin is None or self.process.poll() is not None:
            raise RuntimeError("Pi 会话当前不在线")
        with self.write_lock:
            self.process.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self.process.stdin.flush()

    def respond(self, blocker: Blocker, approved: bool, value: str | None) -> None:
        response = {"type": "extension_ui_response", "id": blocker.request_id}
        if blocker.method == "confirm":
            response["confirmed"] = approved
        elif not approved:
            response["cancelled"] = True
        else:
            response["value"] = value or (_first_option(blocker.options) if blocker.method == "select" else "已处理")
        self.send(response)

    def reload_resources(self) -> None:
        self.send({"id": f"reload-{uuid4().hex}", "type": "prompt", "message": "/workbench-reload"})

    def stop_for_restart(self) -> None:
        self.settled = True
        try:
            self.send({"type": "abort"})
        except RuntimeError:
            pass
        if self.process is None or self.process.poll() is not None:
            return
        try:
            self.process.wait(timeout=3)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(self.process.pid, signal.SIGTERM)
            self.process.wait(timeout=2)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def abort(self) -> None:
        try:
            self.send({"type": "abort"})
        except RuntimeError:
            pass
        if self.process and self.process.poll() is None:
            self.process.terminate()

    def shutdown(self) -> None:
        self.settled = True
        db = SessionLocal()
        try:
            item = db.get(WorkItem, self.item_id)
            run = db.get(ExecutionRun, self.run_id)
            if run and run.status == "running":
                run.status = "interrupted"
                run.error = "工作台服务停止"
                run.ended_at = now()
            if item and item.status == "running":
                item.status = "queued"
                item.next_prompt = "工作台服务曾停止，请检查当前工作区后继续任务。"
                add_event(db, item.id, "interrupted", "服务停止，任务将在恢复后重新排队")
            db.commit()
        finally:
            db.close()
        if self.process and self.process.poll() is None:
            self.process.terminate()

    def _read_stdout(self) -> None:
        assert self.process is not None and self.process.stdout is not None
        try:
            for line in self.process.stdout:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                try:
                    self._handle_event(event)
                except Exception:
                    logger.exception("Pi event handling failed: {}", self.item_id)
                if self.settled:
                    break
        finally:
            if not self.settled:
                code = self.process.poll()
                self._fail(self.last_error or f"Pi 进程意外退出: {code}")
            _remove_runtime(self.item_id, self)

    def _read_stderr(self) -> None:
        assert self.process is not None and self.process.stderr is not None
        for line in self.process.stderr:
            if line.strip():
                self.last_error = line.strip()

    def _handle_event(self, event: dict) -> None:
        event_type = event.get("type")
        if event_type == "extension_ui_request":
            method = str(event.get("method") or "")
            if method in {"select", "confirm", "input", "editor"}:
                self._create_blocker(event)
            elif method == "notify":
                self._event("notification", str(event.get("message") or "Pi 通知"))
            return
        if event_type == "tool_execution_start":
            tool_name = str(event.get("toolName") or "tool")
            self._event("tool", f"正在执行 {tool_name}")
            return
        if event_type == "message_end":
            text = _assistant_text(event.get("message") or {})
            if text:
                self.final_text = text
            return
        if event_type == "extension_error":
            self.last_error = str(event.get("error") or "Pi 扩展执行失败")
            self._event("warning", self.last_error)
            return
        if event_type == "agent_settled":
            self._complete()

    def _create_blocker(self, event: dict) -> None:
        db = SessionLocal()
        try:
            item = db.get(WorkItem, self.item_id)
            if item is None:
                return
            blocker = Blocker(
                id=new_id(),
                work_item_id=self.item_id,
                run_id=self.run_id,
                request_id=str(event.get("id")),
                method=str(event.get("method")),
                title=str(event.get("title") or "需要你的处理"),
                message=str(event.get("message") or "") or None,
                options=json.dumps(event.get("options") or [], ensure_ascii=False),
            )
            db.add(blocker)
            item.status = "blocked"
            add_event(db, item.id, "blocked", blocker.title, {"blocker_id": blocker.id})
            db.commit()
            _notify(f"任务《{item.title}》已阻塞：{blocker.title}")
        finally:
            db.close()

    def _event(self, kind: str, message: str) -> None:
        db = SessionLocal()
        try:
            add_event(db, self.item_id, kind, message)
            db.commit()
        finally:
            db.close()

    def _complete(self) -> None:
        if self.settled:
            return
        self.settled = True
        db = SessionLocal()
        try:
            item = db.get(WorkItem, self.item_id)
            run = db.get(ExecutionRun, self.run_id)
            if item is None or run is None:
                return
            if not _is_current_runtime(self.item_id, self):
                run.status = "interrupted"
                run.error = "同一任务已有新的 Pi 会话"
                run.ended_at = now()
                db.commit()
                return
            pending = (
                db.query(Blocker)
                .filter(Blocker.run_id == self.run_id, Blocker.status == "pending")
                .first()
            )
            if pending:
                item.status = "blocked"
                db.commit()
                return
            stat, changed_files, diff = collect_review(self.project.repo_path)
            final_text = self.final_text or "Pi 已完成执行，请检查变更。"
            run.status = "success"
            run.final_text = final_text
            run.ended_at = now()
            item.status = "review"
            item.result_summary = final_text
            item.diff_summary = stat
            item.changed_files = changed_files
            item.next_prompt = None
            item.error = None
            db.add(
                Review(
                    id=new_id(),
                    work_item_id=item.id,
                    run_id=run.id,
                    status="pending",
                    summary=final_text,
                    diff_text=diff,
                )
            )
            add_event(db, item.id, "review_ready", "Pi 执行完成，等待你的复核")
            db.commit()
            _notify(f"任务《{item.title}》已完成执行，等待复核")
        finally:
            db.close()
            if self.process and self.process.poll() is None:
                self.process.terminate()

    def _fail(self, error: str) -> None:
        self.settled = True
        db = SessionLocal()
        try:
            item = db.get(WorkItem, self.item_id)
            run = db.get(ExecutionRun, self.run_id)
            if item and _is_current_runtime(self.item_id, self):
                item.status = "failed"
                item.error = error[:12000]
                add_event(db, item.id, "failed", "Pi 执行失败", {"error": error[:2000]})
            if run:
                run.status = "failed"
                run.error = error[:12000]
                run.ended_at = now()
            db.commit()
        finally:
            db.close()


def _first_option(raw_options: str | None) -> str:
    if not raw_options:
        return "允许"
    try:
        options = json.loads(raw_options)
    except json.JSONDecodeError:
        return "允许"
    return str(options[0]) if options else "允许"


_runtime_lock = threading.Lock()
_runtimes: dict[str, PiRuntime] = {}


def _is_current_runtime(item_id: str, runtime: PiRuntime) -> bool:
    with _runtime_lock:
        return _runtimes.get(item_id) is runtime


def _remove_runtime(item_id: str, runtime: PiRuntime | None = None) -> None:
    with _runtime_lock:
        if runtime is None or _runtimes.get(item_id) is runtime:
            _runtimes.pop(item_id, None)


def start_work_item(item_id: str) -> None:
    db = SessionLocal()
    runtime: PiRuntime | None = None
    try:
        item = db.get(WorkItem, item_id)
        if item is None or item.status != "queued":
            return
        with _runtime_lock:
            existing_runtime = _runtimes.get(item.id)
        if existing_runtime:
            item.status = "running"
            add_event(db, item.id, "resumed", "检测到现有 Pi 会话，取消重复调度")
            db.commit()
            return
        project = db.get(Project, item.project_id)
        if project is None or not Path(project.repo_path).is_dir():
            item.status = "failed"
            item.error = "项目目录不存在"
            db.commit()
            return
        session_id = item.session_id or uuid4().hex
        item.session_id = session_id
        prompt = build_task_prompt(item, project)
        run = ExecutionRun(id=new_id(), work_item_id=item.id, session_id=session_id, prompt=prompt)
        db.add(run)
        item.status = "running"
        item.error = None
        add_event(db, item.id, "started", "Pi 已领取任务并开始执行", {"run_id": run.id})
        db.commit()
        runtime = PiRuntime(item.id, run.id, project, session_id, prompt)
        with _runtime_lock:
            _runtimes[item.id] = runtime
        runtime.start()
    except Exception as exc:
        logger.exception("Failed to start work item: {}", item_id)
        item = db.get(WorkItem, item_id)
        if item:
            item.status = "failed"
            item.error = str(exc)
            add_event(db, item.id, "failed", "无法启动 Pi", {"error": str(exc)})
            db.commit()
        _remove_runtime(item_id)
    finally:
        db.close()


def respond_to_blocker(blocker_id: str, approved: bool, value: str | None) -> None:
    db = SessionLocal()
    try:
        blocker = db.get(Blocker, blocker_id)
        if blocker is None or blocker.status != "pending":
            raise ValueError("阻塞项不存在或已处理")
        item = db.get(WorkItem, blocker.work_item_id)
        if item is None:
            raise ValueError("任务不存在")
        with _runtime_lock:
            runtime = _runtimes.get(item.id)
        if runtime:
            runtime.respond(blocker, approved, value)
            item.status = "running"
        else:
            item.status = "queued"
            item.session_id = uuid4().hex
            decision = value or ("用户已允许该操作" if approved else "用户拒绝了该操作")
            item.next_prompt = f"服务重启后恢复阻塞任务。此前请求：{blocker.title}。用户处理结果：{decision}。"
        blocker.status = "approved" if approved else "rejected"
        blocker.response = value
        blocker.resolved_at = now()
        add_event(db, item.id, "blocker_resolved", "阻塞已处理，任务继续执行", {"approved": approved})
        db.commit()
    finally:
        db.close()


def reload_pi_resources(item_id: str) -> None:
    db = SessionLocal()
    try:
        item = db.get(WorkItem, item_id)
        if item is None:
            raise ValueError("任务不存在")
        if item.status != "running":
            raise ValueError("只有执行中的任务可以重新加载配置")
        with _runtime_lock:
            runtime = _runtimes.get(item.id)
        if runtime is None:
            raise RuntimeError("Pi 会话当前不在线")
        runtime.reload_resources()
        add_event(db, item.id, "pi_reloaded", "已请求 Pi 重新加载扩展和配置")
        db.commit()
    finally:
        db.close()


def restart_pi_runtime(item_id: str) -> None:
    db = SessionLocal()
    old_runtime: PiRuntime | None = None
    new_runtime: PiRuntime | None = None
    try:
        item = db.get(WorkItem, item_id)
        if item is None:
            raise ValueError("任务不存在")
        if item.status not in {"running", "blocked"}:
            raise ValueError("只有执行中或阻塞中的任务可以重启 Pi")
        with _runtime_lock:
            old_runtime = _runtimes.get(item.id)
            if old_runtime and getattr(old_runtime, "restarting", False):
                raise RuntimeError("Pi 正在重启")
            if old_runtime:
                old_runtime.restarting = True
        if old_runtime is None:
            raise RuntimeError("Pi 会话当前不在线")

        project = db.get(Project, item.project_id)
        if project is None or not Path(project.repo_path).is_dir():
            raise ValueError("项目目录不存在")
        session_id = item.session_id or old_runtime.session_id
        item.session_id = session_id
        old_runtime.stop_for_restart()

        old_run = db.get(ExecutionRun, old_runtime.run_id)
        if old_run and old_run.status == "running":
            old_run.status = "interrupted"
            old_run.error = "用户安全重启 Pi"
            old_run.ended_at = now()
        pending_blockers = (
            db.query(Blocker)
            .filter(Blocker.run_id == old_runtime.run_id, Blocker.status == "pending")
            .all()
        )
        for blocker in pending_blockers:
            blocker.status = "cancelled"
            blocker.response = "Pi 已安全重启"
            blocker.resolved_at = now()

        item.status = "running"
        item.error = None
        item.next_prompt = "Pi 已安全重启。请检查当前工作区和会话上下文，继续完成任务，并重新验证可能中断的操作。"
        prompt = build_task_prompt(item, project)
        item.next_prompt = None
        run = ExecutionRun(id=new_id(), work_item_id=item.id, session_id=session_id, prompt=prompt)
        db.add(run)
        add_event(db, item.id, "pi_restarted", "Pi 已安全重启并继续原会话", {"run_id": run.id})
        db.commit()

        new_runtime = PiRuntime(item.id, run.id, project, session_id, prompt)
        with _runtime_lock:
            if _runtimes.get(item.id) not in {None, old_runtime}:
                raise RuntimeError("任务已有新的 Pi 会话")
            _runtimes[item.id] = new_runtime
        new_runtime.start()
    except Exception as exc:
        logger.exception("Failed to restart Pi runtime: {}", item_id)
        if new_runtime is not None:
            _remove_runtime(item_id, new_runtime)
            failed_run = db.get(ExecutionRun, new_runtime.run_id)
            if failed_run and failed_run.status == "running":
                failed_run.status = "failed"
                failed_run.error = str(exc)
                failed_run.ended_at = now()
        elif old_runtime is not None:
            _remove_runtime(item_id, old_runtime)
        item = db.get(WorkItem, item_id)
        if item and old_runtime is not None:
            item.status = "failed"
            item.error = str(exc)
            add_event(db, item.id, "failed", "Pi 安全重启失败", {"error": str(exc)})
            db.commit()
        raise
    finally:
        db.close()


def retry_failed_item(item_id: str) -> None:
    db = SessionLocal()
    try:
        item = db.get(WorkItem, item_id)
        if item is None or item.status not in {"failed", "sync_failed"}:
            raise ValueError("任务当前不能重试")
        item.status = "queued"
        item.error = None
        add_event(db, item.id, "retried", "任务已重新加入队列")
        db.commit()
    finally:
        db.close()


class WorkbenchScheduler:
    def __init__(self) -> None:
        self.running = False
        self.thread: threading.Thread | None = None
        self.stop_event = threading.Event()

    def start(self) -> None:
        if self.running or not get_settings().workbench.enabled:
            return
        self._recover()
        self.running = True
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._loop, name="workbench-scheduler", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.running = False
        self.stop_event.set()
        with _runtime_lock:
            runtimes = list(_runtimes.values())
        for runtime in runtimes:
            runtime.shutdown()
        if self.thread:
            self.thread.join(timeout=3)
        self.thread = None

    def _recover(self) -> None:
        db = SessionLocal()
        try:
            for run in db.query(ExecutionRun).filter(ExecutionRun.status == "running").all():
                run.status = "interrupted"
                run.error = "工作台服务重启"
                run.ended_at = now()
            for item in db.query(WorkItem).filter(WorkItem.status == "running").all():
                item.status = "queued"
                item.next_prompt = "工作台服务曾重启，请检查当前工作区后继续任务。"
            db.commit()
        finally:
            db.close()

    def _loop(self) -> None:
        delay = max(0.5, get_settings().workbench.poll_seconds)
        while self.running:
            try:
                self._dispatch()
            except Exception:
                logger.exception("Workbench scheduler failed")
            if self.stop_event.wait(delay):
                break

    def _dispatch(self) -> None:
        db = SessionLocal()
        try:
            active_projects = {
                project_id
                for (project_id,) in db.query(WorkItem.project_id)
                .filter(WorkItem.status.in_(ACTIVE_PROJECT_STATUSES))
                .distinct()
                .all()
            }
            candidates = (
                db.query(WorkItem)
                .filter(WorkItem.status == "queued")
                .order_by(desc(WorkItem.priority), WorkItem.created_at)
                .all()
            )
            selected: list[str] = []
            for item in candidates:
                if item.project_id in active_projects:
                    continue
                active_projects.add(item.project_id)
                selected.append(item.id)
        finally:
            db.close()
        for item_id in selected:
            start_work_item(item_id)


def _notify(message: str) -> None:
    settings = get_settings()
    delivered = False
    try:
        if settings.telegram.enabled and settings.telegram.bot_token and settings.telegram.allowed_chat_ids:
            from providers.telegram_push import push_telegram_message

            delivered = push_telegram_message(settings.telegram.allowed_chat_ids[0], message)
        elif settings.wechat.enabled and settings.wechat.whitelist:
            from providers.wechaty_provider import push_message

            delivered = push_message(settings.wechat.whitelist[0], message)
    except Exception:
        logger.exception("Workbench notification failed")
    if not delivered:
        _notify_macos(message)


def _notify_macos(message: str) -> bool:
    script = 'on run argv\ndisplay notification (item 1 of argv) with title "Pi Agent 工作台"\nend run'
    try:
        subprocess.run(["osascript", "-e", script, "--", message], check=True, capture_output=True, text=True, timeout=5)
        return True
    except Exception:
        logger.exception("macOS notification failed")
        return False


scheduler = WorkbenchScheduler()
