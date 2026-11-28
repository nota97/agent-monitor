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
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from contracts import CONTRACT
from logger import logger

from models.workbench import Blocker, ExecutionRun, Project, Review, ReviewImageArtifact, TaskEvent, WorkItem, WorkItemImportReceipt
from schemas import ProjectCreate, ProjectTemplateCreate, ReviewApprove, ReviewImage, ReviewReject, WorkItemCreate, WorkItemImport
from services.fuyun_snapshot_service import SNAPSHOT_EVENT_KINDS
from services.redmine_service import resolve_issue
from services.task_result_service import RESULT_FILE, platform_change_details, platform_change_summary, prepare_task_result, report_deliverables, task_result_summary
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
WORK_ITEM_MODES = {"investigate", "change", "delivery", "conversation"}
WORK_ITEM_MODE_LABELS = {
    "investigate": "探索排查",
    "change": "普通变更",
    "delivery": "正式交付",
    "conversation": "对话",
}
WORK_ITEM_EXECUTOR_LABELS = {"pi": "Pi", "codex": "Codex"}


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
    return item.executor if item.executor in WORK_ITEM_EXECUTOR_LABELS else "pi"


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
    lines = ["# 跨层验收矩阵", "", f"- 工作台任务：{item.id}", f"- 标题：{item.title}", "", "| 层 | 范围 | 验收要求 | 验证方式 | 状态 | 证据 |", "|---|---|---|---|---|---|"]
    for row in matrix:
        required = "任务相关" if row["required"] else "按实际改动"
        lines.append(f"| {row['layer']} | {required} | {row['requirement']} | {row['verification']} | {row['status']} | {row['evidence']} |")
    lines.extend(["", "> 矩阵是已有结论的索引，不是六项必做检查。仅更新本次实际涉及且已有证据的层；未记录层可保留 `pending`，不要求逐层补齐，也不因此新增测试或阻塞收尾。"])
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


def project_lock_filter():
    return WorkItem.status.in_(ACTIVE_PROJECT_STATUSES) & ~(
        (WorkItem.status == "review") & (WorkItem.mode == "conversation")
    )


