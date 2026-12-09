from __future__ import annotations

import json
import os
import re
import signal
import shutil
import subprocess
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

from sqlalchemy import desc
from sqlalchemy.exc import OperationalError

from contracts import CONTRACT, CONTRACT_PATH
from database.session import SessionLocal
from services.agent_workbench_service import claim_queued_work_item as _claim_queued_work_item
from services.task_result_service import RESULT_FILE, record_task_result, task_result_summary
from logger import logger
from models.workbench import Blocker, ExecutionRun, Project, Review, TaskEvent, WorkItem
from services.codex_scout_service import run_review_escalation as run_codex_escalation_diagnosis
from services.fuyun_snapshot_service import SNAPSHOT_EVENT_KINDS, snapshot_diff
from services.fuyun_tooling_service import create_tooling_repair_task, parse_fuyun_failure
from services.fuyun_verification_service import record_race_requirements, record_verification
from services.knowledge_capture_service import CAPTURE_RESULT_PREFIX, raw_material_paths, verify_capture_result
from services.timing_service import delivery_call, delivery_files_state, tool_outcome
from services.workbench_service import add_event, backfill_acceptance_matrix, build_task_prompt, ensure_work_package, execution_escalation, finish_git_delivery, new_id, pending_git_delivery, prepare_acceptance_matrix, proposed_work_package_path, work_item_executor, work_package_path
from settings import BASE_DIR, get_settings
from services.workbench_service import latest_review_escalation_context, pending_review_diagnosis
from services.runner_identity import RUNNER_ID, api_process, in_runner_process
from services.runner_ipc import enqueue_runner_command, has_pending_runner_command
from services.work_item_state import release_work_item_lease, transition_work_item


MAX_REVIEW_REPOS = 16
MAX_WORK_FILES = 100
_CONTRACT_ENV = CONTRACT["env"]
_WORK_DIR = CONTRACT["work_package"]["root_dir"]
_RM_PREFIX = CONTRACT["work_package"]["redmine_prefix"]
_REPORT_FILE = CONTRACT["work_package"]["report_file"]
_WORK_ITEM_ID = re.compile(re.escape(_RM_PREFIX) + r"(\d+)", re.IGNORECASE)
_GATEWAY_FAILURE_MARKERS = (
    "connection error",
    "gateway",
    "econn",
    "network error",
    "fetch failed",
    "connection timed out",
    "request timed out",
    "gateway timeout",
    "502",
    "503",
    "504",
    "429",
    "overloaded",
)
_WORKBENCH_MODE_CHANGE_NOTIFICATION = CONTRACT["notifications"]["mode_change"]


def now() -> datetime:
    return datetime.now().astimezone()


def _pi_executable() -> str:
    configured = get_settings().workbench.pi_bin
    if Path(configured).expanduser().exists():
        return str(Path(configured).expanduser())
    # `~/.local/bin/pi` 注入内部网关 CA；工作台的 Node 目录在 PATH 前面时，
    # 不能让同名的真实 CLI 绕过这个包装脚本。
    if configured == "pi":
        wrapper = Path.home() / ".local" / "bin" / "pi"
        if wrapper.is_file():
            return str(wrapper)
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


def _latest_pi_report(session_id: str, sessions_root: Path | None = None) -> str:
    root = sessions_root or Path.home() / ".pi" / "agent" / "sessions"
    suffix = f"_{session_id}.jsonl"
    candidates = [path for path in root.glob("*/*.jsonl") if path.name.endswith(suffix)]
    if not candidates:
        raise ValueError("未找到当前 Pi session 的本地记录")
    session_path = max(candidates, key=lambda path: path.stat().st_mtime_ns)
    parents: dict[str, str | None] = {}
    reports: dict[str, str] = {}
    leaf_id: str | None = None
    matched_session = False
    try:
        with session_path.open(encoding="utf-8") as session_file:
            for line in session_file:
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if entry.get("type") == "session":
                    matched_session = entry.get("id") == session_id
                    continue
                entry_id = entry.get("id")
                if not isinstance(entry_id, str):
                    continue
                parent_id = entry.get("parentId")
                parents[entry_id] = parent_id if isinstance(parent_id, str) else None
                leaf_id = entry_id
                message = entry.get("message")
                if (
                    entry.get("type") == "message"
                    and isinstance(message, dict)
                    and message.get("stopReason") == "stop"
                ):
                    text = _assistant_text(message)
                    if text:
                        reports[entry_id] = text
    except OSError as exc:
        raise ValueError(f"读取 Pi session 失败：{exc}") from exc
    if not matched_session:
        raise ValueError("Pi session 记录与当前任务不匹配")
    while leaf_id:
        if leaf_id in reports:
            return reports[leaf_id]
        leaf_id = parents.get(leaf_id)
    raise ValueError("当前 Pi session 还没有新的完整 Agent 报告")


def _message_error(message: dict) -> str:
    """Extract provider failures from Pi's assistant message_end event."""
    if message.get("role") != "assistant" or message.get("stopReason") != "error":
        return ""
    return str(message.get("errorMessage") or "").strip()


def _gateway_warning(errors: list[str]) -> str:
    if not errors:
        return ""
    count = len(errors)
    detail = errors[-1].replace("\n", " ")[:500]
    return f"本轮曾发生 {count} 次 Pi 网关连接失败，后续已继续执行；最近一次：{detail}"


def _git_read_environment() -> dict[str, str]:
    environment = os.environ.copy()
    environment["GIT_OPTIONAL_LOCKS"] = "0"
    return environment


def _pi_environment() -> dict[str, str]:
    environment = _git_read_environment()
    if not environment.get("NODE_EXTRA_CA_CERTS"):
        ca_path = Path.home() / ".config" / "opencode" / "bifrost-ca.crt"
        if ca_path.is_file():
            environment["NODE_EXTRA_CA_CERTS"] = str(ca_path)
    return environment


def _git_output(repo_path: str, args: list[str], limit: int = 60000) -> str:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            env=_git_read_environment(),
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


def _untracked_files(repo: Path) -> list[str] | None:
    try:
        result = subprocess.run(
            ["git", "ls-files", "-z", "--others", "--exclude-standard"],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            env=_git_read_environment(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("读取未跟踪文件失败 [%s]: %s", repo, exc)
        return None
    if result.returncode != 0:
        logger.warning("读取未跟踪文件失败 [%s]: %s", repo, (result.stderr or result.stdout).strip())
        return None
    return [path for path in result.stdout.split("\0") if path]


def _reviewer_contract(text: str) -> dict | None:
    spec = CONTRACT["reviewer_result"]
    matches = [line[len(spec["marker"]):] for line in text.splitlines() if line.startswith(spec["marker"])]
    if not matches:
        return None
    try:
        payload = json.loads(matches[-1])
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or payload.get("version") != spec["version"]:
        return None
    outcome = payload.get("outcome")
    fields = payload.get("fields")
    if outcome not in spec["outcomes"] or not isinstance(fields, dict):
        return None
    normalized = {}
    for name, rule in spec["fields"].items():
        value = fields.get(name)
        if value is None:
            normalized[name] = None
            continue
        if not isinstance(value, str):
            return None
        allowed = rule["values"]
        if allowed is not None and value not in allowed:
            return None
        normalized[name] = value.strip() if name == "blockers" else value
    valid = all(normalized.get(name) is not None for name in spec["required_fields"])
    valid = valid and normalized.get(spec["completion_field"]) == spec["completion_value"]
    if payload.get("valid") is not valid:
        return None
    return {"outcome": outcome, **normalized, "valid": valid}


def capture_review_baseline(project_path: str) -> dict:
    repositories = []
    for repo in _review_repositories(project_path):
        label = _repo_label(project_path, repo)
        repositories.append(
            {
                "path": label,
                "head": _git_output(str(repo), ["rev-parse", "HEAD"], 200),
                "status": _git_output(str(repo), ["status", "--short", "--untracked-files=normal"], 12000),
                "untracked_files": _untracked_files(repo),
            }
        )
    return {"captured_at": now().isoformat(), "repositories": repositories}


def _work_package_files(project_path: str, item: WorkItem, started_at: datetime) -> list[str]:
    work_root = Path(project_path) / _WORK_DIR
    if not work_root.is_dir():
        return []
    packages: list[Path] = []
    if item.work_package_path:
        package = Path(item.work_package_path).resolve()
        if package.is_dir() and package.is_relative_to(work_root.resolve()):
            packages.append(package)
    else:
        identifiers = {str(item.external_id)} if item.external_id else set()
        identifiers.update(_WORK_ITEM_ID.findall(f"{item.title}\n{item.description}"))
        packages.extend(path for identifier in identifiers for path in work_root.glob(f"{_RM_PREFIX}{identifier}-*") if path.is_dir())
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


def _work_package_strays(project_path: str, item: WorkItem) -> list[str]:
    if item.mode != "delivery" or not item.external_id:
        return []
    work_root = Path(project_path) / _WORK_DIR
    if not work_root.is_dir():
        return []
    issue_id = str(item.external_id)
    issue_pattern = re.compile(rf"(?<!\d){re.escape(issue_id)}(?!\d)")
    package_name = Path(item.work_package_path).name if item.work_package_path else ""
    legacy_prefix = f"{_RM_PREFIX}{issue_id}-"
    return sorted(
        str(path.relative_to(project_path))
        for path in work_root.iterdir()
        if issue_pattern.search(path.name)
        and not (path.is_dir() and (path.name == package_name if package_name else path.name.startswith(legacy_prefix)))
    )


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


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit]}\n[已截断：原文 {len(text)} 字符，仅保留前 {limit} 字符]"


