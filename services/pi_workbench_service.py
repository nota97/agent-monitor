from __future__ import annotations

import json
import os
import re
import signal
import shutil
import subprocess
import threading
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from sqlalchemy import desc, update

from database.session import SessionLocal
from logger import logger
from models.workbench import Blocker, ExecutionRun, Project, Review, WorkItem
from services.codex_scout_service import run_codex_escalation as run_codex_escalation_diagnosis
from services.workbench_service import ACTIVE_PROJECT_STATUSES, add_event, build_task_prompt, new_id
from settings import BASE_DIR, get_settings


MAX_REVIEW_REPOS = 16
MAX_WORK_FILES = 100
_WORK_ITEM_ID = re.compile(r"RM-(\d+)", re.IGNORECASE)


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


def _review_repositories(project_path: str) -> list[Path]:
    root = Path(project_path)
    candidates = [root, root / "backend", root / "frontend", root / "project" / "backend", root / "project" / "frontend"]
    repositories: set[Path] = set()
    for candidate in candidates:
        if not candidate.is_dir():
            continue
        for current, directories, _ in os.walk(candidate):
            path = Path(current)
            depth = len(path.relative_to(candidate).parts)
            if (path / ".git").exists():
                repositories.add(path.resolve())
                directories[:] = []
                continue
            if depth >= 3:
                directories[:] = []
            else:
                directories[:] = [name for name in directories if name not in {".git", "node_modules", "work", "target"}]
    return sorted(repositories, key=lambda path: str(path))[:MAX_REVIEW_REPOS]


def _repo_label(project_path: str, repo_path: Path) -> str:
    try:
        return str(repo_path.relative_to(Path(project_path))) or "."
    except ValueError:
        return str(repo_path)


def _status_files(status: str, label: str) -> list[str]:
    return [f"[{label}] {line[3:] if len(line) > 3 else line}" for line in status.splitlines() if line.strip()]


def capture_review_baseline(project_path: str) -> dict:
    repositories = []
    for repo in _review_repositories(project_path):
        label = _repo_label(project_path, repo)
        repositories.append(
            {
                "path": label,
                "head": _git_output(str(repo), ["rev-parse", "HEAD"], 200),
                "status": _git_output(str(repo), ["status", "--short", "--untracked-files=normal"], 12000),
            }
        )
    return {"captured_at": now().isoformat(), "repositories": repositories}


def _work_package_files(project_path: str, item: WorkItem, started_at: datetime) -> list[str]:
    work_root = Path(project_path) / "work"
    if not work_root.is_dir():
        return []
    identifiers = {str(item.external_id)} if item.external_id else set()
    identifiers.update(_WORK_ITEM_ID.findall(f"{item.title}\n{item.description}"))
    packages = [path for identifier in identifiers for path in work_root.glob(f"RM-{identifier}-*") if path.is_dir()]
    changed = []
    for package in sorted(set(packages)):
        for current, directories, filenames in os.walk(package):
            directories[:] = [name for name in directories if name not in {"node_modules", ".git"}]
            for filename in filenames:
                path = Path(current) / filename
                try:
                    if path.stat().st_mtime >= started_at.timestamp():
                        changed.append(f"[work] {path.relative_to(project_path)}")
                except OSError:
                    continue
                if len(changed) >= MAX_WORK_FILES:
                    return changed
    return changed


