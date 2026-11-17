from __future__ import annotations

import json
import base64
import hashlib
import os
import re
import shutil
import subprocess
import tarfile
from datetime import timedelta
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from sqlalchemy import case, desc, or_
from sqlalchemy.orm import Session

from contracts import CONTRACT
from logger import logger

from models.workbench import Blocker, ExecutionRun, Project, Review, ReviewImageArtifact, TaskEvent, WorkItem
from schemas import ProjectCreate, ProjectTemplateCreate, ReviewApprove, ReviewImage, ReviewReject, WorkItemCreate
from services.redmine_service import resolve_issue
from services.task_result_service import RESULT_FILE, platform_change_details, platform_change_summary, prepare_task_result, task_result_summary
from settings import BASE_DIR, get_settings


ACTIVE_PROJECT_STATUSES = {"running", "blocked", "review", "sync_failed"}
_WP_CONTRACT = CONTRACT["work_package"]
_WORK_DIR = _WP_CONTRACT["root_dir"]
_EVIDENCE_DIR = _WP_CONTRACT["evidence_dir"]
_RM_PREFIX = _WP_CONTRACT["redmine_prefix"]
_WB_PREFIX = _WP_CONTRACT["local_prefix"]
_REPORT_FILE = _WP_CONTRACT["report_file"]
REVIEW_IMAGE_DIR = BASE_DIR / "data" / "review-images"
NEW_DEV_PROJECT_COMMAND = Path("/Users/gali/bin/new-dev-project")
NEW_DEV_PROJECT_ROOT = Path("/Users/gali/JobProjects")
_IMAGE_DATA_URL = re.compile(r"^data:(image/(?:png|jpeg|webp));base64,([A-Za-z0-9+/=]+)$")
WORK_ITEM_MODES = {"investigate", "change", "delivery"}
WORK_ITEM_MODE_LABELS = {
    "investigate": "探索排查",
    "change": "普通变更",
    "delivery": "正式交付",
}
WORK_ITEM_EXECUTORS = {"pi", "rclaude"}
WORK_ITEM_EXECUTOR_LABELS = {
    "pi": "Pi",
    "rclaude": "rClaude（远端只读排查）",
}


def cleanup_review_images(db: Session, current: datetime | None = None) -> int:
    retention_days = getattr(get_settings().workbench, "review_image_retention_days", 30)
    cutoff = (current or datetime.now().astimezone()) - timedelta(days=retention_days)
    deleted = 0
    for artifact in db.query(ReviewImageArtifact).filter(ReviewImageArtifact.deleted_at.is_(None), ReviewImageArtifact.created_at < cutoff):
        path = Path(artifact.path)
        if not path.is_absolute():
            path = BASE_DIR / path
        if path.exists():
            path.unlink()
        artifact.deleted_at = current or datetime.now().astimezone()
        deleted += 1
    for item_dir in REVIEW_IMAGE_DIR.glob("*"):
        if not item_dir.is_dir():
            continue
        for path in item_dir.iterdir():
            if path.is_file() and datetime.fromtimestamp(path.stat().st_mtime).astimezone() < cutoff:
                path.unlink()
                deleted += 1
        if not any(item_dir.iterdir()):
            item_dir.rmdir()
    return deleted


def archive_stale_work_packages(db: Session, current: datetime | None = None) -> int:
    # 完成超期任务只压 evidence/(体积大头)，完成报告、结果 JSON 和验收矩阵保持可读
    archive_days = getattr(get_settings().workbench, "work_package_archive_days", 7)
    cutoff = (current or datetime.now().astimezone()) - timedelta(days=archive_days)
    archived = 0
    stale_paths = {
        row[0]
        for row in db.query(WorkItem.work_package_path)
        .filter(
            WorkItem.work_package_path.isnot(None),
            WorkItem.status.in_(("done", "archived")),
            WorkItem.completed_at < cutoff,
        )
        .distinct()
    }
    for path_str in stale_paths:
        # 同一工单重开会复用工作包:仍有未终态或完成未满期的任务时不动
        active_sibling = (
            db.query(WorkItem.id)
            .filter(
                WorkItem.work_package_path == path_str,
                or_(
                    WorkItem.status.notin_(("done", "archived")),
                    WorkItem.completed_at.is_(None),
                    WorkItem.completed_at >= cutoff,
                ),
            )
            .first()
        )
        if active_sibling is not None:
            continue
        evidence_dir = Path(path_str) / _EVIDENCE_DIR
        target = Path(path_str) / f"{_EVIDENCE_DIR}.tar.gz"
        if not evidence_dir.is_dir() or target.exists():
            continue
        try:
            with tarfile.open(target, "x:gz") as tar:
                tar.add(evidence_dir, arcname=_EVIDENCE_DIR)
            with tarfile.open(target, "r:gz") as tar:
                if not tar.getnames():
                    raise RuntimeError("归档内容为空")
        except Exception:
            logger.exception("工作包证据归档失败: {}", path_str)
            target.unlink(missing_ok=True)
            continue
        shutil.rmtree(evidence_dir, ignore_errors=True)
        archived += 1
    return archived


def save_review_images(db: Session, review: Review, item_id: str, images: list[ReviewImage]) -> list[Path]:
    decoded: list[tuple[str, bytes]] = []
    suffixes = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}
    for image in images:
        match = _IMAGE_DATA_URL.fullmatch(image.data_url)
        if match is None:
            raise ValueError("复核图片格式不支持，请粘贴 PNG、JPG 或 WebP 图片")
        try:
            content = base64.b64decode(match.group(2), validate=True)
        except ValueError as exc:
            raise ValueError("复核图片内容无效") from exc
        if not content or len(content) > 4 * 1024 * 1024:
            raise ValueError("单张复核图片不能超过 4 MB")
        decoded.append((suffixes[match.group(1)], content))

    directory = REVIEW_IMAGE_DIR / item_id
    directory.mkdir(parents=True, exist_ok=True)
    paths = [directory / f"{uuid4().hex}{suffix}" for suffix, _ in decoded]
    for path, (_, content) in zip(paths, decoded):
        path.write_bytes(content)
        db.add(
            ReviewImageArtifact(
                id=new_id(),
                review_id=review.id,
                path=str(path.relative_to(BASE_DIR)) if path.is_relative_to(BASE_DIR) else str(path),
                sha256=hashlib.sha256(content).hexdigest(),
                size_bytes=len(content),
            )
        )
    return paths


def new_id() -> str:
    return uuid4().hex[:16]


def normalize_module_key(value: str | None) -> str | None:
    normalized = (value or "").strip()
    return normalized.casefold() or None


def work_item_mode(item: WorkItem) -> str:
    if item.mode in WORK_ITEM_MODES:
        return item.mode
    return "delivery" if item.external_id else "investigate"


def work_item_executor(item: WorkItem) -> str:
    return item.executor if item.executor in WORK_ITEM_EXECUTORS else "pi"


def _safe_work_package_segment(value: str) -> str:
    normalized = re.sub(r"[\\/:*?\"<>|]+", "-", " ".join(value.split())).strip(". -")
    return normalized[:48] or "task"


def work_package_path(item: WorkItem, project: Project) -> Path | None:
    if not item.work_package_path:
        return None
    root = Path(project.repo_path).resolve()
    package = Path(item.work_package_path).resolve()
    work_root = root / _WORK_DIR
    if not package.is_relative_to(work_root):
        raise ValueError(f"任务工作包不在项目 {_WORK_DIR}/ 目录内")
    return package


def proposed_work_package_path(item: WorkItem, project: Project) -> Path:
    package = work_package_path(item, project)
    if package is not None:
        return package
    mode = work_item_mode(item)
    prefix = f"{_RM_PREFIX}{item.external_id}" if mode == "delivery" and item.external_id else f"{_WB_PREFIX}{item.id}"
    return Path(project.repo_path).resolve() / _WORK_DIR / f"{prefix}-{_safe_work_package_segment(item.title)}"


def ensure_work_package(db: Session, item: WorkItem, project: Project) -> Path | None:
    mode = work_item_mode(item)
    if mode == "investigate":
        return None

    package = work_package_path(item, project)
    if package is None:
        package = proposed_work_package_path(item, project)
        item.work_package_path = str(package)
        add_event(db, item.id, "work_package_created", "工作台已创建任务工作包", {"path": str(package)})

    package.mkdir(parents=True, exist_ok=True)
    (package / _EVIDENCE_DIR).mkdir(exist_ok=True)
    prepare_task_result(db, item, package)
    if mode == "delivery":
        report_path = package / _REPORT_FILE
        if not report_path.exists():
            report_path.touch()
        matrix_path = package / "验收矩阵.md"
        if not matrix_path.exists():
            matrix_path.write_text(acceptance_matrix_markdown(item), encoding="utf-8")
    return package