# 沉淀复用原开发会话执行，开发过程/完成报告/diff 均已在会话上下文中，
# 只注入会话之外的新信息：复核结论、来源标注约定、Redmine 提醒（复用会话未挂 workbench-gate，Redmine 工具无门禁）。
def _knowledge_capture_prompt(item: WorkItem, project: Project, review: Review | None) -> str:
    knowledge_root = Path(get_settings().workbench.knowledge_base_path).expanduser().resolve()
    notes = _clip((review.resolution_notes if review else "") or "用户已复核通过", 3000)
    source = f"Redmine #{item.external_id}" if item.external_id else "本地任务"
    source_suffix = f"，并同时标注 `{source}`" if item.external_id else ""
    return f"""/沉淀

本任务已通过人工复核，复核说明：{notes}
本轮为工作台任务 {item.id}（{project.name}·{source}·{item.title}）；新增 raw 素材开头必须写 `来源：工作台任务 {item.id}`{source_suffix}。
按 chendian skill 流程筛选本轮会话中有长期价值的结论，无则明确跳过；不要更新 Redmine 状态或登记工时。
知识库位于 `{knowledge_root}`；先读 `{knowledge_root}/_design/wiki-compiler.md`、`{knowledge_root}/_design/knowledge-lifecycle.md` 的「沉淀入口」及素材模板，新增素材保存到该库 raw/ 下。
素材保留已验证结论、适用实例/环境/版本/入口、实际验证日期、关键证据、未验证边界。人工复核通过不等于运行验证；实测事实与推断分开，根因未定按现象记录。纠正旧知识时填写模板的纠正关系，收尾明确待编译生效。
证据使用稳定小节标题；关键日志、SQL结果或前后对比脱敏后随素材保存，工作包路径只作补充。只追加素材，保留既有 raw。
结束时单独输出一行（不包代码块），paths 使用 raw/ 下的知识库相对路径：
{CAPTURE_RESULT_PREFIX}{{"status":"written","paths":["raw/域/新素材.md"],"reason":"本轮长期价值"}}
无长期价值时输出 {CAPTURE_RESULT_PREFIX}{{"status":"skipped","paths":[],"reason":"具体跳过原因"}}。失败时说明失败，不输出成功结果。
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
        knowledge_root = Path(get_settings().workbench.knowledge_base_path).expanduser().resolve()
        before = raw_material_paths(knowledge_root)
        result = subprocess.run(
            [_pi_executable(), "--print", "--session-id", session_id, "--approve", prompt],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
            env=_pi_environment(),
        )
        stdout_text = (result.stdout or "").strip()
        if not stdout_text and result.returncode:
            raise ValueError(f"退出码 {result.returncode}：{(result.stderr or '').strip()[:500]}")
        capture_result = verify_capture_result(stdout_text, result.returncode, knowledge_root, before, item_id)
        if capture_result["status"] == "written":
            kind = "knowledge_capture_done"
            message = f"沉淀已核验：新增 {len(capture_result['paths'])} 篇素材，待编译生效（退出码 {result.returncode}）"
        else:
            kind = "knowledge_capture_skipped"
            message = f"本次跳过沉淀：{capture_result['reason']}"
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        kind = "knowledge_capture_failed"
        message = f"沉淀未确认完成：{exc}"
        capture_result = {"status": "failed"}

    db = SessionLocal()
    try:
        item = db.get(WorkItem, item_id)
        if item is not None:
            add_event(db, item.id, kind, message, capture_result)
            db.commit()
    finally:
        db.close()


class PiRuntime:
    def __init__(
        self,
        item_id: str,
        run_id: str,
        project: Project,
        session_id: str,
        prompt: str,
        work_mode: str = "change",
        work_package_path: str | None = None,
        work_package_candidate: str | None = None,
    ) -> None:
        self.item_id = item_id
        self.run_id = run_id
        self.project = project
        self.session_id = session_id
        self.prompt = prompt
        self.reviewer_enabled = True
        self.work_mode = work_mode
        self.work_package_path = work_package_path
        self.work_package_candidate = work_package_candidate
        self.process: subprocess.Popen[str] | None = None
        self.write_lock = threading.RLock()
        self.final_text = ""
        self.last_error = ""
        self.gateway_failures: list[str] = []
        self.last_message_error = ""
        self.settled = False
        self.result_repair_attempts = 0
        self.restarting = False
        self.work_package_cleanup_requested = False
        self.review_baseline: dict | None = None
        self.reviewer_calls: set[str] = set()
        self.reviewer_revisions: dict[str, int] = {}
        self.tool_timings: dict[str, dict] = {}
        self.delivery_states: dict[str, tuple] = {}
        self.execution_profile: dict = {}
        self.profile_verified = False
        self.profile_timer: threading.Timer | None = None
        self.profile_thinking_level = "xhigh"
        self.pending_profile_prompts: list[dict] = []
        self.pending_diagnosis_event_id: int | None = None
        self.diagnosis_lock = threading.Lock()
        self.diagnosis_requests: dict[str, dict] = {}
        self.heartbeat_stop = threading.Event()
        self.heartbeat_thread: threading.Thread | None = None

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
        environment = _pi_environment()
        environment.update(
            {
                _CONTRACT_ENV["workbench_flag"]: "1",
                _CONTRACT_ENV["work_item_id"]: self.item_id,
                _CONTRACT_ENV["work_mode"]: self.work_mode,
                _CONTRACT_ENV["reviewer_enabled"]: "1" if self.reviewer_enabled else "0",
                _CONTRACT_ENV["project_root"]: self.project.repo_path,
                _CONTRACT_ENV["review_owner"]: "workbench",
                _CONTRACT_ENV["contract_path"]: str(CONTRACT_PATH),
                _CONTRACT_ENV["workbench_api"]: f"http://{get_settings().app.host}:{get_settings().app.port}",
                _CONTRACT_ENV["work_run_id"]: self.run_id,
                "GIT_OPTIONAL_LOCKS": "0",
            }
        )
        if self.work_package_path:
            environment[_CONTRACT_ENV["work_package"]] = self.work_package_path
        else:
            environment.pop(_CONTRACT_ENV["work_package"], None)
        if self.work_package_candidate:
            environment[_CONTRACT_ENV["work_package_candidate"]] = self.work_package_candidate
        else:
            environment.pop(_CONTRACT_ENV["work_package_candidate"], None)
        self.process = subprocess.Popen(
            command,
            cwd=self.project.repo_path,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            start_new_session=True,
            env=environment,
        )
        if self.execution_profile:
            self.pending_profile_prompts.append({"id": "task-prompt", "type": "prompt", "message": self.prompt})
            self.profile_timer = threading.Timer(30, self._profile_failed, args=("Pi 模型配置回读超时，任务尚未发送",))
            self.profile_timer.daemon = True
            self.profile_timer.start()
        threading.Thread(target=self._read_stdout, name=f"pi-out-{self.item_id}", daemon=True).start()
        threading.Thread(target=self._read_stderr, name=f"pi-err-{self.item_id}", daemon=True).start()
        self.heartbeat_thread = threading.Thread(target=self._heartbeat_loop, name=f"pi-heartbeat-{self.item_id}", daemon=True)
        self.heartbeat_thread.start()
        if self.execution_profile:
            self.send({"id": "execution-profile-current", "type": "get_state"})
        else:
            self.send({"id": "task-prompt", "type": "prompt", "message": self.prompt})

    def send(self, payload: dict) -> None:
        if self.process is None or self.process.stdin is None or self.process.poll() is not None:
            raise RuntimeError("Pi 会话当前不在线")
        with self.write_lock:
            if self.execution_profile and not self.profile_verified and payload.get("type") == "prompt":
                self.pending_profile_prompts.append(payload)
                return
            request_id = payload.get("id")
            with self.diagnosis_lock:
                if request_id == "task-prompt" and self.pending_diagnosis_event_id is not None:
                    self.diagnosis_requests.setdefault(request_id, {
                        "diagnosis_event_id": self.pending_diagnosis_event_id, "message": payload["message"],
                    })
                request = self.diagnosis_requests.get(request_id)
                if request is not None:
                    timer = threading.Timer(30, self._diagnosis_timeout, args=(request_id,))
                    timer.daemon = True
                    request["timer"] = timer
                    timer.start()
            self.process.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self.process.stdin.flush()

    def _heartbeat_loop(self) -> None:
        interval = max(5.0, get_settings().workbench.runner_lease_seconds / 3)
        while not self.heartbeat_stop.wait(interval):
            try:
                self._heartbeat()
            except Exception:
                # 心跳线程不能因单次数据库或连接异常退出，否则任务会被调度器误判为租约过期。
                logger.exception("Pi lease heartbeat failed: {}", self.item_id)

    def _heartbeat(self) -> bool:
        if self.process is None or self.process.poll() is not None:
            return False
        for attempt in range(3):
            db = SessionLocal()
            try:
                item = db.get(WorkItem, self.item_id)
                run = db.get(ExecutionRun, self.run_id)
                if item is None or item.status not in {"running", "blocked"} or run is None or run.status != "running":
                    return False
                timestamp = now()
                lease_expires = timestamp + timedelta(seconds=get_settings().workbench.runner_lease_seconds)
                run.heartbeat_at = timestamp
                run.lease_expires_at = lease_expires
                item.heartbeat_at = timestamp
                item.lease_expires_at = lease_expires
                item.lease_owner = RUNNER_ID
                db.commit()
                return True
            except OperationalError as exc:
                db.rollback()
                if "locked" not in str(exc).lower() or attempt == 2:
                    logger.warning("Pi lease heartbeat could not update: {}", self.item_id)
                    return False
                time.sleep(0.2 * (attempt + 1))
            finally:
                db.close()
        return False

    def send_diagnosis(self, diagnosis_event_id: int, message: str) -> None:
        request_id = f"diagnosis-{uuid4().hex}"
        with self.diagnosis_lock:
            self.diagnosis_requests[request_id] = {"diagnosis_event_id": diagnosis_event_id, "message": message}
        try:
            self.send({"id": request_id, "type": "prompt", "message": message, "streamingBehavior": "steer"})
        except (RuntimeError, OSError):
            with self.diagnosis_lock:
                request = self.diagnosis_requests.pop(request_id, None)
                if request and request.get("timer"):
                    request["timer"].cancel()
            raise

    def _diagnosis_payload(self, request_id: str, request: dict) -> dict:
        return {"diagnosis_event_id": request["diagnosis_event_id"], "request_id": request_id,
                "session_id": self.session_id, "run_id": self.run_id}

    def _diagnosis_timeout(self, request_id: str) -> None:
        with self.diagnosis_lock:
            request = self.diagnosis_requests.get(request_id)
            if self.settled or request is None or request.get("accepted") or request.get("timer") is None:
                return
            request["timer"] = None
        self._event("codex_escalation_queued", "诊断投递回执超时，保留待投递，后续执行时重试",
                    self._diagnosis_payload(request_id, request))

    def _diagnosis_response(self, event: dict) -> None:
        request_id = event.get("id")
        with self.diagnosis_lock:
            request = self.diagnosis_requests.get(request_id)
            if request is None or request.get("accepted"):
                return
            if request.get("timer"):
                request["timer"].cancel()
                request["timer"] = None
            disposition = (event.get("data") or {}).get("disposition")
            accepted = event.get("success") is True and disposition != "handled"
            if accepted:
                request["accepted"] = True
            else:
                self.diagnosis_requests.pop(request_id)
        payload = self._diagnosis_payload(request_id, request)
        if accepted:
            self._event("codex_escalation_accepted", "Pi 已接收诊断，等待进入会话", {**payload, "disposition": disposition})
        else:
            self._event("codex_escalation_queued", "诊断未进入会话，保留待投递，后续执行时重试", {
                **payload, "error": event.get("error") or f"Pi prompt disposition={disposition}",
            })

    def _diagnosis_consumed(self, message: dict) -> None:
        if message.get("role") != "user":
            return
        content = message.get("content", "")
        text = content if isinstance(content, str) else "".join(p.get("text", "") for p in content if p.get("type") == "text")
        with self.diagnosis_lock:
            matches = [(key, request) for key, request in self.diagnosis_requests.items() if request["message"] == text]
            for key, request in matches:
                self.diagnosis_requests.pop(key)
                if request.get("timer"):
                    request["timer"].cancel()
        for key, request in matches:
            self._event("codex_escalation_delivered", "诊断已进入当前 Pi 会话", {
                **self._diagnosis_payload(key, request), "confirmed_by": "message_start",
            })

    def _profile_failed(self, error: str) -> None:
        if self.settled or self.profile_verified:
            return
        self.pending_profile_prompts.clear()
        self._fail(error)
        if self.process and self.process.poll() is None:
            self.process.terminate()

    def _profile_response(self, event: dict) -> None:
        if event.get("success") is not True:
            self._profile_failed("Pi 执行升级失败，任务尚未发送：" + str(event.get("error") or "配置命令失败"))
            return
        request_id = event["id"]
        data = event.get("data") or {}
        if request_id == "execution-profile-current":
            model = data.get("model") or {}
            if self.execution_profile.get("model") and (
                    model.get("id") != self.execution_profile["model"]
                    or model.get("provider") != self.execution_profile["provider"]):
                self.send({"id": "execution-profile-model", "type": "set_model",
                           "provider": self.execution_profile["provider"], "modelId": self.execution_profile["model"]})
                return
            # 首次升级只提高思考等级；保留会话已使用的更高档位。
            if data.get("thinkingLevel") in {"max", "ultra"}:
                self.profile_thinking_level = data["thinkingLevel"]
            self.execution_profile = {**self.execution_profile, "provider": model.get("provider"), "model": model.get("id")}
        if request_id in {"execution-profile-current", "execution-profile-model"}:
            self.send({"id": "execution-profile-thinking", "type": "set_thinking_level", "level": self.profile_thinking_level})
        elif request_id == "execution-profile-thinking":
            self.send({"id": "execution-profile-verified", "type": "get_state"})
        elif request_id == "execution-profile-verified":
            model = data.get("model") or {}
            if (not model.get("id") or model.get("id") != self.execution_profile.get("model")
                    or model.get("provider") != self.execution_profile.get("provider")
                    or data.get("thinkingLevel") != self.profile_thinking_level):
                self._profile_failed("Pi 执行升级未生效：实际模型或思考等级与目标不一致，任务尚未发送")
                return
            if self.profile_timer:
                self.profile_timer.cancel()
            self._event("execution_profile_verified", f"主执行已确认：{model['provider']}/{model['id']} / {data['thinkingLevel']}", {
                "run_id": self.run_id, "session_id": self.session_id, "level": self.execution_profile["level"],
                "provider": model["provider"], "model": model["id"], "thinking_level": data["thinkingLevel"],
            })
            with self.write_lock:
                self.profile_verified = True
                queued = self.pending_profile_prompts
                self.pending_profile_prompts = []
                for payload in queued:
                    self.send(payload)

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
        if self.profile_timer:
            self.profile_timer.cancel()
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
        self.heartbeat_stop.set()
        if self.profile_timer:
            self.profile_timer.cancel()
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
                transition_work_item(item, "queued", expected={"running"})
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
            with self.diagnosis_lock:
                for request in self.diagnosis_requests.values():
                    if request.get("timer"):
                        request["timer"].cancel()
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
        if event_type == "response" and str(event.get("id", "")).startswith("execution-profile-"):
            if not self.profile_verified and not self.settled:
                self._profile_response(event)
            return
        if event_type == "response":
            self._diagnosis_response(event)
            return
        if event_type == "message_start":
            self._diagnosis_consumed(event.get("message") or {})
            return
        if event_type == "extension_ui_request":
            method = str(event.get("method") or "")
            if method in {"select", "confirm", "input", "editor"}:
                self._create_blocker(event)
            elif method == "notify":
                message = str(event.get("message") or "Pi 通知")
                if message == _WORKBENCH_MODE_CHANGE_NOTIFICATION:
                    self._upgrade_to_change_mode()
                elif message.startswith("[Fuyun "):
                    match = re.match(r"^\[Fuyun ([^\]]+)\]\s*(.*)$", message)
                    if match:
                        label, detail = match.groups()
                        target = detail.split("；", 1)[0].split(maxsplit=1)[0] if detail.strip() else ""
                        audit = re.search(r"；审计：(.+)$", detail)
                        kinds = {
                            "写入完成": "fuyun_write_completed",
                            "写入待回读": "fuyun_write_pending",
                            "创建完成": "fuyun_create_completed",
                            "创建待回读": "fuyun_create_pending",
                            "回读通过": "fuyun_readback_completed",
                            "回读未通过": "fuyun_readback_failed",
                            "业务执行完成": "fuyun_execution_completed",
                            "业务执行待核查": "fuyun_execution_pending",
                        }
                        self._event(kinds.get(label, "fuyun_event"), message, {
                            "run_id": self.run_id,
                            "target": target,
                            "audit_path": audit.group(1) if audit else None,
                            "source": "pi_notification",
                        })
                    else:
                        self._event("notification", message)
                else:
                    self._event("notification", message)
            return
        if event_type == "tool_execution_start":
            tool_name = str(event.get("toolName") or "tool")
            args = event.get("args") or {}
            requests = [args, *args.get("tasks", []), *args.get("chain", [])]
            call_id = str(event.get("toolCallId") or "")
            timing = {"run_id": self.run_id, "tool_call_id": call_id, "tool": tool_name, "timing_version": 2,
                      "roles": [str(r["agent"]) for r in requests if r.get("agent")],
                      "phase": "delivery" if delivery_call(tool_name, args) else None,
                      "started_at": now().isoformat()}
            if tool_name == "fuyun_verify" and self.work_package_path:
                try:
                    timing["behavior_revision"] = json.loads((Path(self.work_package_path) / RESULT_FILE).read_text(encoding="utf-8")).get("behavior_revision", 1)
                except (OSError, ValueError):
                    pass
            self.tool_timings[call_id] = timing
            self.delivery_states[call_id] = delivery_files_state(self.work_package_path)
            self._event("tool", f"正在执行 {tool_name}", timing)
            if tool_name == "subagent" and any(request.get("agent") == "reviewer" for request in requests):
                call_id = str(event.get("toolCallId") or "")
                self.reviewer_calls.add(call_id)
                if self.work_package_path:
                    try:
                        self.reviewer_revisions[call_id] = json.loads((Path(self.work_package_path) / RESULT_FILE).read_text(encoding="utf-8"))["behavior_revision"]
                    except (OSError, ValueError, KeyError):
                        pass
                self._event("reviewer_started", "独立复核已启动", {"run_id": self.run_id, "tool_call_id": call_id})
            return
        if event_type == "tool_execution_end":
            call_id = str(event.get("toolCallId") or "")
            timing = self.tool_timings.pop(call_id, None)
            before = self.delivery_states.pop(call_id, ())
            if timing:
                if before and before != delivery_files_state(self.work_package_path):
                    timing["phase"] = "delivery"
                ended = now()
                result = event.get("result") or {}
                result_text = "\n".join(
                    part.get("text", "")
                    for part in result.get("content", [])
                    if isinstance(part, dict) and part.get("type") == "text"
                )
                failure = parse_fuyun_failure(
                    result_text,
                    result.get("details") if isinstance(result, dict) else None,
                    timing.get("tool"),
                )
                self._event("tool_finished", f"{timing['tool']} 执行结束", {
                    **timing, "ended_at": ended.isoformat(),
                    "duration_ms": round((ended - datetime.fromisoformat(timing["started_at"])).total_seconds() * 1000),
                    **tool_outcome(result, bool(event.get("isError")), timing["roles"]),
                    **({"fuyun_failure": failure} if failure else {}),
                })
            if timing and timing["tool"] == "fuyun_verify":
                verification = (event.get("result", {}).get("details") or {}).get("fuyun_verification")
                if isinstance(verification, dict):
                    self._event("fuyun_verification", "已记录浮云定向验证结果", {
                        "run_id": self.run_id,
                        **{key: verification.get(key) for key in ("kind", "status", "runtime", "duration_ms", "completed_at", "summary_path", "target", "scope")},
                        "behavior_revision": timing.get("behavior_revision", 1),
                        "checks": [{key: check.get(key) for key in (
                            "check_id", "request_id", "name", "scope", "status", "phase", "view_code", "http_status", "requirement_id",
                            "purpose", "reason_code", "reason",
                        )} for check in verification.get("checks", [])],
                    })
                    for race_case in verification.get("race", []):
                        if not isinstance(race_case, dict) or race_case.get("status") not in {"passed", "failed"}:
                            continue
                        self._event("race_reproduction_passed" if race_case["status"] == "passed" else "race_reproduction_failed",
                                    "浮云竞态复现" + ("通过" if race_case["status"] == "passed" else "未通过"), {
                                        "run_id": self.run_id, "behavior_revision": timing.get("behavior_revision", 1), **race_case,
                                    })
            if call_id not in self.reviewer_calls:
                return
            self.reviewer_calls.discard(call_id)
            result = event.get("result") or {}
            text = "\n".join(part.get("text", "") for part in result.get("content", []) if part.get("type") == "text")
            reviewer = next((row for row in (result.get("details") or {}).get("results", []) if row.get("agent") == "reviewer"), None)
            failed = event.get("isError")
            if reviewer:
                messages = [message for message in reviewer.get("messages", []) if message.get("role") == "assistant"]
                content = messages[-1].get("content", []) if messages else []
                text = "\n".join(filter(None, [reviewer.get("errorMessage"), reviewer.get("stderr"), *[part.get("text", "") for part in content if part.get("type") == "text"]]))
                failed = reviewer.get("exitCode") != 0 or reviewer.get("stopReason") in {"error", "aborted"}
            result_text = "\n".join(part.get("text", "") for part in result.get("content", []) if part.get("type") == "text")
            contract = _reviewer_contract(result_text)
            if contract:
                status = contract["outcome"]
            elif failed and reviewer is None:
                status = "blocked"
            else:
                status = "failed"
            labels = {"blocked": "被门禁拒绝", "timeout": "超时，未完成", "failed": "失败或结论不完整", "completed": "已返回结构化结论"}
            revision = self.reviewer_revisions.pop(call_id, None)
            details = {"run_id": self.run_id, "tool_call_id": call_id,
                       "duration_ms": reviewer.get("durationMs", event.get("durationMs")) if reviewer else event.get("durationMs"),
                       "summary": text[:4000], "status_source": "pi_normalized_result"}
            if contract:
                details.update({key: value for key, value in contract.items() if key != "outcome"})
            else:
                details.update({key: None for key in CONTRACT["reviewer_result"]["fields"]})
                details["valid"] = False
            if revision is not None:
                details["behavior_revision"] = revision
            self._event(f"reviewer_{status}", f"独立复核{labels[status]}", details)
            return
        if event_type == "message_end":
            message = event.get("message") or {}
            if message.get("role") == "assistant" and message.get("durationMs") is not None:
                ended = now()
                duration = max(0, message["durationMs"])
                self._event("model_response", "模型响应结束", {
                    "run_id": self.run_id, "duration_ms": duration, "timing_version": 2,
                    "tool_call_ids": [p["id"] for p in message.get("content", []) if p.get("type") == "toolCall" and p.get("id")],
                    "phase": "delivery" if any(p.get("type") == "toolCall" and delivery_call(p.get("name", ""), p.get("arguments") or {}) for p in message.get("content", [])) else None,
                    "started_at": (ended - timedelta(milliseconds=duration)).isoformat(),
                    "ended_at": ended.isoformat(),
                })
            message_error = _message_error(message)
            if message_error:
                self._record_gateway_failure(message_error)
                self.last_message_error = message_error
                return
            if message.get("role") == "assistant":
                self.last_message_error = ""
            text = _assistant_text(message)
            if text:
                self.final_text = text
            return
        if event_type == "extension_error":
            self.last_error = str(event.get("error") or "Pi 扩展执行失败")
            failure = parse_fuyun_failure(self.last_error, event.get("details"), event.get("toolName"))
            payload = {"run_id": self.run_id, "fuyun_failure": failure} if failure else {"run_id": self.run_id}
            self._event("warning", self.last_error, payload)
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
            transition_work_item(item, "blocked", expected={"running"})
            add_event(db, item.id, "blocked", blocker.title, {"blocker_id": blocker.id})
            db.commit()
            _notify(_blocker_notification(item, blocker), telegram=True)
        finally:
            db.close()

    def _event(self, kind: str, message: str, payload: dict | None = None) -> None:
        self._heartbeat()
        if kind in SNAPSHOT_EVENT_KINDS and self.work_package_path and payload:
            audit_path, target = payload.get("audit_path"), payload.get("target")
            if audit_path and target:
                diff = snapshot_diff(Path(self.work_package_path), audit_path, target)
                if diff is not None:
                    payload = {**payload, "snapshot_diff": diff}
        db = SessionLocal()
        try:
            if kind == "fuyun_verification":
                record_verification(db, self.item_id, payload or {}, Path(self.work_package_path) if self.work_package_path else None)
            else:
                add_event(db, self.item_id, kind, message, payload)
            failure = (payload or {}).get("fuyun_failure")
            if kind == "warning" and isinstance(failure, dict):
                item = db.get(WorkItem, self.item_id)
                if item is not None:
                    create_tooling_repair_task(db, item, self.run_id, failure)
            if kind == "tool_finished" and (payload or {}).get("tool") in {"fuyun_write", "fuyun_batch_apply", "fuyun_verify", "fuyun_verify_pending"}:
                try:
                    record_race_requirements(db, self.item_id, Path(self.work_package_path) if self.work_package_path else None)
                except (OSError, ValueError, KeyError, TypeError):
                    add_event(db, self.item_id, "fuyun_race_registration_invalid", "浮云竞态风险登记不可读，请恢复任务证据", {})
            db.commit()
        finally:
            db.close()

    def _upgrade_to_change_mode(self) -> None:
        db = SessionLocal()
        try:
            item = db.get(WorkItem, self.item_id)
            project = db.get(Project, item.project_id) if item else None
            if item is None or project is None or item.mode != "investigate":
                return
            item.mode = "change"
            package = ensure_work_package(db, item, project)
            self.work_mode = "change"
            self.work_package_path = str(package) if package else None
            self.review_baseline = _record_review_baseline(db, item, project)
            add_event(db, item.id, "mode_upgraded", "探索任务已升级为普通变更", {"work_package_path": self.work_package_path})
            db.commit()
        finally:
            db.close()

    def _complete(self) -> None:
        if self.settled:
            return
        db = SessionLocal()
        try:
            item = db.get(WorkItem, self.item_id)
            run = db.get(ExecutionRun, self.run_id)
            if item is None or run is None:
                return
            if run.status != "running" or item.status not in {"running", "blocked"}:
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
                transition_work_item(item, "blocked", expected={"running"})
                db.commit()
                return
            if self.last_message_error:
                self._fail(self.last_message_error)
                return
            if pending_git_delivery(db, item):
                try:
                    finish_git_delivery(db, item, self.project, self.final_text)
                except Exception as exc:
                    if item.status == "sync_failed":
                        run.status = "success"
                        run.final_text = self.final_text
                        run.ended_at = now()
                        self.settled = True
                        self.heartbeat_stop.set()
                        db.commit()
                    else:
                        db.rollback()
                        self._fail(str(exc))
                    return
                run.status = "success"
                run.final_text = self.final_text
                run.ended_at = now()
                run.heartbeat_at = None
                run.lease_expires_at = None
                release_work_item_lease(item)
                self.settled = True
                self.heartbeat_stop.set()
                db.commit()
                _notify(f"任务《{item.title}》代码已提交并推送，任务完成", telegram=True)
                threading.Thread(target=capture_knowledge, args=(item.id,), daemon=True).start()
                return
            strays = _work_package_strays(self.project.repo_path, item)
            if strays:
                if self.work_package_cleanup_requested:
                    self._fail(f"当前工单仍有文件散落在 {_WORK_DIR}/ 根目录，请按项目工作包约定整理后重试：\n" + "\n".join(strays))
                    return
                self.work_package_cleanup_requested = True
                message = (
                    f"进入复核前检查发现当前工单有文件或目录散落在 {_WORK_DIR}/ 根目录。"
                    "请读取并遵守项目上下文中的工作包约定，将下列内容整理到当前工单工作包或删除一次性产物；"
                    "不要改动其他工单内容。整理完成后继续给出完成报告：\n"
                    + "\n".join(f"- {path}" for path in strays)
                )
                add_event(db, item.id, "work_package_cleanup_requested", "发现当前工单散落文件，已要求 Pi 整理", {"paths": strays})
                db.commit()
                self.send({"id": f"work-package-cleanup-{uuid4().hex}", "type": "prompt", "message": message})
                return
            if not self._check_task_result(db, item, run):
                return
            package = work_package_path(item, self.project)
            prepared_summary = None
            if package:
                from services.delivery_service import BEGIN, prepare_delivery
                report_path = package / _REPORT_FILE
                if self.work_mode == "delivery" or (report_path.is_file() and BEGIN in report_path.read_text(encoding="utf-8")):
                    prepared_summary = prepare_delivery(db, item, self.project, run.id).get("summary")
            self.settled = True
            self.heartbeat_stop.set()
            if self.work_mode == "investigate":
                stat, changed_files, diff = "只读探索任务，未收集 Git 复核差异。", "", ""
            else:
                stat, changed_files, diff = collect_review(
                    self.project.repo_path,
                    self.review_baseline,
                    item,
                    run.started_at,
                )
            final_text = prepared_summary or self.final_text or "Pi 已完成执行，请检查变更。"
            backfill_acceptance_matrix(db, item, self.project, final_text)
            gateway_warning = _gateway_warning(self.gateway_failures)
            if gateway_warning:
                final_text = f"{gateway_warning}\n\n{final_text}"
            run.status = "success"
            run.final_text = final_text
            run.ended_at = now()
            run.heartbeat_at = None
            run.lease_expires_at = None
            item.result_summary = final_text
            item.diff_summary = stat
            item.changed_files = changed_files
            item.next_prompt = None
            item.error = gateway_warning
            release_work_item_lease(item)
            if self.work_mode == "investigate":
                transition_work_item(item, "done", expected={"running"})
                item.completed_at = now()
                add_event(db, item.id, "completed", "探索任务已完成，无需人工复核")
                db.commit()
                _notify(f"探索任务《{item.title}》已完成")
                return

            transition_work_item(item, "review", expected={"running"})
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
            _notify(f"任务《{item.title}》已完成执行，等待复核", telegram=True)
        finally:
            db.close()
            if self.settled and self.process and self.process.poll() is None:
                self.process.terminate()

    def _check_task_result(self, db, item: WorkItem, run: ExecutionRun) -> bool:
        record_task_result(db, item, work_package_path(item, self.project), run.id)
        latest = db.query(TaskEvent).filter(
            TaskEvent.work_item_id == item.id,
            TaskEvent.kind.in_(["task_result", "task_result_prepared", "task_result_warning"]),
        ).order_by(TaskEvent.id.desc()).first()
        if latest is None or latest.kind != "task_result_warning":
            return True
        payload = json.loads(latest.payload)
        package = work_package_path(item, self.project)
        report = package / _REPORT_FILE if package else None
        managed = bool(report and report.is_file() and "<!-- workbench:delivery:start -->" in report.read_text(encoding="utf-8"))
        if payload.get("run_id") != run.id or not (payload.get("invalid_result") or payload.get("fuyun_verification_issues") or (managed and payload.get("issues"))):
            return True
        errors = "\n".join(payload.get("issues", []))
        db.commit()
        if self.result_repair_attempts >= 2:
            self._fail("结构化任务结果自动修复两轮后仍未通过校验：\n" + errors)
            return False
        self.result_repair_attempts += 1
        add_event(db, item.id, "task_result_repair_requested", "结构化结果校验失败，已回交执行 Agent 修复", {
            "run_id": run.id, "attempt": self.result_repair_attempts, "issues": payload.get("issues", []),
        })
        db.commit()
        instruction = (
            "Fuyun 验证未通过。定位真实失败请求，取得支持修复的证据后实施，并用 fuyun_verify 重跑同一检查；"
            "缺少必要基础查询时先补查询。账号或连接不可用时保留 pending、原因和人工步骤。"
            if payload.get("fuyun_verification_issues") else
            "交付结构校验未通过。仅修复返回的结构与引用问题，保留原始需求、真实证据、业务改动和验证状态；"
            "修正后通过 prepare_delivery 重传本次更新。"
        )
        self.send({"id": f"result-repair-{uuid4().hex}", "type": "prompt", "message": (
            instruction + "工作包：" + str(work_package_path(item, self.project)) + "\n具体错误：\n" + errors
        )})
        return False

    def _record_gateway_failure(self, error: str) -> None:
        detail = error.strip()[:2000]
        self.gateway_failures.append(detail)
        self.last_error = detail
        self._event("gateway_error", f"Pi 网关连接失败（第 {len(self.gateway_failures)} 次）：{detail}")

    def _fail(self, error: str) -> None:
        if self.profile_timer:
            self.profile_timer.cancel()
        self.settled = True
        db = SessionLocal()
        try:
            item = db.get(WorkItem, self.item_id)
            run = db.get(ExecutionRun, self.run_id)
            if item and _is_current_runtime(self.item_id, self):
                if item.status == "running":
                    item.error = error[:12000]
                if item.status == "running" and _is_gateway_failure(error) and not pending_git_delivery(db, item):
                    summary = (
                        f"Pi 执行未完成：网关连接失败（session {self.session_id}）。\n"
                        "Pi 已耗尽本轮连接重试，任务已转入复核；请确认网关恢复后使用“继承经验，开启新会话”。"
                    )
                    transition_work_item(item, "review", expected={"running"})
                    item.result_summary = summary
                    item.diff_summary = "未生成完成报告：Pi 网关连接失败。"
                    db.add(
                        Review(
                            id=new_id(),
                            work_item_id=item.id,
                            run_id=self.run_id,
                            status="pending",
                            summary=summary,
                            diff_text=error[:12000],
                        )
                    )
                    add_event(db, item.id, "gateway_failed", "Pi 网关连接多次失败，已转入待复核", {"error": error[:2000], "session_id": self.session_id})
                    add_event(db, item.id, "review_ready", "网关连接失败，任务等待复核或新会话重启")
                elif item.status == "running":
                    transition_work_item(item, "failed", expected={"running"})
                    add_event(db, item.id, "failed", "Pi 执行失败", {"error": error[:2000]})
            if run and run.status == "running":
                run.status = "failed"
                run.error = error[:12000]
                run.ended_at = now()
                run.heartbeat_at = None
                run.lease_expires_at = None
                release_work_item_lease(item)
            db.commit()
            if item and item.status == "review" and _is_gateway_failure(error):
                _notify(f"任务《{item.title}》网关连接多次失败，已进入待复核列表", telegram=True)
        finally:
            db.close()


def _is_gateway_failure(error: str) -> bool:
    normalized = error.casefold()
    return any(marker in normalized for marker in _GATEWAY_FAILURE_MARKERS)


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


def process_runner_command(command: str, item_id: str | None, payload: dict) -> None:
    """Execute a command received from the API process inside the Runner process."""
    if command == "pi_start":
        start_work_item(str(item_id))
    elif command == "pi_cancel":
        cancel_work_item(str(item_id))
    elif command == "blocker_response":
        respond_to_blocker(str(payload["blocker_id"]), bool(payload.get("approved")), payload.get("value"))
    elif command == "work_item_supplement":
        send_work_item_supplement(str(item_id), str(payload.get("message") or ""))
    elif command == "pi_reload":
        reload_pi_resources(str(item_id))
    elif command == "pi_restart":
        restart_pi_runtime(str(item_id))
    elif command == "pi_new_session":
        restart_pi_in_new_session(str(item_id))
    elif command == "pi_retry":
        retry_failed_item(str(item_id))
    else:
        raise ValueError(f"未知 Runner 命令：{command}")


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
        f"当前工作区改动摘要：{_clip(item.diff_summary or '暂无', 3000)}",
        f"当前改动文件：{_clip(item.changed_files or '暂无', 3000)}",
    ]
    for index, review in enumerate(reviews[-3:], start=max(1, len(reviews) - 2)):
        sections.append(
            "\n".join(
                [
                    f"第 {index} 次 Pi 执行摘要：{_clip(review.summary or '暂无', 4000)}",
                    f"第 {index} 次人工复核反馈：{_clip(review.feedback or '暂无', 4000)}",
                ]
            )
        )
    return "\n\n".join(sections)


def schedule_codex_escalation(item_id: str) -> None:
    thread = threading.Thread(target=_run_codex_escalation, args=(item_id,), name=f"codex-escalation-{item_id}", daemon=True)
    thread.start()


def _run_codex_escalation(item_id: str) -> None:
    executor_label = "Codex"
    db = SessionLocal()
    try:
        item = db.get(WorkItem, item_id)
        if item is None or item.status not in {"queued", "running", "review", "done"}:
            return
        project = db.get(Project, item.project_id)
        if project is None or not Path(project.repo_path).is_dir():
            add_event(db, item.id, "codex_escalation_failed", f"{executor_label} 协助诊断跳过：项目目录不存在")
            db.commit()
            return
        context = _codex_failure_context(db, item)
    finally:
        db.close()

    result = run_codex_escalation_diagnosis(item, project, context)
    db = SessionLocal()
    try:
        item = db.get(WorkItem, item_id)
        if item is None:
            return
        if result is None:
            add_event(db, item.id, "codex_escalation_failed", f"{executor_label} 协助诊断已禁用，Pi 已按复核反馈继续。")
        elif result.error:
            add_event(db, item.id, "codex_escalation_failed", result.error)
        else:
            add_event(
                db,
                item.id,
                "codex_escalation_ready",
                f"{executor_label} 协助诊断完成",
                {"summary": result.summary, "artifact_path": str(result.artifact_path) if result.artifact_path else None},
            )
            db.commit()
            diagnosis_event = pending_review_diagnosis(db, item)
            diagnosis = latest_review_escalation_context(db, item.id)
            if item.status == "running":
                with _runtime_lock:
                    runtime = _runtimes.get(item.id)
                if runtime:
                    try:
                        runtime.send_diagnosis(
                            diagnosis_event.id,
                            f"并行只读诊断已返回。请将其与当前修复方案对碰，按证据决定是否调整；Pi 仍是唯一写入者。\n\n{diagnosis}",
                        )
                    except (RuntimeError, OSError):
                        add_event(db, item.id, "codex_escalation_queued", f"{executor_label} 诊断已就绪，Pi 会话离线，结论已排入下一轮")
                else:
                    add_event(db, item.id, "codex_escalation_queued", f"{executor_label} 诊断已就绪，结论已排入下一轮 Pi")
            elif item.status == "queued":
                add_event(db, item.id, "codex_escalation_queued", f"{executor_label} 诊断已就绪，结论已排入下一轮 Pi")
            elif item.status == "review":
                add_event(db, item.id, "codex_escalation_stored", f"{executor_label} 诊断已备用；本轮复核若再驳回将自动交给 Pi")
            else:
                add_event(db, item.id, "codex_escalation_unused", f"{executor_label} 诊断在任务完成后返回，已归档不再投递")
        db.commit()
    except Exception:
        logger.exception("Codex escalation handoff failed: {}", item_id)
    finally:
        db.close()


def _fresh_session_handoff(db, item: WorkItem, project: Project) -> str:
    previous = db.query(ExecutionRun).filter_by(work_item_id=item.id).order_by(desc(ExecutionRun.started_at)).first()
    if previous is None:
        return ""
    result = task_result_summary(db, item) or {}
    package = work_package_path(item, project)
    context_url = f"${{{_CONTRACT_ENV['workbench_api']}}}/api/workbench/items/{item.id}/review/context"
    lines = [
        "新会话交接（仅继承任务记录，不加载旧会话对话）：",
        f"最近运行：{previous.id}；状态：{previous.status}；结果来源运行：{result.get('run_id') or '继承/预置记录'}。",
        f"完整记录：{package / RESULT_FILE if package else '无工作包'}；证据：{package / CONTRACT['work_package']['evidence_dir'] if package else '见任务记录中的来源'}。",
        f"累计需求和反馈：GET {context_url}。开始前读取全部 requirements 及累计反馈，保留此前已满足的要求；不要只处理最新一次驳回。",
        "以下均为历史记录，不代表本轮已完成或验证通过；hypothesis 是未证实假设。先核对当前工作区、平台版本及未确认写入，避免重复执行业务操作。未记录的经验不猜测，不要求补交接报告。",
    ]
    footer = "交接摘要最多 4800 字符；长字段及更早记录的细节按上述结果文件、累计反馈和证据入口回读。"
    remaining = max(0, 4800 - len("\n".join(lines)) - len(footer) - 2)

    def short(value, limit=120):
        text = str(value or "").strip()
        return text if len(text) <= limit else text[:limit - 1] + "…"

    def append(label, value):
        nonlocal remaining
        if not value:
            return
        line = f"{label}：{value}"
        if len(line) + 1 <= remaining:
            lines.append(line)
            remaining -= len(line) + 1

    def append_rows(label, rows, fields, count=3):
        for row in reversed(rows[-count:]):
            append(label, json.dumps({key: short(row.get(key)) for key in fields if row.get(key)}, ensure_ascii=False))

    report = result.get("report") or {}
    append("历史改动结论", short(report.get("change") or item.result_summary or previous.final_text, 500))
    append("历史验证范围", short(report.get("verification"), 250))
    append("必要待办", short(report.get("todo"), 250))
    append("最近运行错误", short(previous.error, 200))
    append("行为版本", result.get("behavior_revision"))
    runtime = result.get("runtime", {})
    append("历史业务验证", json.dumps({key: short(runtime.get(key)) for key in ("status", "method", "evidence")}, ensure_ascii=False))
    append_rows("失败经验", result.get("failure_evidence", []), ("symptom", "observed", "source", "hypothesis", "decision"))
    feedback_events = db.query(TaskEvent).filter(
        TaskEvent.work_item_id == item.id,
        TaskEvent.kind.in_(["review_rejected", "supplement_sent", "supplement_queued"]),
    ).order_by(desc(TaskEvent.id)).limit(3).all()
    for event in feedback_events:
        payload = json.loads(event.payload or "{}")
        append(f"历史反馈 #{event.id}", short(payload.get("feedback") or payload.get("message"), 200))
    append_rows("平台对象", result.get("platform_changes", []), ("target", "code", "change", "status", "evidence"))
    append_rows("需求入口", result.get("requirements", []), ("id", "entry", "target", "change", "status", "verification"))
    lines.append(footer)
    return "\n".join(lines)


def _execution_prompt(db, item: WorkItem, project: Project, delivery: dict | None) -> tuple[str, TaskEvent | None]:
    reuse_context = db.query(ExecutionRun.id).filter_by(
        work_item_id=item.id, session_id=item.session_id,
    ).first() is not None
    if delivery:
        prompt = delivery.get("continuation_prompt", delivery["prompt"]) if reuse_context else delivery["prompt"]
        if item.next_prompt and item.next_prompt != delivery["prompt"]:
            prompt += f"\n\n{item.next_prompt}"
        return prompt, None
    prompt = build_task_prompt(item, project, reuse_context=reuse_context)
    policy = db.query(TaskEvent).filter_by(work_item_id=item.id, kind="prompt_policy").order_by(desc(TaskEvent.id)).first()
    policy_version = {"version": 3, "session_id": item.session_id}
    if policy is None or json.loads(policy.payload or "{}") != policy_version:
        if reuse_context:
            prompt += "\n本会话工作台规则已更新：执行、检索、验证和交付流程按当前系统指令及工具协议执行；原始需求、用户反馈、授权边界和真实证据继续保留。\n"
        add_event(db, item.id, "prompt_policy", "已采用工作台提示词 v3", policy_version)
    if not reuse_context:
        handoff = _fresh_session_handoff(db, item, project)
        if handoff:
            prompt += f"\n\n{handoff}"
    diagnosis_event = pending_review_diagnosis(db, item)
    diagnosis = latest_review_escalation_context(db, item.id)
    if diagnosis and diagnosis not in prompt:
        prompt += f"\n\n{diagnosis}"
    return prompt, diagnosis_event if diagnosis else None


def start_work_item(item_id: str) -> None:
    if api_process() and not in_runner_process():
        if not has_pending_runner_command("pi_start", item_id):
            enqueue_runner_command("pi_start", item_id)
        return
    db = SessionLocal()
    runtime: PiRuntime | None = None
    try:
        item = db.get(WorkItem, item_id)
        if item is None:
            return
        existing_run = (
            db.query(ExecutionRun)
            .filter(ExecutionRun.work_item_id == item_id, ExecutionRun.status == "running")
            .order_by(desc(ExecutionRun.started_at))
            .first()
        )
        if existing_run:
            # Repair a queue/run mismatch without creating another execution run.
            transition_work_item(item, "running", expected={"queued", "running"}, lease_owner=RUNNER_ID)
            item.session_id = existing_run.session_id
            db.commit()
            return
        with _runtime_lock:
            existing_runtime = _runtimes.get(item.id)
        if existing_runtime:
            # 任务已经重新排队时，内存中的旧 runtime 可能仍然存活。先安全终止它，
            # 再创建本轮唯一 run，避免调度器反复投递 pi_start 却始终留在 queued。
            existing_runtime.stop_for_restart()
            _remove_runtime(item.id, existing_runtime)
        if not _claim_queued_work_item(db, item_id):
            return
        db.commit()
        item = db.get(WorkItem, item_id)
        if item is None:
            return
        project = db.get(Project, item.project_id)
        if project is None or not Path(project.repo_path).is_dir():
            transition_work_item(item, "failed", expected={"running"})
            item.error = "项目目录不存在"
            db.commit()
            return
        delivery = pending_git_delivery(db, item)
        package = work_package_path(item, project) if delivery else ensure_work_package(db, item, project)
        if not delivery:
            prepare_acceptance_matrix(db, item, project)
        executor = work_item_executor(item)
        session_id = item.session_id or uuid4().hex
        item.session_id = session_id
        run_id = new_id()
        prompt, diagnosis_event = _execution_prompt(db, item, project, delivery)
        started_at = now()
        run = ExecutionRun(
            id=run_id,
            work_item_id=item.id,
            session_id=session_id,
            prompt=prompt,
            started_at=started_at,
            runner_id=RUNNER_ID,
            heartbeat_at=started_at,
            lease_expires_at=started_at + timedelta(seconds=get_settings().workbench.runner_lease_seconds),
        )
        db.add(run)
        baseline = _record_review_baseline(db, item, project) if item.mode != "investigate" and not delivery else None
        add_event(db, item.id, "started", "Pi 已领取任务并开始执行", {"run_id": run.id, "executor": executor})
        db.commit()
        runtime = PiRuntime(item.id, run.id, project, session_id, prompt)
        runtime.reviewer_enabled = item.reviewer_enabled
        runtime.work_mode = item.mode
        runtime.work_package_path = str(package) if package else None
        runtime.work_package_candidate = str(proposed_work_package_path(item, project))
        runtime.review_baseline = baseline
        runtime.execution_profile = execution_escalation(db, item.id)
        runtime.pending_diagnosis_event_id = diagnosis_event.id if diagnosis_event else None
        with _runtime_lock:
            _runtimes[item.id] = runtime
        runtime.start()
    except Exception as exc:
        logger.exception("Failed to start work item: {}", item_id)
        item = db.get(WorkItem, item_id)
        if item:
            transition_work_item(item, "failed", expected={"running"})
            item.error = str(exc)
            add_event(db, item.id, "failed", "无法启动任务执行器", {"error": str(exc)})
            db.commit()
        _remove_runtime(item_id)
    finally:
        db.close()


def respond_to_blocker(blocker_id: str, approved: bool, value: str | None) -> None:
    if api_process() and not in_runner_process():
        enqueue_runner_command("blocker_response", payload={"blocker_id": blocker_id, "approved": approved, "value": value})
        return
    db = SessionLocal()
    try:
        blocker = db.get(Blocker, blocker_id)
        if blocker is None or blocker.status != "pending":
            raise ValueError("阻塞项不存在或已处理")
        if blocker.kind == "tooling_defect":
            raise ValueError("Fuyun 工具阻塞不能直接允许，请等待修复任务完成后恢复")
        item = db.get(WorkItem, blocker.work_item_id)
        if item is None:
            raise ValueError("任务不存在")
        with _runtime_lock:
            runtime = _runtimes.get(item.id)
        if runtime:
            runtime.respond(blocker, approved, value)
            transition_work_item(item, "running", expected={"blocked"}, lease_owner=RUNNER_ID)
        else:
            transition_work_item(item, "queued", expected={"blocked"})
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


def cancel_work_item(item_id: str) -> None:
    if api_process() and not in_runner_process():
        enqueue_runner_command("pi_cancel", item_id)
        return
    db = SessionLocal()
    try:
        item = db.get(WorkItem, item_id)
        if item is None:
            raise ValueError("任务不存在")
        with _runtime_lock:
            runtime = _runtimes.get(item_id)
        if runtime:
            runtime.abort()
        if item.status in {"queued", "running", "blocked", "review"}:
            transition_work_item(item, "failed", expected={item.status})
            item.error = "用户取消"
            item.next_prompt = None
            release_work_item_lease(item)
            add_event(db, item.id, "cancelled", "用户取消任务")
        db.commit()
    finally:
        db.close()


def send_work_item_supplement(item_id: str, message: str) -> None:
    if api_process() and not in_runner_process():
        enqueue_runner_command("work_item_supplement", item_id, {"message": message})
        return
    supplement = message.strip()
    if not supplement:
        raise ValueError("补充信息不能为空")
    db = SessionLocal()
    try:
        item = db.get(WorkItem, item_id)
        if item is None:
            raise ValueError("任务不存在")
        if work_item_executor(item) != "pi":
            raise ValueError("该任务请使用对话发送消息")
        if item.status != "running":
            raise ValueError("只有执行中的任务可以补充信息")
        prompt = f"用户补充信息：\n{supplement}\n\n请结合当前任务继续执行，并在后续验证中考虑这条补充信息。"
        with _runtime_lock:
            runtime = _runtimes.get(item.id)
        if runtime:
            runtime.send({"id": f"supplement-{uuid4().hex}", "type": "prompt", "message": prompt})
            add_event(db, item.id, "supplement_sent", "已将补充信息发送给 Pi", {"message": supplement})
        else:
            queued = item.next_prompt.strip() if item.next_prompt else ""
            item.next_prompt = f"{queued}\n\n{prompt}".strip() if queued else prompt
            add_event(db, item.id, "supplement_queued", "Pi 会话暂时不在线，补充信息已排入下一轮", {"message": supplement})
        db.commit()
    finally:
        db.close()


def refresh_review_report(item_id: str) -> bool:
    db = SessionLocal()
    try:
        item = db.get(WorkItem, item_id)
        if item is None:
            raise ValueError("任务不存在")
        if item.status not in {"review", "done"}:
            raise ValueError("只有待复核或已完成任务可以刷新 Agent 报告")
        if work_item_executor(item) != "pi" or not item.session_id:
            raise ValueError("当前任务没有可刷新的 Pi session")
        review = (
            db.query(Review)
            .filter(Review.work_item_id == item.id, Review.status == "pending")
            .order_by(desc(Review.created_at))
            .first()
        )
        if item.status == "review" and review is None:
            raise ValueError("未找到待复核记录")
        if item.status == "done":
            review = None
            run = (
                db.query(ExecutionRun)
                .filter(ExecutionRun.work_item_id == item.id, ExecutionRun.session_id == item.session_id)
                .order_by(desc(ExecutionRun.started_at))
                .first()
            )
            if run is None:
                raise ValueError("未找到当前 Pi session 的运行记录")
        else:
            run = db.get(ExecutionRun, review.run_id)
        from services.delivery_service import COMPACT, prepare_delivery
        project = db.get(Project, item.project_id)
        package = work_package_path(item, project) if project else None
        report_path = package / _REPORT_FILE if package else None
        compact = bool(report_path and report_path.is_file() and report_path.read_text(encoding="utf-8").startswith(COMPACT))
        report = None if compact else _latest_pi_report(item.session_id)
        run_id = run.id if run else review.run_id
        result_changed = record_task_result(db, item, package, run_id) if project else False
        if compact:
            prepared = prepare_delivery(db, item, project, run_id, check_only=item.status == "done")
            report = prepared.get("summary")
        if report is None:
            report = _latest_pi_report(item.session_id)
        if report == item.result_summary and (review is None or report == review.summary) and not result_changed:
            return False
        item.result_summary = report
        item.error = None
        if review:
            review.summary = report
        if run:
            run.final_text = report
        add_event(db, item.id, "review_report_refreshed", "已从 Pi session 刷新 Agent 完成报告", {"session_id": item.session_id})
        db.commit()
        return True
    finally:
        db.close()


def reload_pi_resources(item_id: str) -> None:
    if api_process() and not in_runner_process():
        enqueue_runner_command("pi_reload", item_id)
        return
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
    if api_process() and not in_runner_process():
        enqueue_runner_command("pi_restart", item_id)
        return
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

        transition_work_item(item, "running", expected={"blocked", "running"}, lease_owner=RUNNER_ID)
        item.error = None
        item.next_prompt = "Pi 已安全重启。请检查当前工作区和会话上下文，继续完成任务，并重新验证可能中断的操作。"
        delivery = pending_git_delivery(db, item)
        package = work_package_path(item, project) if delivery else ensure_work_package(db, item, project)
        if not delivery:
            prepare_acceptance_matrix(db, item, project)
        run_id = new_id()
        prompt, diagnosis_event = _execution_prompt(db, item, project, delivery)
        item.next_prompt = None
        run = ExecutionRun(
            id=run_id, work_item_id=item.id, session_id=session_id, prompt=prompt,
            started_at=now(), runner_id=RUNNER_ID, heartbeat_at=item.heartbeat_at,
            lease_expires_at=item.lease_expires_at,
        )
        db.add(run)
        baseline = _record_review_baseline(db, item, project) if item.mode != "investigate" and not delivery else None
        add_event(db, item.id, "pi_restarted", "Pi 已安全重启并继续原会话", {"run_id": run.id})
        db.commit()

        new_runtime = PiRuntime(item.id, run.id, project, session_id, prompt)
        new_runtime.review_baseline = baseline
        new_runtime.reviewer_enabled = item.reviewer_enabled
        new_runtime.work_mode = item.mode
        new_runtime.work_package_path = str(package) if package else None
        new_runtime.work_package_candidate = str(proposed_work_package_path(item, project))
        new_runtime.pending_diagnosis_event_id = diagnosis_event.id if diagnosis_event else None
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
            transition_work_item(item, "failed", expected={"running", "blocked"})
            item.error = str(exc)
            add_event(db, item.id, "failed", "Pi 安全重启失败", {"error": str(exc)})
            db.commit()
        raise
    finally:
        db.close()


def restart_pi_in_new_session(item_id: str) -> None:
    if api_process() and not in_runner_process():
        enqueue_runner_command("pi_new_session", item_id)
        return
    """Queue a fresh Pi session while retaining task records and pending feedback."""
    db = SessionLocal()
    runtime: PiRuntime | None = None
    try:
        item = db.get(WorkItem, item_id)
        if item is None:
            raise ValueError("任务不存在")
        if work_item_executor(item) != "pi":
            raise ValueError("该任务不支持 Pi 会话操作")
        if item.status not in {"running", "blocked", "review", "failed"}:
            raise ValueError("当前状态不能在新会话中重启任务")
        with _runtime_lock:
            runtime = _runtimes.get(item.id)
        if runtime:
            runtime.stop_for_restart()
            _remove_runtime(item.id, runtime)
            old_run = db.get(ExecutionRun, runtime.run_id)
        else:
            old_run = (
                db.query(ExecutionRun)
                .filter(ExecutionRun.work_item_id == item.id)
                .order_by(desc(ExecutionRun.started_at))
                .first()
            )
        if old_run and old_run.status == "running":
            old_run.status = "interrupted"
            old_run.error = "用户要求切换到新 Pi 会话"
            old_run.ended_at = now()
        if old_run:
            for blocker in db.query(Blocker).filter(Blocker.run_id == old_run.id, Blocker.status == "pending").all():
                blocker.status = "cancelled"
                blocker.response = "已切换到新 Pi 会话"
                blocker.resolved_at = now()
        review = db.query(Review).filter(Review.work_item_id == item.id, Review.status == "pending").all()
        for entry in review:
            entry.status = "superseded"
            entry.decided_at = now()
        previous_session_id = item.session_id
        item.session_id = uuid4().hex
        transition_work_item(item, "queued", expected={"running", "blocked", "review", "failed"})
        item.error = None
        continuation = "用户要求开启全新 session；继承任务记录和改动经验，从当前工作区核对进度后继续。"
        if continuation not in (item.next_prompt or ""):
            item.next_prompt = "\n\n".join(filter(None, [item.next_prompt, continuation]))
        add_event(db, item.id, "pi_new_session_requested", "已保留任务记录和反馈，切换到新 Pi 会话并重新排队", {
            "previous_session_id": previous_session_id, "session_id": item.session_id,
        })
        db.commit()
    finally:
        db.close()


def retry_failed_item(item_id: str) -> None:
    if api_process() and not in_runner_process():
        enqueue_runner_command("pi_retry", item_id)
        return
    db = SessionLocal()
    try:
        item = db.get(WorkItem, item_id)
        if item is None or item.status != "failed" or work_item_executor(item) != "pi":
            raise ValueError("任务当前不能使用 Pi 重试")
        failure = item.error or "上轮执行未完成"
        continuation = f"上轮失败原因：{failure}\n先核对当前进度和已执行操作，再继续未完成部分。涉及 Git 交付时检查已创建的提交和远端状态，避免重复提交。"
        delivery = pending_git_delivery(db, item)
        queued = item.next_prompt or ""
        if delivery and queued == delivery["prompt"]:
            queued = ""
        previous_retry = db.query(TaskEvent).filter_by(
            work_item_id=item.id, kind="retried",
        ).order_by(desc(TaskEvent.id)).first()
        previous_context = json.loads(previous_retry.payload or "{}").get("continuation") if previous_retry else None
        if previous_context:
            queued = queued.replace(previous_context, "", 1).strip()
        item.next_prompt = f"{queued}\n\n{continuation}" if queued else continuation
        transition_work_item(item, "queued", expected={"failed"})
        item.error = None
        add_event(db, item.id, "retried", "任务已重新加入队列", {"continuation": continuation})
        db.commit()
    finally:
        db.close()


def shutdown_pi_runtimes() -> None:
    with _runtime_lock:
        runtimes = list(_runtimes.values())
    for runtime in runtimes:
        runtime.shutdown()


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