def collect_review(
    project_path: str,
    baseline: dict | None = None,
    item: WorkItem | None = None,
    started_at: datetime | None = None,
) -> tuple[str, str, str]:
    repositories = _review_repositories(project_path)
    if not repositories:
        note = "项目下未发现 Git 仓库；本任务只可复核 Agent 报告与工作包文件名。"
        return note, "", note
    baseline_by_path = {entry["path"]: entry for entry in (baseline or {}).get("repositories", [])}
    summaries, diffs, changed_files = [], [], []
    for repo in repositories:
        label = _repo_label(project_path, repo)
        status = _git_output(str(repo), ["status", "--short", "--untracked-files=normal"], 12000)
        stat = _git_output(str(repo), ["diff", "HEAD", "--stat", "--"], 12000)
        diff = _git_output(str(repo), ["diff", "HEAD", "--no-color", "--"])
        baseline_status = baseline_by_path.get(label, {}).get("status", "")
        baseline_note = "基线干净" if not baseline_status else f"启动前已有 {len(baseline_status.splitlines())} 项未提交改动，需人工区分"
        if status or stat:
            summaries.append(f"[{label}] {baseline_note}\n{stat or '仅包含未跟踪文件'}")
            diffs.append(f"# {label}\n{diff or '仅包含未跟踪文件，未复制其内容。'}")
            changed_files.extend(_status_files(status, label))
    if item and started_at:
        work_files = _work_package_files(project_path, item, started_at)
        if work_files:
            changed_files.extend(work_files)
            summaries.append(f"工作包：本轮改动 {len(work_files)} 个文件（仅记录文件名，未复制内容）")
    return (
        "\n\n".join(summaries) or "没有检测到 Git 或工作包改动",
        "\n".join(changed_files),
        "\n\n".join(diffs) or "没有已跟踪文件差异",
    )


def _record_review_baseline(db, item: WorkItem, project: Project) -> dict:
    baseline = capture_review_baseline(project.repo_path)
    count = len(baseline["repositories"])
    add_event(db, item.id, "review_baseline", f"已记录 {count} 个嵌套 Git 仓库的执行前基线", baseline)
    return baseline


def _claim_queued_work_item(db, item_id: str) -> bool:
    return db.execute(
        update(WorkItem)
        .where(WorkItem.id == item_id, WorkItem.status == "queued")
        .values(status="running", error=None)
    ).rowcount == 1


def _knowledge_capture_prompt(item: WorkItem, project: Project, review: Review | None) -> str:
    files = (item.changed_files or "暂无改动文件记录")[:3000]
    summary = (item.result_summary or "暂无完成报告")[:6000]
    notes = (review.resolution_notes if review else "") or "用户已复核通过"
    source = f"Redmine #{item.external_id}" if item.external_id else "本地任务"
    return f"""/沉淀

这是一个已通过人工复核的工作台任务。请根据当前会话中本轮开发过程，以及以下复核信息，严格按沉淀流程筛选并写入有长期价值的结论；无值得沉淀内容时明确跳过。不要修改项目代码、Redmine 或知识库的 wiki。

若新增 raw 素材，文件开头必须写：`来源：工作台任务 {item.id}`；若有 Redmine 工单，同时写 `{source}`。raw 只能新增，不能修改或删除已有素材。

项目：{project.name}
任务来源：{source}
任务标题：{item.title}
任务说明：{item.description[:4000]}
Agent 完成报告：
{summary}

用户复核说明：{notes[:3000]}
代码变更摘要：{(item.diff_summary or "暂无")[:3000]}
改动文件：
{files}
"""