def build_acceptance_matrix(item: WorkItem) -> list[dict]:
    context = " ".join(filter(None, [item.title, item.description, item.prompt, item.module_key])).lower()
    platform = any(keyword in context for keyword in ("fuyun", "浮云", "表单", "编排", "低代码", "元数据", "按钮", "保存", "草单", "列表", "页面", "前端", "事件"))
    code = any(keyword in context for keyword in ("代码", "后端", "接口", "服务", "java", "vue", "api", "测试"))
    data = any(keyword in context for keyword in ("数据库", "数据", "字段", "表", "导入", "同步", "sql"))
    return [
        {
            "id": "scope",
            "layer": "需求与范围",
            "required": True,
            "requirement": "逐条对应任务目标、非目标和复核补充，确认最终口径。",
            "verification": "需求/工单与复核意见逐条勾稽",
            "status": "pending",
            "evidence": "",
        },
        {
            "id": "platform",
            "layer": "平台/配置",
            "required": platform,
            "requirement": "确认实际生效的表单、列表、编排或配置对象；不适用时写明依据。",
            "verification": "写前快照、写后回读、版本/对象 ID 断言",
            "status": "pending",
            "evidence": "",
        },
        {
            "id": "code",
            "layer": "代码/服务",
            "required": code,
            "requirement": "确认代码改动、接口契约和单元/静态验证；无代码改动时明确记录。",
            "verification": "可重复命令、测试结果、Git diff",
            "status": "pending",
            "evidence": "",
        },
        {
            "id": "data",
            "layer": "数据/数据库",
            "required": data,
            "requirement": "确认字段映射、写入/更新范围、判重和回滚边界；不适用时写明依据。",
            "verification": "SQL/接口探针、写后回读、精确回滚参考",
            "status": "pending",
            "evidence": "",
        },
        {
            "id": "runtime",
            "layer": "运行时/业务",
            "required": True,
            "requirement": "沿真实入口验证本次行为及直接受影响的失败/边界；权限仅在本次涉及授权变更时验证，无法实跑留下必要人工步骤。",
            "verification": "业务账号操作或可重复 API 探针，记录预期结果",
            "status": "pending",
            "evidence": "",
        },
        {
            "id": "evidence",
            "layer": "回归/交付证据",
            "required": True,
            "requirement": "汇总改动文件、审计、完成报告中的验证与人工验收项及遗留风险。",
            "verification": "完成报告、任务结果、验收矩阵与事件记录齐全",
            "status": "pending",
            "evidence": "",
        },
    ]


def acceptance_matrix_markdown(item: WorkItem) -> str:
    matrix = _acceptance_matrix(item)
    lines = ["# 跨层验收矩阵", "", f"- 工作台任务：{item.id}", f"- 标题：{item.title}", "", "| 层 | 必检 | 验收要求 | 验证方式 | 状态 | 证据 |", "|---|---|---|---|---|---|"]
    for row in matrix:
        required = "是" if row["required"] else "确认是否适用"
        lines.append(f"| {row['layer']} | {required} | {row['requirement']} | {row['verification']} | {row['status']} | {row['evidence']} |")
    lines.extend(["", "> `status` 初始为 `pending`。Pi 应在验证后填写为 `passed`、`failed` 或 `n/a` 并补证据；开发环境业务验证暂未执行时可保留 `pending`，该状态只作软提醒，不阻塞任务完成。"])
    return "\n".join(lines) + "\n"


def _acceptance_matrix(item: WorkItem) -> list[dict]:
    if item.acceptance_matrix:
        try:
            matrix = json.loads(item.acceptance_matrix)
            if isinstance(matrix, list):
                return matrix
        except json.JSONDecodeError:
            pass
    return build_acceptance_matrix(item)


def prepare_acceptance_matrix(db: Session, item: WorkItem, project: Project) -> list[dict]:
    matrix = _acceptance_matrix(item)
    if not item.acceptance_matrix:
        item.acceptance_matrix = json.dumps(matrix, ensure_ascii=False)
    add_event(db, item.id, "acceptance_matrix_ready", "任务启动前已准备跨层验收矩阵", {"layers": [row["id"] for row in matrix]})
    package = work_package_path(item, project)
    if package and item.mode == "delivery":
        matrix_path = package / "验收矩阵.md"
        if not matrix_path.exists():
            matrix_path.write_text(acceptance_matrix_markdown(item), encoding="utf-8")
    return matrix


_ACCEPTANCE_LAYER_IDS = {
    "需求与范围": "scope",
    "平台/配置": "platform",
    "代码/服务": "code",
    "数据/数据库": "data",
    "运行时/业务": "runtime",
    "回归/交付证据": "evidence",
}


_ACCEPTANCE_STATUSES = {"passed", "failed", "n/a", "pending"}


def _read_acceptance_matrix_markdown(path: Path) -> dict[str, dict[str, str]]:
    if not path.is_file():
        return {}
    result: dict[str, dict[str, str]] = {}
    header_cols: tuple[int, int | None] | None = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        layer_id = next(
            (
                layer_id
                for name, layer_id in _ACCEPTANCE_LAYER_IDS.items()
                if cells[0].startswith(layer_id) or name in cells[0]
            ),
            None,
        )
        if not layer_id:
            if "状态" in cells:
                header_cols = (
                    cells.index("状态"),
                    next((i for i, cell in enumerate(cells) if "证据" in cell), None),
                )
            continue
        if header_cols:
            status_col, evidence_col = header_cols
        else:
            # 无表头时退回启发式：首个状态值单元格为状态，其余情况下最后一格为证据
            status_col = next((i for i, cell in enumerate(cells) if i and cell in _ACCEPTANCE_STATUSES), None)
            evidence_col = len(cells) - 1 if status_col is not None and status_col != len(cells) - 1 else None
        if status_col is None or status_col >= len(cells) or cells[status_col] not in _ACCEPTANCE_STATUSES:
            continue
        evidence = cells[evidence_col] if evidence_col is not None and evidence_col < len(cells) else ""
        result[layer_id] = {"status": cells[status_col], "evidence": evidence}
    return result


def backfill_acceptance_matrix(db: Session, item: WorkItem, project: Project, result_summary: str | None = None) -> list[dict]:
    matrix = _acceptance_matrix(item)
    package = work_package_path(item, project)
    updates = _read_acceptance_matrix_markdown(package / "验收矩阵.md") if package else {}
    changed = 0
    for row in matrix:
        update = updates.get(row.get("id"))
        if not update:
            continue
        if row.get("status") != update["status"] or row.get("evidence") != update["evidence"]:
            row["status"] = update["status"]
            row["evidence"] = update["evidence"]
            changed += 1
    item.acceptance_matrix = json.dumps(matrix, ensure_ascii=False)
    if package and (package / "验收矩阵.md").is_file() and not updates:
        add_event(db, item.id, "warning", "验收矩阵.md 存在但未解析出任何层状态，复核页矩阵仍为 pending，请人工核对该文件")
    add_event(
        db,
        item.id,
        "acceptance_matrix_backfilled",
        f"任务完成时已回填跨层验收矩阵（同步 {changed} 层）",
        {"source": str(package / "验收矩阵.md") if package else "none", "updated_layers": changed},
    )
    return matrix


def acceptance_matrix_prompt(item: WorkItem) -> str:
    lines = ["跨层验收矩阵（确认各层适用性并更新状态，复用已有证据，不为矩阵扩展验证范围）："]
    for row in _acceptance_matrix(item):
        required = "必检" if row["required"] else "确认适用性"
        lines.append(f"- [{row['id']}] {row['layer']}（{required}）：{row['requirement']} 验证：{row['verification']}")
    return "\n".join(lines)


def add_event(db: Session, work_item_id: str, kind: str, message: str, payload: dict | None = None) -> None:
    db.add(
        TaskEvent(
            work_item_id=work_item_id,
            kind=kind,
            message=message,
            payload=json.dumps(payload, ensure_ascii=False) if payload else None,
        )
    )


