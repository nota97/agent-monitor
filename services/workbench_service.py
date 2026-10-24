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
from services.task_result_service import RESULT_FILE, platform_change_summary, prepare_task_result, task_result_summary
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
            report_path.write_text(
                f"# 完成报告\n\n- 工作台任务：{item.id}\n- 来源：{'Redmine #' + str(item.external_id) if item.external_id else '本地正式交付'}\n\n"
                "## 改动摘要\n\n- 待 Pi 补充改动落点、行为变化和业务效果。\n\n"
                "## 验证与复核\n\n- 在此记录验证命令、人工步骤、预期结果、Standards/Spec 结论和遗留风险。\n",
                encoding="utf-8",
            )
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
            "requirement": "沿真实入口验证成功、失败、边界和权限场景；无法实跑必须留下人工步骤。",
            "verification": "业务账号操作或可重复 API 探针，记录预期结果",
            "status": "pending",
            "evidence": "",
        },
        {
            "id": "evidence",
            "layer": "回归/交付证据",
            "required": True,
            "requirement": "汇总改动文件、审计、验证记录、遗留风险和人工验收项。",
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
    lines.extend(["", "> `status` 初始为 `pending`。Pi 必须在验证后填写为 `passed`、`failed` 或 `n/a`，并补证据路径。"])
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
    lines = ["跨层验收矩阵（启动前已生成，必须逐层核验并在交付文档中更新状态）："]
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
    if reuse_context:
        diagnosis = f"\n\n只读协助诊断结论：\n{codex_escalation}" if codex_escalation else ""
        return f"""继续当前 Agent Workbench 任务（{item.id}：{item.title}），沿用本会话的原始需求、执行约束和交付要求。

本轮补充要求：
{item.next_prompt or '检查当前进度，继续完成原任务，并重新验证可能中断的操作。'}{diagnosis}

针对本轮意见检查当前改动并完成修复，不要从头重复已完成的探查；已有结论和知识依据仍适用时直接复用，出现新问题再补充取证。
本轮属于续跑/返工：若上轮同一症状再次出现，先在 `{RESULT_FILE}` 增加 failure_evidence（症状、真实观察、证据来源、假设、决策），并取得支持新方案的新证据；没有新证据不得只替换 ID、store、查询接口或解包方式继续试错。行为逻辑确有变化时递增 behavior_revision；仅补文档、补证据、需求澄清未改行为或重复同一验证不递增。行为版本边界按下方交付契约执行。
保留已满足的需求，回归本轮修复及受影响链路，更新原工作包中的验证、验收状态和完成报告；仅剩人工验证时写清步骤与预期结果后交回复核。
逐项更新工作包 `{RESULT_FILE}` 中的需求入口、对象、改动与证据；保留预置条目，平台变更按 target 更新，回滚标 reverted，业务未实跑保持 pending。真实通过的 evidence 必须以 `runtime:` 或 `business:` 开头，明确真实入口、输入和结果；静态回读、离线测试只能保持 pending。完整人工步骤、输入和预期结果可带 pending 进入人工复核。
完成报告沿用原格式，突出本轮改动、验证结果和遗留项；`runtime=pending` 只能表示待人工复核，不得写成业务通过。原有禁止提交、推送、合并、部署及更新 Redmine 状态或登记工时的约束继续有效。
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
    knowledge_scout_step = (
        "① 本轮为继续执行：此前轮次的探查结论与读页若仍在会话上下文中直接复用；仅当复核意见或新发现引出新问题时才再起 `knowledge_scout`，不要对已答问题重复探查；"
        if item.next_prompt
        else "① 开工前把任务翻译成 1-2 个具体问题交给 `knowledge_scout` 探查（开放性问题——既有约定、已知坑、同类改动先例）；"
    )
    knowledge_context = (
        "知识库：工作台不会预先注入或代替你匹配知识页。涉及客户实例或平台知识时，先遵守 AGENTS.md 的域判断，按三步走："
        + knowledge_scout_step +
        "② 任务中出现已知实体锚点（表名/编码/接口名）时直接用 `knowledge_search` 查，不必再起探查；"
        "③ scout 结论或候选片段只是线索，实际采用某页影响结论或实现前，必须自己用 `knowledge_read` 回读原文（探查子代理读过的不算数），再调用 `knowledge_adopt` 记录依据；scout 证据标为 analogy 的页只是其他地区/对象的类比线索，默认不回读采用，确需借鉴时在 reason 写明为何适用于本任务对象。"
        "采用时尽量传 section 和回读返回的 read_hash；reason 写明具体采用的结论、对本任务的影响及适用边界，区分排查线索与已确认根因。页面已变更时重新回读。"
        "Skill 不在知识查询范围内，仍按原有机制加载。知识页与 skill 正文不一致时一律以 skill 为准——带 #指针 标签的页口诀只是索引摘要，采用前按页内落点核对 skill 权威章节，不要拿口诀直接当结论。"
    )
    package = work_package_path(item, project)
    mode = work_item_mode(item)
    mode_guidance = {
        "investigate": "本轮为探索排查：只读定位、复现和验证，不得修改项目文件、数据库或 Fuyun 配置；fuyun_get 等取证输出保存到 /tmp。确需实施修改时，直接执行目标写操作，门禁会弹出「升级为普通变更」确认并自动初始化工作包——不要用 ask_workbench 请求升级或分配工作包，阻塞回复不会改变任务模式。",
        "change": f"本轮为普通变更：工作台负责 Git 基线和人工复核；不要求工作包三件套。涉及 Fuyun 写入时，证据必须写入 {package}/{_EVIDENCE_DIR}/。",
        "delivery": f"本轮为正式交付：工作台已初始化 {package}、{Path(_REPORT_FILE).stem}、任务结果和验收矩阵。交付物只有一个人类可读的完成报告，以及 `{RESULT_FILE}`、`验收矩阵.md` 两个机器/状态文件；所有方案、验证、人工步骤和 Standards/Spec 结论合并写入完成报告。完成报告前只调用一次 reviewer；仅 reviewer 报阻断且完成修复后才可二次调用，未完成不得写成已复核。仅发生 Fuyun 写入或执行时补审计，否则记录无平台变更。",
    }[mode]
    diagnostic_source = " ".join(filter(None, [item.title, item.description, item.prompt]))
    if mode in ("change", "delivery") and DIAGNOSTIC_WORDING_RE.search(diagnostic_source):
        mode_guidance += (
            "任务措辞含排查/因果疑问：先根因后改动——动手修改前用证据（日志、复现、源码链路）锁定失败环节，"
            "并把根因结论与证据写进完成报告；根因未证实时不得按猜测改实现，"
            "若不同根因对应不同改法且缺乏决定性证据，按上述上抛规则确认。"
        )
    if mode in ("change", "delivery") and CLONE_WORDING_RE.search(diagnostic_source):
        mode_guidance += (
            "任务措辞含页面克隆/模块定制：动手前先以源对象为基准枚举搬运全集，完成报告必须包含独立的 `## 克隆对象清单` 段落，"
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

执行要求：
一、流程
1. 先只读预检需求、问题信号、实际生效链路和最小改动方案。根因与最小方案明确后，在当前任务模式与授权范围内直接执行修改，不要仅为确认方案请求用户；探索模式的写操作按其升级门禁处理（见「二、模式」）。
2. 动手前盘点与改动目标同构或共用的关联对象（共享调用方、成对对象、真实保存路径），并据此确定改动范围；不要等到收尾再补清单。判断导入/编排已有校验时扫描节点完整 SQL 和实际字段，不按节点名称或需求文字推断。
   有工作包时先读 `{RESULT_FILE}`：逐条将原始需求绑定到真实入口和实际对象，独立按钮、菜单父路径、导入与批量入口分别核对；每条填写 entry、target、change 和 status（covered/n/a，后者须写依据）。只有实际验证后才填 verification=passed 并附 evidence。
3. 涉及后端接口新增或变更时，动手前核对实际调用入口及发布依赖。新增接口必须有明确的触发入口（平台按钮/事件或调用方），完成报告写明入口。开发环境平台可直接调用本地后端接口，启动本地后端即可，无需部署：入口写入开发环境平台属于交付范围，写入后启动本地后端经该入口联调验证，无法启动时写明原因。仅当入口会作用于开发环境以外的环境且依赖未就绪时，才保留为待发布候选，不要提前激活会阻断现有业务的入口。
4. 只有缺少决定性信息、存在会显著改变实现或影响范围的多种解读，或目标对象冲突导致无法继续实施时，才通过工作台请求用户处理；不要把普通技术取舍上抛。提问开头必须先用一两句概述已完成的改动和当前卡点。
 5. 以下情形不得阻塞：① 改动已完成、仅剩人工验证或业务回归——有工作包时把步骤、输入和预期结果写入验证记录，`runtime` 保持 `pending`，完成报告只列待验证结论并引用，无工作包时在完成报告写全，然后交人工复核，不得写成业务通过；② 工作区存在非本任务产生的未跟踪或未提交文件——默认保留不动、只修改本任务相关文件，并在完成报告中列出这些既有文件。

二、模式
{mode_guidance}

三、边界
- 不提交、不推送、不合并、不部署（本地启动后端联调不算部署），也不要更新 Redmine 状态或登记工时。
- Git 只读检查逐条执行并限制输出，不要把 `git diff`、`git status` 等串成长 Bash 命令；工作台已设置 `GIT_OPTIONAL_LOCKS=0`，不得自行覆盖。长命令超时会中断 Git 并可能遗留锁文件。
- 涉及 Fuyun、凭证与业务验证时，按 Pi 浮云流程指针读取相关规则，并遵守项目上下文和工具门禁；涉及浮云元数据或编排时，动手前另读 `{Path.home() / '.pi/agent/references/reviewer-fuyun.md'}`，核对其中适用的同构维度。

四、完成报告
- 开头必须是三行「改动摘要」，让复核者一眼看清——第一行改动落点（改了哪些文件/平台对象，逐个列名），第二行行为变化（改前→改后），第三行业务效果（票面诉求如何被满足）；摘要之后再展开：改动内容、验证命令及结果、待人工验证清单（如有，逐条列结论并按文档规则引用验证记录）、遗留风险，供用户复核。
- 包含 `## 同构对象清单`，逐项写「对象 → 改/不改 → 理由」；确认无同构对象时写 `- 无（说明排查范围）`。
- 包含独立的 `## 浮云平台变更` 段落。有工作包时仅引用 `{RESULT_FILE}` 的 platform_changes，名称、ID、版本及属性只在该 JSON 维护；无工作包时在此写全实际平台变更。Git 代码、测试和 work/ 文件不得写入该段落；没有平台写入时写 `- 无（仅代码改动或只读排查）`。
- 涉及后端接口时，分别记录代码完成、平台配置写入、接口部署、业务验证四项状态，并写明调用入口；平台回读通过不等于业务功能可用。
- 完成前逐项更新跨层验收矩阵（有工作包时更新 `验收矩阵.md`，否则把矩阵状态写入完成报告）；不要手写召回编号复盘。
 - 有工作包时补齐 `{RESULT_FILE}`，并保留系统预置的 `version`、`work_item_id`、requirements 的 `id`/`requirement`。行为版本从 1 开始；只有入口、参数解包、查询接口或 SQL、校验谓词、保存回调、新增业务规则等行为逻辑变化才递增 `behavior_revision`，补文档/证据、需求澄清未改行为或重复验证不递增；递增时必须补 `failure_evidence`。`platform_changes` 只写实际平台变更，`runtime` 记录运行时状态；真实入口、输入和结果明确以 `runtime:` 或 `business:` 开头才可填 `passed`，配置回读和离线测试只能保持 `pending`。`pending` 若附完整人工步骤、输入和预期结果可进入人工复核，缺少人工计划则阻断。所有验证明细和 reviewer 的 Standards/Spec 结论写入完成报告，reviewer 按当前 `behavior_revision` 复核并写 `REVIEW_STATUS`。

五、文档写作
工作包文档坚持单一事实源与整段写入：需求入口、平台对象和验证状态以 `{RESULT_FILE}` 为准；所有人类可读的方案、验证、人工步骤、同构对象、平台变更和复核结论只写 `{_REPORT_FILE}`，不再拆分开发切片、验证记录和复核记录。每份文档攒齐内容后整段写入，单份文档编辑次数控制在 1-2 次，不要逐小节 edit 反复打磨。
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

知识库不做预置召回；如需知识，请按当前项目 AGENTS.md 自行读取相关域索引和原文。知识页与 skill 正文不一致时一律以 skill 为准——带 #指针 标签的页口诀只是索引摘要，按页内落点核对 skill 权威章节。本执行器未接入工作台知识查询轨迹。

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
    # 工作包完成报告文件是「浮云平台变更」段落的权威载体（执行要求写在文件里）；
    # 最终消息可能只是浓缩指针（RM-218650 实证），先读文件、再回退消息。
    report = _work_package_report_text(item)
    if report:
        structured = _fuyun_change_section(report.splitlines())
        if structured is not None:
            return structured or "无浮云平台变更。"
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
        "executor": work_item_executor(item),
        "executor_label": WORK_ITEM_EXECUTOR_LABELS[work_item_executor(item)],
        "priority": item.priority,
        "module_key": item.module_key,
        "work_package_path": str(work_package_path(item, project)) if project and item.work_package_path else None,
        "acceptance_matrix": _acceptance_matrix(item) if item.acceptance_matrix else None,
        "session_id": item.session_id,
        "result_summary": item.result_summary,
        "fuyun_change_summary": (platform_change_summary(result) if result else None) or fuyun_change_summary_for_item(db, item),
        "task_result": result,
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
    return {"scouts": scouts, "queries": queries, "reads": reads, "adopted": adopted}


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
        data = item_dict(db, item, project_map.get(item.project_id))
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
    add_event(db, item.id, "completed", message, {"redmine_resolved": bool(item.external_id and payload.resolve_redmine)})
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