def capture_knowledge(item_id: str) -> None:
    """Resume the completed Pi session to run the knowledge-capture skill."""
    db = SessionLocal()
    try:
        item = db.get(WorkItem, item_id)
        if item is None or item.status != "done" or not item.session_id:
            return
        project = db.get(Project, item.project_id)
        if project is None or not Path(project.repo_path).is_dir():
            add_event(db, item.id, "knowledge_capture_failed", "未能触发沉淀：项目目录不存在")
            db.commit()
            return
        review = db.query(Review).filter(Review.work_item_id == item.id).order_by(desc(Review.created_at)).first()
        prompt = _knowledge_capture_prompt(item, project, review)
        repo_path = project.repo_path
        session_id = item.session_id
        add_event(db, item.id, "knowledge_capture_started", "已触发 /沉淀，正在整理本轮开发结论")
        db.commit()
    finally:
        db.close()

    try:
        result = subprocess.run(
            [_pi_executable(), "--print", "--session-id", session_id, "--approve", prompt],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
        output = (result.stdout or result.stderr or "").strip().replace("\n", " ")[:500]
        message = "沉淀命令已执行完成" if result.returncode == 0 else f"沉淀命令执行失败：{output or result.returncode}"
        kind = "knowledge_capture_done" if result.returncode == 0 else "knowledge_capture_failed"
    except (OSError, subprocess.TimeoutExpired) as exc:
        kind = "knowledge_capture_failed"
        message = f"沉淀命令执行失败：{exc}"

    db = SessionLocal()
    try:
        item = db.get(WorkItem, item_id)
        if item is not None:
            add_event(db, item.id, kind, message)
            db.commit()
    finally:
        db.close()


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
        self.review_baseline: dict | None = None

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
            _notify(_blocker_notification(item, blocker), telegram=True)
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
            stat, changed_files, diff = collect_review(
                self.project.repo_path,
                self.review_baseline,
                item,
                run.started_at,
            )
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


def _blocker_notification(item: WorkItem, blocker: Blocker) -> str:
    lines = [f"任务《{item.title}》已阻塞：{blocker.title}"]
    if blocker.message:
        lines.extend(["", "具体内容：", blocker.message])
    lines.extend(
        [
            "",
            "Telegram 处理：",
            f"/block {blocker.id} allow",
            f"/block {blocker.id} reject <原因>",
        ]
    )
    return "\n".join(lines)


_runtime_lock = threading.Lock()
_runtimes: dict[str, PiRuntime] = {}


def _is_current_runtime(item_id: str, runtime: PiRuntime) -> bool:
    with _runtime_lock:
        return _runtimes.get(item_id) is runtime


def _remove_runtime(item_id: str, runtime: PiRuntime | None = None) -> None:
    with _runtime_lock:
        if runtime is None or _runtimes.get(item_id) is runtime:
            _runtimes.pop(item_id, None)


def _codex_failure_context(db, item: WorkItem) -> str:
    reviews = (
        db.query(Review)
        .filter(Review.work_item_id == item.id, Review.status == "rejected")
        .order_by(Review.created_at)
        .all()
    )
    sections = [
        f"当前工作区改动摘要：{(item.diff_summary or '暂无')[:3000]}",
        f"当前改动文件：{(item.changed_files or '暂无')[:3000]}",
    ]
    for index, review in enumerate(reviews[-3:], start=max(1, len(reviews) - 2)):
        sections.append(
            "\n".join(
                [
                    f"第 {index} 次 Pi 执行摘要：{(review.summary or '暂无')[:4000]}",
                    f"第 {index} 次人工复核反馈：{(review.feedback or '暂无')[:4000]}",
                ]
            )
        )
    return "\n\n".join(sections)


def schedule_codex_escalation(item_id: str) -> None:
    thread = threading.Thread(target=_run_codex_escalation, args=(item_id,), name=f"codex-escalation-{item_id}", daemon=True)
    thread.start()


def _run_codex_escalation(item_id: str) -> None:
    db = SessionLocal()
    try:
        item = db.get(WorkItem, item_id)
        if item is None or item.status != "running":
            return
        project = db.get(Project, item.project_id)
        if project is None or not Path(project.repo_path).is_dir():
            item.status = "queued"
            item.error = None
            add_event(db, item.id, "codex_escalation_failed", "Codex 协助诊断跳过：项目目录不存在")
            db.commit()
            return
        context = _codex_failure_context(db, item)
    finally:
        db.close()

    result = run_codex_escalation_diagnosis(item, project, context)
    db = SessionLocal()
    try:
        item = db.get(WorkItem, item_id)
        if item is None or item.status != "running":
            return
        feedback = item.next_prompt or "请根据复核反馈继续修复。"
        if result is None:
            suffix = "Codex 协助诊断已禁用，本轮按原复核反馈继续。"
            add_event(db, item.id, "codex_escalation_failed", suffix)
        elif result.error:
            suffix = f"{result.error}\n请按原复核反馈继续，不要等待 Codex。"
            add_event(db, item.id, "codex_escalation_failed", result.error)
        else:
            suffix = (
                "Codex 协助诊断结论（只读证据，Pi 仍是唯一写入者）：\n"
                f"{result.summary}\n"
                f"诊断文件：{result.artifact_path}"
            )
            add_event(
                db,
                item.id,
                "codex_escalation_ready",
                "Codex 协助诊断完成，Pi 将携带结论继续修复",
                {"artifact_path": str(result.artifact_path) if result.artifact_path else None},
            )
        item.status = "queued"
        item.next_prompt = f"{feedback}\n\n{suffix}"
        item.error = None
        db.commit()
    except Exception:
        logger.exception("Codex escalation handoff failed: {}", item_id)
    finally:
        db.close()


def start_work_item(item_id: str) -> None:
    db = SessionLocal()
    runtime: PiRuntime | None = None
    try:
        item = db.get(WorkItem, item_id)
        if item is None:
            return
        with _runtime_lock:
            existing_runtime = _runtimes.get(item.id)
        if existing_runtime:
            return
        if not _claim_queued_work_item(db, item_id):
            return
        db.commit()
        item = db.get(WorkItem, item_id)
        if item is None:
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
        started_at = now()
        run = ExecutionRun(id=new_id(), work_item_id=item.id, session_id=session_id, prompt=prompt, started_at=started_at)
        db.add(run)
        baseline = _record_review_baseline(db, item, project)
        add_event(db, item.id, "started", "Pi 已领取任务并开始执行", {"run_id": run.id})
        db.commit()
        runtime = PiRuntime(item.id, run.id, project, session_id, prompt)
        runtime.review_baseline = baseline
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
        run = ExecutionRun(id=new_id(), work_item_id=item.id, session_id=session_id, prompt=prompt, started_at=now())
        db.add(run)
        baseline = _record_review_baseline(db, item, project)
        add_event(db, item.id, "pi_restarted", "Pi 已安全重启并继续原会话", {"run_id": run.id})
        db.commit()

        new_runtime = PiRuntime(item.id, run.id, project, session_id, prompt)
        new_runtime.review_baseline = baseline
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
        if item is None or item.status != "failed":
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
            active_items = db.query(WorkItem).filter(WorkItem.status.in_(ACTIVE_PROJECT_STATUSES)).all()
            candidates = (
                db.query(WorkItem)
                .filter(WorkItem.status == "queued")
                .order_by(desc(WorkItem.priority), WorkItem.created_at)
                .all()
            )
            selected: list[str] = []
            for item in candidates:
                if _has_module_conflict(item, active_items):
                    continue
                active_items.append(item)
                selected.append(item.id)
        finally:
            db.close()
        for item_id in selected:
            start_work_item(item_id)


def _has_module_conflict(candidate: WorkItem, active_items: list[WorkItem]) -> bool:
    for active in active_items:
        if active.project_id != candidate.project_id:
            continue
        if active.module_key is None or candidate.module_key is None or active.module_key == candidate.module_key:
            return True
    return False


def _notify(message: str, telegram: bool = False) -> None:
    settings = get_settings()
    delivered = False
    if telegram and settings.telegram.enabled and settings.telegram.allowed_chat_ids:
        try:
            from providers.telegram_push import push_telegram_message

            delivered = push_telegram_message(settings.telegram.allowed_chat_ids[0], message)
        except Exception:
            logger.exception("Telegram notification failed")
    if not delivered and settings.wechat.enabled and settings.wechat.whitelist:
        try:
            from providers.wechaty_provider import push_message

            delivered = push_message(settings.wechat.whitelist[0], message)
        except Exception:
            logger.exception("Wechat notification failed")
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