def _git(repo: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"Git 命令执行失败：{exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "未知错误").strip()
        raise ValueError(f"Git {' '.join(args)} 失败：{detail[:2000]}")
    return result.stdout.strip()


def _review_baseline(db: Session, item: WorkItem) -> dict:
    event = (
        db.query(TaskEvent)
        .filter(TaskEvent.work_item_id == item.id, TaskEvent.kind == "review_baseline")
        .order_by(TaskEvent.id)
        .first()
    )
    if event is None or not event.payload:
        raise ValueError("缺少任务执行前 Git 基线，不能自动提交")
    try:
        return json.loads(event.payload)
    except json.JSONDecodeError as exc:
        raise ValueError("任务执行前 Git 基线无效，不能自动提交") from exc


def queue_git_delivery(db: Session, item: WorkItem, project: Project) -> None:
    other_active = (
        db.query(WorkItem)
        .filter(
            WorkItem.project_id == item.project_id,
            WorkItem.id != item.id,
            WorkItem.status.in_(ACTIVE_PROJECT_STATUSES),
        )
        .first()
    )
    if other_active:
        raise ValueError(f"同项目任务《{other_active.title}》仍在执行或复核，不能自动提交")

    current_review = latest_review(db, item.id)
    current_run = db.get(ExecutionRun, current_review.run_id) if current_review else None
    if current_run:
        conflicting_run = (
            db.query(ExecutionRun)
            .join(WorkItem, WorkItem.id == ExecutionRun.work_item_id)
            .filter(
                WorkItem.project_id == item.project_id,
                WorkItem.id != item.id,
                ExecutionRun.started_at <= datetime.now().astimezone(),
                (ExecutionRun.ended_at.is_(None) | (ExecutionRun.ended_at >= current_run.started_at)),
            )
            .first()
        )
        if conflicting_run:
            raise ValueError("本任务执行期间同项目还有其他任务运行，不能安全区分 Git 改动")

    baseline = _review_baseline(db, item)
    title = " ".join(item.title.split())
    message = f"#{item.external_id} {title}" if item.external_id else title
    item.next_prompt = f"""人工复核已通过，本轮仅执行 Git 提交并推送，不再开发或重新复核。
此前开发阶段的“不提交、不推送”限制在本轮被用户授权覆盖。
项目目录：{project.repo_path}
任务：{item.title}
提交信息：{message}
任务启动前 Git 基线：{json.dumps(baseline, ensure_ascii=False)}
复核改动文件：{item.changed_files or '请结合当前会话和 Git diff 确认'}
已通过复核的报告：{item.result_summary or ''}

逐仓库检查 git status、git diff 和 git diff --cached，结合原任务上下文区分本任务改动与既有改动。
允许仓库存在既有暂存或未暂存文件；保留无关文件的工作区和暂存状态，只提交本任务相关内容。
测试文件默认不提交：排除 tests/、test/、__tests__/ 目录，以及 test_*、*_test、*.test.*、*.spec.*、*Test、*Tests、*TestCase 文件；即使这些文件有本轮改动，也保留在工作区，不纳入提交。
禁止 git add -A、无路径的 git commit、reset --hard、clean、强推、合并、部署或更新 Redmine。
有无关暂存文件时可使用 git commit --only -- <本任务路径>；同文件混有无关改动时按 hunk 隔离，无法安全区分才请求用户。
推送到当前分支上游；无上游时使用 origin 的同名分支。失败时如实报告，不得声称完成。
重试时先检查已创建的提交和远端，避免重复提交；已提交但未推送时只重试推送。
完成报告列出提交、推送结果及保留的既有文件，最后单独输出一行：
GIT_DELIVERY_RESULT={{"repositories":[{{"path":"相对项目目录的仓库路径，根仓库用 .","commit":"完整提交 SHA"}}]}}
只有全部相关仓库推送成功才输出此行；没有可提交内容时说明原因，不要输出成功标记。
"""
    item.status = "queued"
    item.error = None


def pending_git_delivery(db: Session, item: WorkItem) -> dict | None:
    review = latest_review(db, item.id)
    if review is None or review.status != "publishing":
        return None
    event = db.query(TaskEvent).filter_by(work_item_id=item.id, kind="git_delivery_requested").order_by(desc(TaskEvent.id)).first()
    return json.loads(event.payload) if event else None


def _is_test_file_path(path: str) -> bool:
    parts = Path(path).parts
    if any(part.casefold() in {"test", "tests", "__tests__"} for part in parts[:-1]):
        return True
    name = parts[-1].casefold()
    stem = Path(name).stem
    return (
        name.startswith("test_")
        or stem.endswith("_test")
        or ".test." in name
        or ".spec." in name
        or stem.endswith(("test", "tests", "testcase"))
    )


def finish_git_delivery(db: Session, item: WorkItem, project: Project, report: str) -> None:
    request = pending_git_delivery(db, item)
    if request is None:
        raise ValueError("未找到 Git 提交请求")
    match = re.search(r'^GIT_DELIVERY_RESULT=(.+)$', report, re.MULTILINE)
    try:
        repositories = json.loads(match.group(1))["repositories"] if match else []
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError("Agent 未返回有效的 Git 提交推送结果") from exc
    if not isinstance(repositories, list) or not repositories:
        raise ValueError("Agent 未确认 Git 提交推送成功，请检查执行记录后重试")
    from services.pi_workbench_service import _review_repositories

    allowed = {repo.resolve() for repo in _review_repositories(project.repo_path)}
    verified = []
    for entry in repositories:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise ValueError("Agent 返回的 Git 仓库路径无效")
        repo = (Path(project.repo_path) / entry["path"]).resolve()
        commit = entry.get("commit")
        if repo not in allowed or not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40,64}", commit):
            raise ValueError("Agent 返回的 Git 仓库或提交无效")
        if _git(repo, "rev-parse", "HEAD") != commit:
            raise ValueError("Agent 返回的提交与仓库 HEAD 不一致")
        committed_files = _git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", commit).splitlines()
        test_files = [path for path in committed_files if _is_test_file_path(path)]
        if test_files:
            raise ValueError(f"Agent 提交包含测试文件，未完成交付：{', '.join(test_files[:20])}")
        branch = _git(repo, "symbolic-ref", "--short", "HEAD")
        remote = _git(repo, "config", f"branch.{branch}.remote")
        ref = _git(repo, "config", f"branch.{branch}.merge")
        if remote == "." or not ref.startswith("refs/heads/"):
            raise ValueError("Git 分支没有有效的远端上游")
        remote_head = _git(repo, "ls-remote", "--exit-code", remote, ref).split()
        if not remote_head or remote_head[0] != commit:
            raise ValueError("远端尚未包含 Agent 返回的提交")
        verified.append(entry)
    for entry in verified:
        add_event(db, item.id, "git_push_completed", f"Agent 已提交并推送 [{entry['path']}] {entry['commit'][:12]}", entry)
    item.next_prompt = None
    item.status = "review"
    approve_review(db, item, ReviewApprove(
        resolution_notes=request["resolution_notes"], hours=request["hours"],
        resolve_redmine=request["resolve_redmine"],
    ))


def create_project(db: Session, payload: ProjectCreate) -> Project:
    repo_path = Path(payload.repo_path).expanduser().resolve()
    if not repo_path.is_dir():
        raise ValueError(f"项目目录不存在: {repo_path}")
    if db.query(Project).filter(Project.name == payload.name.strip()).first():
        raise ValueError("项目名称已存在")
    project = Project(
        name=payload.name.strip(),
        repo_path=str(repo_path),
        redmine_project_id=payload.redmine_project_id.strip() if payload.redmine_project_id else None,
        color=payload.color,
    )
    db.add(project)
    db.commit()
    db.refresh(project)
    return project