def queue_git_delivery(db: Session, item: WorkItem, project: Project) -> None:
    other_active = (
        db.query(WorkItem)
        .filter(
            WorkItem.project_id == item.project_id,
            WorkItem.id != item.id,
            project_lock_filter(),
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
    item = _add_work_item(db, payload)
    db.commit()
    db.refresh(item)
    return item


def _add_work_item(db: Session, payload: WorkItemCreate) -> WorkItem:
    project = db.get(Project, payload.project_id)
    if project is None or not project.active:
        raise ValueError("项目不存在或已停用")

    conversation = payload.executor == "codex"
    if conversation and (payload.redmine_issue_id or payload.mode):
        raise ValueError("Codex 对话使用本地项目和独立的执行方式")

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
    if conversation and not (prompt or description):
        raise ValueError("请填写首条消息")
    mode = "conversation" if conversation else payload.mode or ("delivery" if issue else "investigate")
    if mode not in WORK_ITEM_MODES:
        raise ValueError("任务模式无效")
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
        reviewer_enabled=payload.reviewer_enabled and not conversation,
        priority=payload.priority,
        module_key=normalize_module_key(payload.module_key),
        prompt=prompt,
    )
    if not conversation:
        item.acceptance_matrix = json.dumps(build_acceptance_matrix(item), ensure_ascii=False)
    db.add(item)
    # TaskEvent has only the foreign-key ID, so flush the parent before adding it.
    db.flush()
    add_event(db, item.id, "created", "任务已加入待执行队列")
    return item


class WorkItemImportConflict(ValueError):
    pass


def _import_receipt(receipt: WorkItemImportReceipt, request_hash: str) -> dict:
    if receipt.request_hash != request_hash:
        raise WorkItemImportConflict("该批次编号已用于其他任务清单")
    return {"batch_key": receipt.batch_key, "items": json.loads(receipt.items_json)}


def import_work_items(db: Session, payload: WorkItemImport) -> dict:
    content = json.dumps(payload.model_dump(exclude={"batch_key"}), ensure_ascii=False, sort_keys=True)
    request_hash = hashlib.sha256(content.encode()).hexdigest()
    try:
        with db.begin():
            receipt = db.get(WorkItemImportReceipt, payload.batch_key)
            if receipt is not None:
                return _import_receipt(receipt, request_hash)

            receipt = WorkItemImportReceipt(batch_key=payload.batch_key, request_hash=request_hash, items_json="[]")
            db.add(receipt)
            db.flush()
            items = []
            for entry in payload.items:
                item = _add_work_item(db, WorkItemCreate(project_id=payload.project_id, **entry.model_dump()))
                items.append({"id": item.id, "title": item.title})
            receipt.items_json = json.dumps(items, ensure_ascii=False)
            return {"batch_key": payload.batch_key, "items": items}
    except IntegrityError:
        receipt = db.get(WorkItemImportReceipt, payload.batch_key)
        if receipt is None:
            raise
        return _import_receipt(receipt, request_hash)


def build_task_prompt(item: WorkItem, project: Project, codex_escalation: str | None = None, *, reuse_context: bool = False) -> str:
    if reuse_context:
        prompt = f"""继续当前任务 {item.id} / {item.title}。

【本轮反馈】
{item.next_prompt or '检查当前进度，继续完成原任务，并重新验证可能中断的操作。'}

保留已满足的需求，复用已有调查与证据，修复本轮问题并回归受影响链路；中断的操作先核对实际状态。
若新反馈或新证据与先前假设冲突，以最新事实与当前规则为准。"""
    else:
        mode = work_item_mode(item)
        package = work_package_path(item, project)
        if mode == "delivery" and package is None:
            raise ValueError("正式交付任务尚未初始化工作包")
        source = f"Redmine 工单 #{item.external_id}" if item.external_id else "本地任务"
        package_text = str(package) if package else ("无（只读探索任务）" if mode == "investigate" else "无（普通变更未分配工作包）")
        prompt = f"""你正在由 Agent Workbench 执行受控开发任务。

【任务上下文】
任务：{item.id} / {item.title}
项目：{project.name}
目录：{project.repo_path}
模块：{item.module_key or '未指定（独占整个项目）'}
来源：{source}
模式：{WORK_ITEM_MODE_LABELS[mode]}
工作包：{package_text}

【原始需求】
{item.description or item.prompt or item.title}"""
        if item.prompt and item.prompt != item.description:
            prompt += f"\n\n【用户补充】\n{item.prompt}"
        if item.next_prompt:
            prompt += f"\n\n【本轮复核反馈】\n{item.next_prompt}"
    if codex_escalation:
        prompt += f"\n\n【只读协助诊断：待核对线索】\n{codex_escalation}"
    return prompt + "\n"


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


def fuyun_change_rounds_for_item(db: Session, item: WorkItem) -> list[dict]:
    """从结果快照恢复每轮增量，继承的对象不重复算作本轮改动。"""
    reviews = db.query(Review).filter_by(work_item_id=item.id).order_by(Review.created_at, Review.id).all()
    rejected_at = [(review.decided_at or review.created_at).timestamp() for review in reviews if review.status == "rejected"]

    def round_at(moment: datetime) -> int:
        return 1 + sum(decided < moment.timestamp() for decided in rejected_at)

    run_rounds = {run.id: round_at(run.started_at)
                  for run in db.query(ExecutionRun).filter_by(work_item_id=item.id)}
    # 报告刷新可以晚于驳回，轮次以来源运行/复核为准。
    run_rounds.update({review.run_id: round_at(review.created_at) for review in reviews})
    events = db.query(TaskEvent).filter_by(work_item_id=item.id, kind="task_result").order_by(TaskEvent.id).all()
    previous, groups = {}, {}
    for event in events:
        payload = json.loads(event.payload)
        number = run_rounds.get(payload.get("run_id"), round_at(event.created_at))
        group = groups.setdefault(number, {"round": number, "changes": {}})
        for change in platform_change_details(payload):
            target = change["target"]
            if previous.get(target) != change:
                group["changes"][target] = change
            previous[target] = change

    audit_events = db.query(TaskEvent).filter(
        TaskEvent.work_item_id == item.id, TaskEvent.kind.in_(SNAPSHOT_EVENT_KINDS),
    ).order_by(TaskEvent.id)
    seen_audits = set()
    for event in audit_events:
        payload = json.loads(event.payload or "{}")
        run_id, target, audit_path, diff = (payload.get(key) for key in ("run_id", "target", "audit_path", "snapshot_diff"))
        if run_id not in run_rounds or not target or not diff or not audit_path or audit_path in seen_audits:
            continue
        seen_audits.add(audit_path)
        number = run_rounds[run_id]
        group = groups.setdefault(number, {"round": number, "changes": {}})
        change = group["changes"].setdefault(target, {
            "target": target, "name": target, "status": "已回读", "properties": [], "evidence": [],
        })
        change.setdefault("snapshot_diffs", []).append(diff)

    for review in reviews:
        number = run_rounds[review.run_id]
        if number in groups:
            continue
        summary = extract_fuyun_change_summary(review.summary)
        if summary and summary not in {"历史任务未记录结构化的浮云平台变更。", "无浮云平台变更。"}:
            groups[number] = {"round": number, "changes": {}, "summary": summary}
    if not any(group["changes"] or group.get("summary") for group in groups.values()):
        return []
    return [{**groups[number], "changes": list(groups[number]["changes"].values())}
            for number in sorted(groups, reverse=True)]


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
        "execution_profile": execution_escalation(db, item.id),
        "priority": item.priority,
        "module_key": item.module_key,
        "work_package_path": str(work_package_path(item, project)) if project and item.work_package_path else None,
        "acceptance_matrix": _acceptance_matrix(item) if item.acceptance_matrix else None,
        "session_id": item.session_id,
        "result_summary": item.result_summary,
        "fuyun_change_summary": (platform_change_summary(result) if result else None) or fuyun_change_summary_for_item(db, item),
        "fuyun_changes": platform_change_details(result),
        "fuyun_change_rounds": fuyun_change_rounds_for_item(db, item),
        "task_result": result,
        "deliverables": report_deliverables(result, work_package_path(item, project) if project else None),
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
    profile_payload = (
        db.query(TaskEvent.payload)
        .filter(TaskEvent.work_item_id == WorkItem.id, TaskEvent.kind == "execution_escalated")
        .order_by(desc(TaskEvent.id))
        .limit(1)
        .scalar_subquery()
    )
    rows = (
        db.query(WorkItem, profile_payload)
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
    for item, profile in rows:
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
            "execution_profile": json.loads(profile) if profile else {},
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

    serialized = []
    for event in visible_events:
        payload = json.loads(event.payload) if event.payload else None
        if payload and event.kind in SNAPSHOT_EVENT_KINDS:
            payload.pop("snapshot_diff", None)
        serialized.append({
            "id": event.id,
            "kind": event.kind,
            "message": event.message,
            "payload": payload,
            "created_at": event.created_at.isoformat(),
        })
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


def execution_escalation(db: Session, item_id: str) -> dict:
    event = db.query(TaskEvent).filter_by(work_item_id=item_id, kind="execution_escalated").order_by(TaskEvent.id.desc()).first()
    return json.loads(event.payload) if event else {}


def _review_execution_policy(db: Session, item: WorkItem, payload: ReviewReject) -> dict:
    previous = db.query(TaskEvent).filter_by(work_item_id=item.id, kind="review_rejected").order_by(TaskEvent.id.desc()).first()
    previous_payload = json.loads(previous.payload or "{}") if previous else {}
    failure_count = previous_payload.get("failure_count", 0)
    if payload.rejection_kind == "failure":
        failure_count = failure_count + 1 if payload.same_issue else 1
    profile = execution_escalation(db, item.id)
    level = profile.get("level", 0)
    config = get_settings().workbench
    if (payload.rejection_kind == "failure" and work_item_executor(item) == "pi"
            and getattr(config, "execution_escalation_enabled", True)):
        target_level = min(failure_count, 2)
        if target_level > level:
            profile = {"level": target_level, "thinking_level": "xhigh"}
            if target_level == 2:
                profile.update(provider=getattr(config, "execution_escalation_provider", "dces-gpt"),
                               model=getattr(config, "execution_escalation_model", "gpt-6-astra"))
            label = f"{profile['model']} / xhigh" if target_level == 2 else "原模型 / xhigh"
            add_event(db, item.id, "execution_escalated", f"同一问题第 {failure_count} 次功能驳回，主执行升级为 {label}", profile)
    return {"rejection_kind": payload.rejection_kind, "same_issue": payload.same_issue,
            "failure_count": failure_count, "execution_level": profile.get("level", 0)}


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
    execution_policy = _review_execution_policy(db, item, payload)
    config = get_settings().workbench
    executor_label = "Codex"
    rejected_count = db.query(Review).filter(Review.work_item_id == item.id, Review.status == "rejected").count()
    already_escalated = db.query(TaskEvent).filter(
        TaskEvent.work_item_id == item.id,
        TaskEvent.kind == "codex_escalation_started",
    ).first()
    needs_codex = (
        config.codex_escalation_enabled
        and payload.rejection_kind == "failure"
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
    add_event(db, item.id, "review_rejected", message, {"feedback": feedback, **execution_policy})
    if needs_codex:
        add_event(db, item.id, "codex_escalation_started", f"功能复核驳回，Pi 已继续修复；并行启动 {executor_label} 只读诊断")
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