def create_project_from_template(db: Session, payload: ProjectTemplateCreate) -> Project:
    name = payload.name.strip()
    directory_name = payload.directory_name.strip()
    if db.query(Project).filter(Project.name == name).first():
        raise ValueError("项目名称已存在")
    if not NEW_DEV_PROJECT_COMMAND.is_file():
        raise ValueError(f"项目创建命令不存在: {NEW_DEV_PROJECT_COMMAND}")

    try:
        result = subprocess.run(
            [str(NEW_DEV_PROJECT_COMMAND), directory_name, payload.project_type],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("项目创建超时") from exc
    if result.returncode:
        raise ValueError((result.stderr or result.stdout or "项目创建失败").strip())

    return create_project(
        db,
        ProjectCreate(
            name=name,
            repo_path=str(NEW_DEV_PROJECT_ROOT / directory_name),
            redmine_project_id=payload.redmine_project_id,
            color=payload.color,
        ),
    )


def create_work_item(db: Session, payload: WorkItemCreate) -> WorkItem:
    project = db.get(Project, payload.project_id)
    if project is None or not project.active:
        raise ValueError("项目不存在或已停用")

    issue = None
    if payload.redmine_issue_id:
        duplicate = (
            db.query(WorkItem)
            .filter(
                WorkItem.project_id == project.id,
                WorkItem.external_id == payload.redmine_issue_id,
                WorkItem.status != "done",
            )
            .first()
        )
        if duplicate:
            raise ValueError(f"Redmine #{payload.redmine_issue_id} 已在工作台中")
        from services.redmine_service import fetch_issue

        issue = fetch_issue(payload.redmine_issue_id)

    title = (issue or {}).get("subject") or (payload.title or "").strip()
    if not title:
        raise ValueError("本地任务必须填写标题")
    description = str(issue.get("description") or "") if issue is not None else payload.description.strip()
    prompt = payload.prompt.strip() if payload.prompt else None
    if issue and payload.description.strip():
        prompt = payload.description.strip()
    mode = payload.mode or ("delivery" if issue else "investigate")
    if mode not in WORK_ITEM_MODES:
        raise ValueError("任务模式无效")
    if payload.executor == "rclaude" and mode != "investigate":
        raise ValueError("rClaude 当前只支持探索排查任务")
    item = WorkItem(
        id=new_id(),
        project_id=project.id,
        title=title,
        description=description,
        source_type="redmine" if issue else "local",
        external_id=payload.redmine_issue_id,
        source_snapshot=json.dumps(issue, ensure_ascii=False) if issue else None,
        status="queued",
        mode=mode,
        executor=payload.executor,
        reviewer_enabled=payload.reviewer_enabled,
        priority=payload.priority,
        module_key=normalize_module_key(payload.module_key),
        prompt=prompt,
    )
    item.acceptance_matrix = json.dumps(build_acceptance_matrix(item), ensure_ascii=False)
    db.add(item)
    # TaskEvent has only the foreign-key ID, so flush the parent before adding it.
    db.flush()
    add_event(db, item.id, "created", "任务已加入待执行队列")
    db.commit()
    db.refresh(item)
    return item


# 排查类措辞：任务票面在问因果（排查/为什么/是否…导致），改动前必须先证根因（8-22 复盘建议③，源自 3a840699 邮件附件任务被回退）
DIAGNOSTIC_WORDING_RE = re.compile(r"排查|为什么|为何|什么原因|是否.{0,12}导致|定位(?:问题|原因|根因)|查明|根因")

# 克隆/定制类措辞：整页复制或模块定制的最高频驳回是搬运不全（8-28 复盘，源自新加坡 7000 系列 5b8b6706/d625a208 按钮、导入模板、必填标记漏搬）
CLONE_WORDING_RE = re.compile(r"定制|克隆|照搬|仿照|(?:页面|模块|表单|列表|菜单)[^，。\n]{0,8}复制|复制[^，。\n]{0,8}(?:页面|模块|表单|列表|菜单)")


def build_task_prompt(item: WorkItem, project: Project, codex_escalation: str | None = None, *, reuse_context: bool = False) -> str:
    reviewer_guidance = (
        "本任务启用独立 Reviewer：完成报告前只调用一次 reviewer；仅 reviewer 报阻断且完成修复后才可二次调用，未完成不得写成已复核。"
        if item.reviewer_enabled is not False else
        "本任务已关闭独立 Reviewer：不要调用 reviewer，也不要委派其他 Agent 代做独立复核。由主 Agent 完成 Standards / Spec 双轴自检和必要验证，报告注明独立复核未启用，再交人工验收。此任务选择覆盖通用流程中的强制 reviewer 要求。"
    )
    if work_item_mode(item) == "investigate" and item.reviewer_enabled is not False:
        reviewer_guidance = "本任务保留独立 Reviewer 选项；探索排查按原只读流程执行，无需额外启动 reviewer，升级为普通变更后才执行独立复核。"
    reviewer_contract_guidance = (
        "reviewer 不得仅因 `runtime=pending` 驳回任务；复核结束固定输出 `STANDARDS_STATUS`、`SPEC_STATUS`、`RUNTIME_STATUS`、`BLOCKERS`、`REVIEW_STATUS=completed`，Standards/Spec 分别报告，已有验证证据直接引用，有疑点再补跑，reviewer 按当前 `behavior_revision` 复核。"
        if item.reviewer_enabled is not False else
        "主 Agent 自检的 Standards/Spec 结论分别简述，验证明细引用已有证据，不得声称独立复核通过。"
    )
    reviewer_delivery_guidance = (
        "Reviewer 对当前 JSON、diff 和证据作 Standards/Spec 独立检查；返回后工作台自动补入结论"
        if item.reviewer_enabled is not False else
        "主 Agent 对当前 JSON、diff 和证据作 Standards/Spec 自检，在 report.standards/spec 分别记录；工作台注明独立复核未启用"
    )
    if reuse_context:
        diagnosis = f"\n\n只读协助诊断结论：\n{codex_escalation}" if codex_escalation else ""
        return f"""继续当前 Agent Workbench 任务（{item.id}：{item.title}），沿用本会话的原始需求、执行约束和交付要求。

{reviewer_guidance}

本轮补充要求：
{item.next_prompt or '检查当前进度，继续完成原任务，并重新验证可能中断的操作。'}{diagnosis}

针对本轮意见检查当前改动并完成修复，不要从头重复已完成的探查；已有结论和知识依据仍适用时直接复用，出现新问题再补充取证。
本轮属于续跑/返工：若上轮同一症状再次出现，先在 `{RESULT_FILE}` 增加 failure_evidence（症状、真实观察、证据来源、假设、决策），并取得支持新方案的新证据；没有新证据不得只替换 ID、store、查询接口或解包方式继续试错。行为逻辑确有变化时递增 behavior_revision；仅补文档、补证据、需求澄清未改行为或重复同一验证不递增。行为版本边界按下方交付契约执行。
保留已满足的需求，回归本轮修复及受影响链路，更新原工作包中的验证、验收状态和完成报告；仅剩人工验证时写清步骤与预期结果后交回复核。
知识检索沿用当前轻量策略：复用已核对的知识，不重新做开工探查。只有出现新的具体对象或问题才直接 knowledge_search 一次，回读最相关的 1–2 篇实体页；没有具体入口、字段或业务约束增量就停止，转当前代码/配置调查。仅需跨页归纳且直接查询不足时才用 knowledge_scout，超时或失败不重试同一问题。
逐项更新工作包 `{RESULT_FILE}` 中的需求入口、对象、改动与证据；保留预置条目，平台变更按 target 更新，业务未实跑保持 pending。真实通过的 evidence 必须以 `runtime:` 或 `business:` 开头，明确真实入口、输入和结果；静态回读、离线测试只能保持 pending。开发环境账号和数据可用时应优先完成真实验证；因账号、数据、权限或环境原因无法验证时，记录原因、步骤和预期即可。
完成报告由 prepare_delivery 从 JSON 自动生成，只留改动、验证、待办（如有）、证据，不写交付状态行。更新 `{RESULT_FILE}` 的 report.change/verification/todo 三段短结论，关闭独立 Reviewer 时另写 report.standards/spec 自检；不再手写或修补报告正文。未部署或业务待验只在 todo 简述必要动作和原因，详细步骤留 runtime.evidence。`runtime=pending` 不得写成业务通过，也不得仅因 pending 阻塞复核或任务完成。收尾只回复必要待办和工作包位置，不复述报告。原有禁止提交、推送、合并、部署及更新 Redmine 状态或登记工时的约束继续有效。
    `{RESULT_FILE}` 中 `runtime.method` 只能填写 `none`、`api`、`business`、`manual`；`failure_evidence` 必须是包含 `symptom`、`observed`、`source`、`decision` 的对象数组，详细说明放到对应文本字段。
"""
    source = f"Redmine 工单 #{item.external_id}" if item.external_id else "本地任务"
    if item.external_id:
        task_context = f"Redmine 工单描述：\n{item.description or '无'}"
        if item.prompt:
            task_context += f"\n\n用户补充说明：\n{item.prompt}"
    else:
        task_context = item.prompt or item.description or item.title
    continuation = f"\n\n复核补充要求：\n{item.next_prompt}" if item.next_prompt else ""
    escalation_context = f"\n\n只读协助诊断结论：\n{codex_escalation}" if codex_escalation else ""
    acceptance_context = acceptance_matrix_prompt(item)
    # next_prompt 非空=续跑轮（复核驳回/恢复），但不保证同 session（上下文污染重启会换新 session），措辞用条件式
    knowledge_search_step = (
        "① 本轮为继续执行：此前轮次的结论与读页可复用为线索；再次采用前核对页面当前状态、内容版本和适用范围；只有新的具体对象或问题才直接 `knowledge_search` 一次，不要对已答问题重复探查；"
        if item.next_prompt
        else "① 默认由主 Agent 围绕当前对象和行为直接 `knowledge_search` 一次；小任务不启动开工探查子代理；"
    )
    knowledge_context = (
        "知识库：工作台不会预先注入或代替你匹配知识页。涉及客户实例或平台知识时，先遵守 AGENTS.md 的域判断，按三步走："
        + knowledge_search_step +
        "② 回读最相关的 1–2 篇实体页；没有具体入口、字段或业务约束增量就停止检索，明确未找到直接依据，转当前代码/配置调查，不为凑采用记录回读类比页。"
        "对同一问题，已有结果且没有新问题或新证据时停止重复查询；只在出现新的具体对象或问题时补查，不换词反复搜索。"
        "③ 只有需要跨页归纳既有设计、且直接查询不能回答一个明确问题时才调用 `knowledge_scout`；未命中不是自动升级理由。探查预算为 60 秒、最多 4 次搜索；超时或失败不重试同一问题，转当前代码/配置调查。"
        "scout 结论或候选片段只是线索，实际采用某页影响结论或实现前，必须自己用 `knowledge_read` 回读原文（探查子代理读过的不算数），再调用 `knowledge_adopt` 记录依据；scout 证据标为 analogy 的页只是其他地区/对象的类比线索，默认不回读采用，确需借鉴时在 reason 写明为何适用于本任务对象。"
        "查询与回读返回 status、verified_on、applies_to、superseded_by：retired 停止采用并跟进替代来源；review_sources/review 仅作假设，记录线索时传 usage=clue；legacy 表示尚未治理，具体操作须先核对当前代码、配置或接口；active 仍须核对实例/环境/版本，unknown 不等于通用。"
        "采用时尽量传 section 和回读返回的 read_hash；reason 写明具体采用的结论、对本任务的影响及适用边界，区分排查线索与已确认根因。页面已变更时重新回读。"
        "Skill 不在知识查询范围内，仍按原有机制加载。知识页与 skill 正文不一致时一律以 skill 为准——带 #指针 标签的页口诀只是索引摘要，采用前按页内落点核对 skill 权威章节，不要拿口诀直接当结论。"
    )
    package = work_package_path(item, project)
    mode = work_item_mode(item)
    mode_guidance = {
        "investigate": "本轮为探索排查：只读定位、复现和验证，不得修改项目文件、数据库或 Fuyun 配置；fuyun_get 等取证输出保存到 /tmp。确需实施修改时，直接执行目标写操作，门禁会弹出「升级为普通变更」确认并自动初始化工作包——不要用 ask_workbench 请求升级或分配工作包，阻塞回复不会改变任务模式。",
        "change": f"本轮为普通变更：工作台负责 Git 基线和人工复核；不要求工作包三件套。涉及 Fuyun 写入时，证据必须写入 {package}/{_EVIDENCE_DIR}/。",
        "delivery": f"本轮为正式交付：工作台已初始化 {package}、{Path(_REPORT_FILE).stem}、任务结果和验收矩阵。只有一个人类可读的完成报告，由 prepare_delivery 从 `{RESULT_FILE}` 生成；验收矩阵也由工具生成。详细需求、方案、人工步骤和审计留在 JSON 与 evidence，不再手写长报告。独立复核按本任务的 Reviewer 选择执行。仅发生 Fuyun 写入或执行时补审计。",
    }[mode]
    diagnostic_source = " ".join(filter(None, [item.title, item.description, item.prompt]))
    if mode in ("change", "delivery") and DIAGNOSTIC_WORDING_RE.search(diagnostic_source):
        mode_guidance += (
            "任务措辞含排查/因果疑问：先根因后改动——动手修改前用证据（日志、复现、源码链路）锁定失败环节，"
            "并把根因结论与证据写进任务结果及 evidence；根因未证实时不得按猜测改实现，"
            "若不同根因对应不同改法且缺乏决定性证据，按上述上抛规则确认。"
        )
    if mode in ("change", "delivery") and CLONE_WORDING_RE.search(diagnostic_source):
        mode_guidance += (
            "任务措辞含页面克隆/模块定制：动手前先以源对象为基准枚举搬运全集，清单保存在任务结果或 evidence，报告只链接证据，不要求固定章节；"
            "逐项写「对象 → 搬/改/不搬 → 依据」。至少覆盖这些维度——菜单入口与按钮全集（含权限码）、"
            "表单栏位与必填标记、字段校验规则与事件绑定（长度/格式/字典/回车联动）、列表栏位与查询条件、"
            "导入导出模板（栏位与必填说明）、后端接口与数据表。定制要求改语义的对象（如必填改非必填、校验位数调整）"
            "归入「改」并确认源行为已被替换而非残留；「不搬」必须给依据，清单未覆盖上述维度视为未完成。"
        )
    return f"""你正在由 Agent Workbench 执行一个受控开发任务。

项目：{project.name}
代码目录：{project.repo_path}
模块：{item.module_key or '未指定（独占整个项目）'}
任务来源：{source}
任务标题：{item.title}
任务模式：{WORK_ITEM_MODE_LABELS[mode]}
工作包：{package or '无（只读探索任务）'}
任务内容：
{task_context}{continuation}{escalation_context}

{acceptance_context}

{knowledge_context}

{reviewer_guidance}

执行要求：
一、流程
1. 先只读预检需求、问题信号、实际生效链路和最小改动方案。根因与最小方案明确后，在当前任务模式与授权范围内直接执行修改，不要仅为确认方案请求用户；探索模式的写操作按其升级门禁处理（见「二、模式」）。
2. 动手前盘点与改动目标同构或共用的关联对象（共享调用方、成对对象、真实保存路径），并据此确定改动范围；不要等到收尾再补清单。判断导入/编排已有校验时扫描节点完整 SQL 和实际字段，不按节点名称或需求文字推断。
   有工作包时先读 `{RESULT_FILE}`：逐条将原始需求绑定到真实入口和实际对象，独立按钮、菜单父路径、导入与批量入口分别核对；每条填写 entry、target、change 和 status（covered/n/a，后者须写依据）。只有实际验证后才填 verification=passed 并附 evidence。
3. 涉及后端接口新增或变更时，动手前核对实际调用入口及发布依赖。新增接口必须有明确的触发入口（平台按钮/事件或调用方），完成报告写明入口。开发环境平台可直接调用本地后端接口，启动本地后端即可，无需部署：入口写入开发环境平台属于交付范围，写入后启动本地后端经该入口联调验证，无法启动时写明原因。仅当入口会作用于开发环境以外的环境且依赖未就绪时，才保留为待发布候选，不要提前激活会阻断现有业务的入口。
4. 只有缺少决定性信息、存在会显著改变实现或影响范围的多种解读，或目标对象冲突导致无法继续实施时，才通过工作台请求用户处理；不要把普通技术取舍上抛。提问开头必须先用一两句概述已完成的改动和当前卡点。
 5. 以下情形不得阻塞：① 改动已完成、仅剩人工验证或业务回归——开发环境验证可用时优先执行；无法验证时把原因、步骤、输入和预期结果写入 runtime.evidence 或 evidence，report.todo 简述必要待办；无工作包时在最终回复说明。有工作包时 `runtime` 保持 `pending`，交人工复核，不得写成业务通过，也不得仅因 pending 卡住任务；② 工作区存在非本任务产生的未跟踪或未提交文件——默认保留不动、只修改本任务相关文件，无需在报告逐个列出无关既有文件；仅有交付冲突时说明相关路径。

二、模式
{mode_guidance}

三、边界
- 不提交、不推送、不合并、不部署（本地启动后端联调不算部署），也不要更新 Redmine 状态或登记工时。
- 代码入口和符号已明确时直接定位；未知跨文件调用链才使用 code-scout。每次只派一个具体定位问题，给出目录/符号边界；找到入口与最小修改点即返回，最多 5 个关键文件。code-scout 的 3 分钟预算内返回阶段证据；超时后复用已有结果，只补查缺口，不原样重派。
- Git 只读检查逐条执行并限制输出，不要把 `git diff`、`git status` 等串成长 Bash 命令；工作台已设置 `GIT_OPTIONAL_LOCKS=0`，不得自行覆盖。长命令超时会中断 Git 并可能遗留锁文件。
- 首次需要验证时先短探测工具链、必要凭证是否配置和服务连接，再执行构建/测试。连接探针最多 5 秒，构建/测试单独设置合理超时并将输出保存为日志。失败后只有相关代码、参数或环境变化才重试；环境仍不可用时保留原因、人工步骤和 runtime=pending，实际功能失败按阻断项处理。
- 涉及 Fuyun、凭证与业务验证时，按 Pi 浮云流程指针读取相关规则，并遵守项目上下文和工具门禁；涉及浮云元数据或编排时，动手前另读 `{Path.home() / '.pi/agent/references/reviewer-fuyun.md'}`，核对其中适用的同构维度。

四、完成报告
- 报告只保留「改动、验证、待办（如有）、证据」，不写交付状态行。简单任务正文约200字；有工作包时只维护 `{RESULT_FILE}`，报告由 prepare_delivery 生成，不手写正文。无工作包时按相同格式回复。
- `{RESULT_FILE}` 的 report.change 概括行为变化，report.verification 简述实际验证范围及结果，report.todo 只写必要待办、未执行原因及实际风险；关闭独立 Reviewer 时在 report.standards/spec 分别写自检结论。每项一两句，不重复原始需求、对象清单、完整命令或失败过程。已有详细证据直接链接，不另整理历史。
- 同构对象仍须在动手前核对；有实际影响时把「对象 → 改/不改 → 理由」留在 requirements 或 evidence，报告仅概括必要影响，不要求同构章节，不扩查无关地区和入口。实际平台对象名称、ID、版本及属性只在 platform_changes 维护，Git代码和 work/ 文件不混入；保留 Fuyun 审计所需标记。
- 验证围绕本次改变的行为、直接受影响链路和必要边界，复用内容及环境仍适用的已有证据；没有新改动、失败或疑点，不重复跑已通过检查，不默认扩成全地区、全角色回归。平台写前备份、写后回读与真实失败取证仍按原规则执行。
- 人工待办只列本次实际未覆盖且必要的验证；详细步骤、输入、预期结果及未执行原因写入 runtime.evidence 或 evidence，report.todo 一句话概括动作和实际风险。已通过的检查不转抄成人工清单，未改变的权限和独立地区不默认要求重验。真实业务 API 已覆盖本次行为时可记录 runtime=passed，并注明页面/导出等具体未验证边界；未覆盖的需求仍须如实保留待验状态。
- 涉及后端接口时，在 JSON/evidence 记录实际调用入口及发布依赖；未部署或无法验证只在待办说明，不另列交付状态。平台回读通过不等于业务功能可用。
- 完成前逐项核验跨层验收矩阵。有工作包时将六层状态及证据写入 `{RESULT_FILE}` 的 acceptance 数组（id 为 scope/platform/code/data/runtime/evidence，status 为 pending/passed/failed/n/a，evidence 引用已有证据路径或结果字段，不重复抄写验证过程，不为凑六层新增测试）；runtime 层必须与 runtime.status 一致。prepare_delivery 自动生成 `验收矩阵.md`；无工作包时仅把必要缺口汇入待办，不额外生成矩阵。
 - 有工作包时补齐 `{RESULT_FILE}`，并保留系统预置的 `version`、`work_item_id`、requirements 的 `id`/`requirement`。行为版本从 1 开始；只有入口、参数解包、查询接口或 SQL、校验谓词、保存回调、新增业务规则等行为逻辑变化才递增 `behavior_revision`，补文档/证据、需求澄清未改行为或重复验证不递增；递增时必须补 `failure_evidence`。`platform_changes` 只写实际平台变更，`runtime` 记录运行时状态；真实入口、输入和结果明确以 `runtime:` 或 `business:` 开头才可填 `passed`，配置回读和离线测试只能保持 `pending`。`pending` 或有依据的 `n/a` 是开发环境业务验证软提醒，可进入人工复核并完成任务；只有实际功能失败、需求未覆盖或证据契约错误等硬问题才阻断。{reviewer_contract_guidance}

 - 每条 `platform_changes` 必须填写 `code`（实际 formCode/viewCode/编排编码，不能用 ID 代替），`code_path`（修改的 JSON 属性路径、SQL 节点或事件位置），`code_before`/`code_after`（实际修改的代码片段，只列相关 SQL/JS/配置差异，不贴完整对象）；新增对象修改前可为空。无代码变更时填写配置值前后变化；无法取得的值留空并在 change 说明，不得猜测。
 - `{RESULT_FILE}` 的字段必须严格按结构化契约填写：`runtime.method` 只能是 `none`、`api`、`business`、`manual` 之一；`platform_changes[].status` 只能是 `applied` 或 `reverted`；详细说明写入对应的 `evidence`/`change` 字段。`failure_evidence` 必须是对象数组，每项都包含 `symptom`、`observed`、`source`、`decision`，可选 `hypothesis`。不要把说明句写进枚举字段，也不要把证据路径或整段文字直接写成数组元素。字段和证据路径统一交 prepare_delivery 校验，不再手动读回逐字段检查。示例：`{{"runtime":{{"status":"pending","method":"manual","evidence":"未部署；部署后输入样本123查询，应命中原单，步骤详见evidence/runtime-plan.md"}},"failure_evidence":[{{"symptom":"接口返回 500","observed":"实际请求返回 500","source":"evidence/runtime.json","hypothesis":"参数未解包","decision":"保留 pending 并补充回归"}}]}}`。

五、文档写作
工作包文档以 `{RESULT_FILE}` 为单一事实源，收尾集中更新 JSON；完成报告全文由工具维护，内容变化只更新 JSON。报告不复制需求表、平台对象明细或历史过程；保留 Fuyun 审计所需标记。
正式交付任务完成前调用 prepare_delivery（启用独立 Reviewer 时在其前调用；普通变更仅在需要工作包报告时使用）：统一校验需求身份、枚举及证据路径，生成短报告与验收矩阵；旧长报告首次转换时自动归档到 evidence。通过且交付内容未变化时不重复调用；只修正返回的具体错误，不再编写临时 finalize_result.py 或重复契约检查脚本。{reviewer_delivery_guidance}，工作台收尾时使用当前 JSON 和本轮复核更新报告及任务摘要。最终回复只给必要待办和工作包位置，不再复述报告。
"""


def build_rclaude_prompt(item: WorkItem, project: Project) -> str:
    source = f"Redmine 工单 #{item.external_id}" if item.external_id else "本地任务"
    if item.external_id:
        task_context = f"Redmine 工单描述：\n{item.description or '无'}"
        if item.prompt:
            task_context += f"\n\n用户补充说明：\n{item.prompt}"
    else:
        task_context = item.prompt or item.description or item.title
    return f"""你正在通过 Agent Workbench 使用 rclaude 执行远端探索排查。

项目：{project.name}
Mac 项目目录：{project.repo_path}
任务来源：{source}
任务标题：{item.title}
任务内容：
{task_context}

知识库不做预置召回；如需知识，先读知识库 `_design/knowledge-lifecycle.md`，再按当前项目 AGENTS.md 读取相关域索引和原文；先核对页首状态与适用范围，retired 跟进替代来源、review 仅作线索、无元数据按 legacy 核对当前代码/配置/接口。知识页与 skill 正文不一致时一律以 skill 为准——带 #指针 标签的页口诀只是索引摘要，按页内落点核对 skill 权威章节。本执行器未接入工作台知识查询轨迹。

这是只读排查任务：只做定位、读取、复现和验证，不修改项目文件、数据库、Fuyun 配置或远端环境；不提交、推送、部署或更新 Redmine。
完成后直接给出根因、证据、最小改动建议、已执行命令及结果、待人工确认项。若信息不足，明确缺少什么，不要等待工作台交互。
"""


def _work_package_report_text(item: WorkItem) -> str | None:
    if not item.work_package_path:
        return None
    report_path = Path(item.work_package_path) / _REPORT_FILE
    try:
        if report_path.is_file():
            return report_path.read_text(encoding="utf-8")
    except OSError:
        return None
    return None


def extract_fuyun_change_summary_for_item(item: WorkItem) -> str | None:
    # 新报告只含摘要，平台明细以 JSON 为准；旧报告仍兼容段落提取。
    report = _work_package_report_text(item)
    if report:
        structured = _fuyun_change_section(report.splitlines())
        if structured is not None:
            return structured or "无浮云平台变更。"
        if "<!-- workbench:delivery:start -->" in report and "<!-- workbench:delivery:end -->" in report:
            try:
                result = json.loads((Path(item.work_package_path) / RESULT_FILE).read_text(encoding="utf-8"))
                return platform_change_summary(result) or "无浮云平台变更。"
            except (OSError, ValueError, KeyError, TypeError):
                return "历史任务未记录结构化的浮云平台变更。"
        report_summary = extract_fuyun_change_summary(report)
        if report_summary and report_summary != "历史任务未记录结构化的浮云平台变更。":
            return report_summary
    return extract_fuyun_change_summary(item.result_summary)


def fuyun_change_summary_for_item(db: Session, item: WorkItem) -> str | None:
    """保留驳回续跑前报告中的平台变更，避免新报告覆盖历史变更摘要。"""
    summary = extract_fuyun_change_summary_for_item(item)
    if summary and summary not in {"历史任务未记录结构化的浮云平台变更。", "无浮云平台变更。"}:
        return summary
    reviews = (
        db.query(Review)
        .filter(Review.work_item_id == item.id)
        .order_by(desc(Review.created_at))
        .all()
    )
    for review in reviews:
        historical = extract_fuyun_change_summary(review.summary)
        if historical and historical not in {"历史任务未记录结构化的浮云平台变更。", "无浮云平台变更。"}:
            return historical
    return summary


def extract_fuyun_change_summary(result_summary: str | None) -> str | None:
    if not result_summary:
        return None
    lines = result_summary.splitlines()
    structured = _fuyun_change_section(lines)
    if structured is not None:
        return structured or "无浮云平台变更。"

    # 兼容早期报告：有实际 fuyun_write 证据，但只把变更写在“已完成/改动内容”段。
    if "fuyun_write" in result_summary.lower():
        legacy = _report_section(lines, {"已完成", "改动内容", "变更内容"})
        if legacy:
            return f"以下内容从完成报告兼容提取：\n{legacy}"

    # 兼容工作包报告中的平台落点段落：续跑报告可能只保留实现摘要，平台对象仍在工作包内。
    platform_context = _report_section(lines, {"代码与平台落点", "平台落点", "平台对象"})
    if platform_context:
        platform_lines = [line for line in platform_context.splitlines() if re.search(r"平台|表单|编排|弹框|节点|locale|View|view|Fuyun", line, re.IGNORECASE)]
        if platform_lines:
            return "以下内容从完成报告兼容提取：\n" + "\n".join(platform_lines)

    # 部分旧报告只写了 Fuyun 表模型属性，既没有结构化标题也没有工具名。
    legacy_context = _legacy_fuyun_context(lines)
    if legacy_context:
        return f"以下内容从完成报告兼容提取：\n{legacy_context}"
    return "历史任务未记录结构化的浮云平台变更。"


def _fuyun_change_section(lines: list[str]) -> str | None:
    headings = {"浮云平台变更", "平台变更", "本轮平台变更", "本轮追加的平台变更"}
    for index, line in enumerate(lines):
        heading = _fuyun_heading(line)
        if heading in headings or ("平台" in heading and "变更" in heading):
            section = []
            for next_line in lines[index + 1 :]:
                if _report_heading(next_line) or _plain_section_heading(next_line):
                    break
                section.append(next_line)
            return "\n".join(section).strip()
    return None


def _fuyun_heading(line: str) -> str:
    return _report_heading(line) or line.strip().strip("*").rstrip("：:").strip()


def _plain_section_heading(line: str) -> bool:
    heading = line.strip().strip("*").rstrip("：:").strip()
    return any(heading == prefix or heading.startswith(prefix) for prefix in {"验证结果", "验证", "改动内容", "变更内容", "遗留风险", "待人工验证"})


def _report_section(lines: list[str], headings: set[str]) -> str | None:
    start = None
    for index, line in enumerate(lines):
        if _report_heading(line) in headings:
            start = index + 1
            break
    if start is None:
        return None
    section = []
    for line in lines[start:]:
        if _report_heading(line):
            break
        section.append(line)
    return "\n".join(section).strip()


def _report_heading(line: str) -> str:
    stripped = line.strip()
    if stripped.startswith("#"):
        return stripped.lstrip("#").strip().strip("*").strip().rstrip("：:")
    if stripped.startswith("**") and stripped.endswith("**"):
        return stripped.strip("*").strip().rstrip("：:")
    return ""


def _legacy_fuyun_context(lines: list[str]) -> str | None:
    marker = next(
        (
            index
            for index, line in enumerate(lines)
            if "fuyun 表模型" in line.lower() or "浮云表模型" in line
        ),
        None,
    )
    if marker is None:
        return None

    start = max(0, marker - 3)
    while start < marker and not lines[start].strip():
        start += 1
    context = "\n".join(line for line in lines[start : marker + 1] if line.strip())
    return context or None


def latest_review(db: Session, item_id: str) -> Review | None:
    return db.query(Review).filter(Review.work_item_id == item_id).order_by(desc(Review.created_at)).first()


def pending_review_diagnosis(db: Session, item: WorkItem) -> TaskEvent | None:
    event = db.query(TaskEvent).filter_by(
        work_item_id=item.id, kind="codex_escalation_ready",
    ).order_by(desc(TaskEvent.id)).first()
    if event is None:
        return None
    deliveries = db.query(TaskEvent).filter_by(
        work_item_id=item.id, kind="codex_escalation_delivered",
    ).all()
    for delivery in deliveries:
        payload = json.loads(delivery.payload or "{}")
        if payload.get("diagnosis_event_id") == event.id and payload.get("session_id") == item.session_id:
            return None
    return event


def latest_review_escalation_context(db: Session, item_id: str) -> str | None:
    item = db.get(WorkItem, item_id)
    event = pending_review_diagnosis(db, item) if item else None
    if event is None:
        return None
    try:
        payload = json.loads(event.payload or "{}")
    except json.JSONDecodeError:
        return None
    summary = str(payload.get("summary") or "").strip()
    if not summary:
        return None
    artifact_path = str(payload.get("artifact_path") or "").strip()
    suffix = f"\n诊断文件：{artifact_path}" if artifact_path else ""
    return f"并行只读诊断结论（仅供对碰，Pi 是唯一写入者）：\n{summary}{suffix}"


def latest_blocker(db: Session, item_id: str) -> Blocker | None:
    return db.query(Blocker).filter(Blocker.work_item_id == item_id).order_by(desc(Blocker.created_at)).first()


def project_dict(project: Project) -> dict:
    return {
        "id": project.id,
        "name": project.name,
        "repo_path": project.repo_path,
        "redmine_project_id": project.redmine_project_id,
        "color": project.color,
        "active": project.active,
    }


def item_dict(db: Session, item: WorkItem, project: Project | None = None) -> dict:
    project = project or db.get(Project, item.project_id)
    mode = work_item_mode(item)
    blocker = latest_blocker(db, item.id)
    review = latest_review(db, item.id)
    result = task_result_summary(db, item)
    return {
        "id": item.id,
        "project_id": item.project_id,
        "project_name": project.name if project else "未知项目",
        "project_color": project.color if project else "#8e8e93",
        "title": item.title,
        "description": item.description,
        "supplemental_description": item.prompt if item.external_id else None,
        "attachments": item_attachments(item),
        "source_type": item.source_type,
        "external_id": item.external_id,
        "status": item.status,
        "mode": mode,
        "mode_label": WORK_ITEM_MODE_LABELS[mode],
        "reviewer_enabled": item.reviewer_enabled,
        "executor": work_item_executor(item),
        "executor_label": WORK_ITEM_EXECUTOR_LABELS[work_item_executor(item)],
        "priority": item.priority,
        "module_key": item.module_key,
        "work_package_path": str(work_package_path(item, project)) if project and item.work_package_path else None,
        "acceptance_matrix": _acceptance_matrix(item) if item.acceptance_matrix else None,
        "session_id": item.session_id,
        "result_summary": item.result_summary,
        "fuyun_change_summary": (platform_change_summary(result) if result else None) or fuyun_change_summary_for_item(db, item),
        "fuyun_changes": platform_change_details(result),
        "task_result": result,
        "business_verification": {
            "status": (result or {}).get("runtime", {}).get("status", "unknown"),
            "soft": (result or {}).get("runtime", {}).get("status", "unknown") in {"pending", "n/a", "unknown"},
        },
        "diff_summary": item.diff_summary,
        "changed_files": (item.changed_files or "").splitlines(),
        "error": item.error,
        "gateway_failure_count": db.query(TaskEvent).filter(TaskEvent.work_item_id == item.id, TaskEvent.kind == "gateway_error").count(),
        "created_at": item.created_at.isoformat(),
        "updated_at": item.updated_at.isoformat(),
        "blocker": blocker_dict(blocker) if blocker and blocker.status == "pending" else None,
        "review": review_dict(review) if review else None,
        "knowledge_usage": knowledge_usage_summary(db, item.id),
    }


def knowledge_usage_summary(db: Session, item_id: str) -> dict | None:
    events = db.query(TaskEvent).filter(TaskEvent.work_item_id == item_id, TaskEvent.kind.in_(["knowledge_query", "knowledge_read", "knowledge_adopted", "knowledge_scout"])).order_by(TaskEvent.id).all()
    if not events:
        return None
    scouts: list[dict] = []
    queries: list[dict] = []
    reads: list[dict] = []
    adopted: list[dict] = []
    for event in events:
        try:
            payload = json.loads(event.payload or "{}")
        except json.JSONDecodeError:
            payload = {}
        entry = {"at": event.created_at.isoformat(), **payload}
        if event.kind == "knowledge_scout":
            scouts.append(entry)
        elif event.kind == "knowledge_query":
            queries.append(entry)
        elif event.kind == "knowledge_read":
            reads.append(entry)
        else:
            adopted.append(entry)
    scout_queries_by_run: dict[str, int] = {}
    scout_reports_by_run: dict[str, int] = {}
    for query in queries:
        if query.get("actor") == "scout":
            key = str(query.get("run_id") or "")
            scout_queries_by_run[key] = scout_queries_by_run.get(key, 0) + 1
    for scout in scouts:
        key = str(scout.get("run_id") or "")
        scout_reports_by_run[key] = scout_reports_by_run.get(key, 0) + 1
    unclosed_scout_runs = [
        run_id for run_id, count in scout_queries_by_run.items()
        if count and not scout_reports_by_run.get(run_id)
    ]
    main_queries = [query for query in queries if query.get("actor", "main") == "main"]
    main_reads = [entry for entry in reads if entry.get("actor", "main") == "main"]
    adopted_paths = {str(entry.get("path") or "") for entry in adopted}
    analogy_paths = {
        str(evidence.get("path") or "")
        for scout in scouts
        for evidence in scout.get("evidence", [])
        if evidence.get("relevance") == "analogy" and evidence.get("path")
    }
    return {
        "scouts": scouts,
        "queries": queries,
        "reads": reads,
        "adopted": adopted,
        "unclosed_scout_runs": unclosed_scout_runs,
        "metrics": {
            "main_query_count": len(main_queries),
            "main_read_count": len(main_reads),
            "adopted_count": len(adopted_paths),
            "analogy_unadopted_count": len(analogy_paths - adopted_paths),
            "unclosed_scout_count": len(unclosed_scout_runs),
        },
    }


def item_attachments(item: WorkItem) -> list[dict]:
    if not item.source_snapshot:
        return []
    try:
        snapshot = json.loads(item.source_snapshot)
    except json.JSONDecodeError:
        return []
    attachments = snapshot.get("attachments") if isinstance(snapshot, dict) else None
    if not isinstance(attachments, list):
        return []
    return [
        {
            "id": attachment.get("id"),
            "filename": str(attachment.get("filename") or "附件"),
            "content_type": str(attachment.get("content_type") or "application/octet-stream"),
            "filesize": attachment.get("filesize"),
        }
        for attachment in attachments
        if isinstance(attachment, dict) and isinstance(attachment.get("id"), int)
    ]


def blocker_dict(blocker: Blocker) -> dict:
    return {
        "id": blocker.id,
        "method": blocker.method,
        "title": blocker.title,
        "message": blocker.message,
        "options": json.loads(blocker.options) if blocker.options else [],
        "status": blocker.status,
        "created_at": blocker.created_at.isoformat(),
    }


def review_dict(review: Review) -> dict:
    return {
        "id": review.id,
        "status": review.status,
        "summary": review.summary,
        "diff_text": review.diff_text,
        "feedback": review.feedback,
        "resolution_notes": review.resolution_notes,
        "hours": review.hours,
        "created_at": review.created_at.isoformat(),
    }


def latest_reviewer_snapshot(db: Session, item_id: str, run_id: str | None = None, behavior_revision: int | None = None) -> dict:
    item = db.get(WorkItem, item_id)
    if item is not None and item.reviewer_enabled is False:
        return {"execution_status": "skipped", "approval_status": "not_requested",
                "standards_status": None, "spec_status": None, "runtime_status": None,
                "blockers": None}
    event = db.query(TaskEvent).filter(
        TaskEvent.work_item_id == item_id,
        TaskEvent.kind.in_(["reviewer_completed", "reviewer_failed", "reviewer_timeout", "reviewer_blocked"]),
    ).order_by(desc(TaskEvent.id)).first()
    payload: dict = {}
    if event and event.payload:
        try:
            parsed = json.loads(event.payload)
            if isinstance(parsed, dict):
                payload = parsed
        except json.JSONDecodeError:
            payload = {}
    if (run_id and payload.get("run_id") != run_id) or (behavior_revision is not None and payload.get("behavior_revision", behavior_revision) != behavior_revision):
        event, payload = None, {}
    return {
        "execution_status": event.kind.removeprefix("reviewer_") if event else "unknown",
        "approval_status": "approved",
        "standards_status": payload.get("standards_status"),
        "spec_status": payload.get("spec_status"),
        "runtime_status": payload.get("runtime_status"),
        "blockers": payload.get("blockers"),
    }


def snapshot(db: Session) -> dict:
    projects = db.query(Project).filter(Project.active.is_(True)).order_by(Project.name).all()
    active_priority = case((WorkItem.status != "done", WorkItem.priority), else_=None)
    active_created_at = case((WorkItem.status != "done", WorkItem.created_at), else_=None)
    items = (
        db.query(WorkItem)
        .order_by(
            case((WorkItem.status == "done", 0), else_=1),
            desc(WorkItem.completed_at),
            desc(active_priority),
            desc(active_created_at),
            desc(WorkItem.id),
        )
        .limit(300)
        .all()
    )
    counts = {status: 0 for status in ["queued", "running", "blocked", "review", "done"]}
    serialized = []
    project_map = {project.id: project for project in projects}
    for item in items:
        board_status = item.status
        if board_status in {"failed", "sync_failed"}:
            board_status = "blocked"
        if board_status in counts:
            counts[board_status] += 1
        project = project_map.get(item.project_id)
        if project is None:
            project = db.get(Project, item.project_id)
            project_map[item.project_id] = project
        mode = work_item_mode(item)
        executor = work_item_executor(item)
        # 看板只传卡片字段，完整报告、复核 diff 和知识记录由详情接口按需加载。
        data = {
            "id": item.id,
            "project_id": item.project_id,
            "project_name": project.name if project else "未知项目",
            "project_color": project.color if project else "#8e8e93",
            "title": item.title,
            "description": (item.description or "")[:300],
            "attachments": item_attachments(item),
            "source_type": item.source_type,
            "external_id": item.external_id,
            "status": item.status,
            "mode": mode,
            "mode_label": WORK_ITEM_MODE_LABELS[mode],
            "reviewer_enabled": item.reviewer_enabled,
            "executor": executor,
            "executor_label": WORK_ITEM_EXECUTOR_LABELS[executor],
            "priority": item.priority,
            "module_key": item.module_key,
            "session_id": item.session_id,
            "result_summary": (item.result_summary or "")[:300],
            "error": (item.error or "")[:300],
            "created_at": item.created_at.isoformat(),
            "updated_at": item.updated_at.isoformat(),
        }
        data["board_status"] = board_status
        serialized.append(data)
    return {"projects": [project_dict(project) for project in projects], "items": serialized, "counts": counts}


def item_events(db: Session, item_id: str) -> list[dict]:
    events = list(reversed(db.query(TaskEvent).filter(TaskEvent.work_item_id == item_id).order_by(desc(TaskEvent.id)).limit(100).all()))
    restarted_run_ids = {
        run_id
        for (run_id,) in db.query(ExecutionRun.id)
        .filter(
            ExecutionRun.work_item_id == item_id,
            ExecutionRun.status == "interrupted",
            ExecutionRun.error == "工作台服务重启",
        )
        .all()
    }
    visible_events: list[TaskEvent] = []
    repeated_events: list[TaskEvent] = []
    pending_baseline: TaskEvent | None = None
    for event in events:
        if event.kind == "review_baseline":
            if pending_baseline:
                visible_events.append(pending_baseline)
            pending_baseline = event
            continue
        if event.kind == "started":
            payload = json.loads(event.payload) if event.payload else {}
            if payload.get("run_id") in restarted_run_ids:
                if pending_baseline:
                    repeated_events.append(pending_baseline)
                    pending_baseline = None
                repeated_events.append(event)
                continue
        if pending_baseline:
            visible_events.append(pending_baseline)
            pending_baseline = None
        visible_events.append(event)
    if pending_baseline:
        visible_events.append(pending_baseline)

    serialized = [
        {
            "id": event.id,
            "kind": event.kind,
            "message": event.message,
            "payload": json.loads(event.payload) if event.payload else None,
            "created_at": event.created_at.isoformat(),
        }
        for event in visible_events
    ]
    if repeated_events:
        serialized.append(
            {
                "id": f"service-recovery-{repeated_events[-1].id}",
                "kind": "service_recovery_repeated",
                "message": f"工作台服务重启期间的 {len(repeated_events) // 2} 次重复启动记录已折叠",
                "payload": {"event_count": len(repeated_events)},
                "created_at": repeated_events[-1].created_at.isoformat(),
            }
        )
    return sorted(serialized, key=lambda event: event["created_at"], reverse=True)


def update_module_key(db: Session, item: WorkItem, module_key: str | None) -> None:
    item.module_key = normalize_module_key(module_key)
    label = item.module_key or "未指定（独占整个项目）"
    add_event(db, item.id, "module_updated", f"模块锁已更新：{label}")
    db.commit()


def reject_review(db: Session, item: WorkItem, payload: ReviewReject) -> bool:
    if item.status != "review":
        raise ValueError("任务当前不在待复核状态")
    review = latest_review(db, item.id)
    if review is None:
        raise ValueError("未找到复核记录")
    feedback = payload.feedback.strip()
    cleanup_review_images(db)
    image_paths = save_review_images(db, review, item.id, payload.images)
    if image_paths:
        feedback += "\n\n复核截图（请使用 Read 工具查看）：\n" + "\n".join(str(path) for path in image_paths)
    now = datetime.now().astimezone()
    review.status = "rejected"
    review.feedback = feedback
    review.decided_at = now
    config = get_settings().workbench
    from services.codex_scout_service import review_escalation_label

    executor_label = review_escalation_label()
    rejected_count = db.query(Review).filter(Review.work_item_id == item.id, Review.status == "rejected").count()
    already_escalated = db.query(TaskEvent).filter(
        TaskEvent.work_item_id == item.id,
        TaskEvent.kind == "codex_escalation_started",
    ).first()
    needs_codex = (
        config.codex_escalation_enabled
        and rejected_count >= config.codex_escalation_rejection_threshold
        and already_escalated is None
    )
    diagnosis_context = latest_review_escalation_context(db, item.id)
    item.status = "queued"
    item.next_prompt = feedback
    item.error = None
    message = "复核未通过，Pi 已重新排队"
    if needs_codex:
        message += f"；并行启动 {executor_label} 只读诊断"
    elif diagnosis_context:
        message += "；已附带首次驳回后的备用诊断结论"
    add_event(db, item.id, "review_rejected", message, {"feedback": feedback})
    if needs_codex:
        add_event(db, item.id, "codex_escalation_started", f"首次复核驳回，Pi 已继续修复；并行启动 {executor_label} 只读诊断")
    db.commit()
    return needs_codex


def approve_review(db: Session, item: WorkItem, payload: ReviewApprove) -> None:
    if item.status not in {"review", "sync_failed"}:
        raise ValueError("任务当前不能通过复核")
    review = latest_review(db, item.id)
    if review is None:
        raise ValueError("未找到复核记录")

    notes = payload.resolution_notes.strip()
    if not notes:
        notes = f"已完成并验证：{item.title}" if item.external_id else item.result_summary or f"完成：{item.title}"
    hours = payload.hours if payload.resolve_redmine else None
    if payload.commit_and_push:
        project = db.get(Project, item.project_id)
        if project is None:
            raise ValueError("任务所属项目不存在")
        queue_git_delivery(db, item, project)
        review.status = "publishing"
        review.resolution_notes = notes
        review.hours = hours
        review.decided_at = datetime.now().astimezone()
        add_event(db, item.id, "git_delivery_requested", "复核通过，已排队交给 Agent 提交并推送代码", {
            "resolution_notes": notes, "hours": hours, "resolve_redmine": payload.resolve_redmine,
            "prompt": item.next_prompt,
            "continuation_prompt": item.next_prompt.replace(
                f"已通过复核的报告：{item.result_summary or ''}\n\n",
                "已通过复核的报告：见本会话开发完成报告及原工作包。\n\n", 1,
            ),
        })
        db.commit()
        return
    if item.external_id and payload.resolve_redmine:
        try:
            resolve_issue(item.external_id, notes, hours)
        except Exception as exc:
            item.status = "sync_failed"
            item.error = str(exc)
            review.resolution_notes = notes
            review.hours = hours
            add_event(db, item.id, "redmine_sync_failed", "复核已通过，但 Redmine 更新失败", {"error": str(exc)})
            db.commit()
            raise

    now = datetime.now().astimezone()
    review.status = "approved"
    review.resolution_notes = notes
    review.hours = hours
    review.decided_at = now
    item.status = "done"
    item.error = None
    item.completed_at = now
    message = "复核通过，任务已完成"
    if item.external_id and not payload.resolve_redmine:
        message += "；Redmine 保持原状态"
    result = task_result_summary(db, item) or {}
    runtime = result.get("runtime") or {}
    runtime_status = runtime.get("status", "unknown")
    add_event(
        db,
        item.id,
        "completed",
        message,
        {
            "completion_status": "completed",
            "redmine_resolved": bool(item.external_id and payload.resolve_redmine),
            "business_verification": runtime_status,
            "business_verification_soft": runtime_status in {"pending", "n/a", "unknown"},
            "business_verification_detail": {
                "status": runtime_status,
                "method": runtime.get("method", "none"),
                "evidence": runtime.get("evidence", ""),
            },
            "reviewer": latest_reviewer_snapshot(db, item.id),
            "task_result_issues": result.get("issues", []),
            "soft_warnings": result.get("soft_warnings", []),
        },
    )
    db.commit()


def retry_redmine_sync(db: Session, item: WorkItem) -> None:
    if item.status != "sync_failed" or not item.external_id:
        raise ValueError("任务当前没有可重试的 Redmine 同步")
    review = latest_review(db, item.id)
    if review is None:
        raise ValueError("未找到复核记录")
    add_event(db, item.id, "redmine_sync_retrying", "正在重试 Redmine 同步")
    approve_review(
        db,
        item,
        ReviewApprove(
            resolution_notes=review.resolution_notes or item.result_summary or "",
            hours=review.hours,
        ),
    )
