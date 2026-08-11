from __future__ import annotations

import json
import base64
import hashlib
import re
from datetime import timedelta
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from sqlalchemy import case, desc
from sqlalchemy.orm import Session

from models.workbench import Blocker, ExecutionRun, Project, Review, ReviewImageArtifact, TaskEvent, WorkItem
from schemas import ProjectCreate, ReviewApprove, ReviewImage, ReviewReject, WorkItemCreate
from services.redmine_service import resolve_issue
from settings import BASE_DIR, get_settings


ACTIVE_PROJECT_STATUSES = {"running", "blocked", "review", "sync_failed"}
REVIEW_IMAGE_DIR = BASE_DIR / "data" / "review-images"
_IMAGE_DATA_URL = re.compile(r"^data:(image/(?:png|jpeg|webp));base64,([A-Za-z0-9+/=]+)$")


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


def add_event(db: Session, work_item_id: str, kind: str, message: str, payload: dict | None = None) -> None:
    db.add(
        TaskEvent(
            work_item_id=work_item_id,
            kind=kind,
            message=message,
            payload=json.dumps(payload, ensure_ascii=False) if payload else None,
        )
    )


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
    description = (issue or {}).get("description") or payload.description.strip()
    item = WorkItem(
        id=new_id(),
        project_id=project.id,
        title=title,
        description=description,
        source_type="redmine" if issue else "local",
        external_id=payload.redmine_issue_id,
        source_snapshot=json.dumps(issue, ensure_ascii=False) if issue else None,
        status="queued",
        priority=payload.priority,
        module_key=normalize_module_key(payload.module_key),
        prompt=payload.prompt.strip() if payload.prompt else None,
    )
    db.add(item)
    # TaskEvent has only the foreign-key ID, so flush the parent before adding it.
    db.flush()
    add_event(db, item.id, "created", "任务已加入待执行队列")
    db.commit()
    db.refresh(item)
    return item


def build_task_prompt(item: WorkItem, project: Project, codex_escalation: str | None = None) -> str:
    source = f"Redmine 工单 #{item.external_id}" if item.external_id else "本地任务"
    task_context = item.prompt or item.description or item.title
    continuation = f"\n\n复核补充要求：\n{item.next_prompt}" if item.next_prompt else ""
    escalation_context = f"\n\nCodex 协助诊断结论：\n{codex_escalation}" if codex_escalation else ""
    return f"""你正在由 Agent Workbench 执行一个受控开发任务。

项目：{project.name}
代码目录：{project.repo_path}
模块：{item.module_key or '未指定（独占整个项目）'}
任务来源：{source}
任务标题：{item.title}
任务内容：
{task_context}{continuation}

    {escalation_context}

执行要求：
1. 先确认本任务需求。
2. 浮云读写统一使用 Pi 当前已注册的 `fuyun_*` 工具并遵守其门禁，工作台不重复定义具体写入协议。
3. 遇到其他权限、信息或环境阻塞时，明确请求用户处理，不要猜测绕过。
4. 不提交、不推送、不合并、不部署，也不要更新 Redmine 状态或登记工时。
5. 完成后说明：改动内容、验证命令及结果、遗留风险，供用户复核。
6. 完成报告必须包含独立的 `## 浮云平台变更` 段落。仅记录本任务实际写入浮云平台的表单、列表、对象或元数据，写清名称/编码、ID、版本变化和具体属性；Git 代码、测试和 work/ 文件不得写入该段落。没有平台写入时写 `- 无（仅代码改动或只读排查）`。
7. Codex 协助诊断仅提供第三次复核驳回后的排障证据，不替代也不重复 Pi 自身的 reviewer 流程。
"""


def extract_fuyun_change_summary(result_summary: str | None) -> str | None:
    if not result_summary:
        return None
    lines = result_summary.splitlines()
    start = None
    for index, line in enumerate(lines):
        heading = line.strip().lstrip("#").strip().strip("*").strip().rstrip("：:")
        if heading == "浮云平台变更":
            start = index + 1
            break
    if start is None:
        return "历史任务未记录结构化的浮云平台变更。"
    section = []
    for line in lines[start:]:
        stripped = line.strip()
        if stripped.startswith("#") or (stripped.startswith("**") and stripped.endswith("**")):
            break
        section.append(line)
    content = "\n".join(section).strip()
    return content or "无浮云平台变更。"


def latest_review(db: Session, item_id: str) -> Review | None:
    return db.query(Review).filter(Review.work_item_id == item_id).order_by(desc(Review.created_at)).first()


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
    blocker = latest_blocker(db, item.id)
    review = latest_review(db, item.id)
    return {
        "id": item.id,
        "project_id": item.project_id,
        "project_name": project.name if project else "未知项目",
        "project_color": project.color if project else "#8e8e93",
        "title": item.title,
        "description": item.description,
        "attachments": item_attachments(item),
        "source_type": item.source_type,
        "external_id": item.external_id,
        "status": item.status,
        "priority": item.priority,
        "module_key": item.module_key,
        "session_id": item.session_id,
        "result_summary": item.result_summary,
        "fuyun_change_summary": extract_fuyun_change_summary(item.result_summary),
        "diff_summary": item.diff_summary,
        "changed_files": (item.changed_files or "").splitlines(),
        "error": item.error,
        "created_at": item.created_at.isoformat(),
        "updated_at": item.updated_at.isoformat(),
        "blocker": blocker_dict(blocker) if blocker and blocker.status == "pending" else None,
        "review": review_dict(review) if review else None,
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
    events = db.query(TaskEvent).filter(TaskEvent.work_item_id == item_id).order_by(desc(TaskEvent.id)).limit(100).all()
    return [
        {
            "id": event.id,
            "kind": event.kind,
            "message": event.message,
            "payload": json.loads(event.payload) if event.payload else None,
            "created_at": event.created_at.isoformat(),
        }
        for event in events
    ]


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
    item.status = "running" if needs_codex else "queued"
    item.next_prompt = feedback
    item.error = "Codex 正在分析前三次复核反馈，完成后 Pi 将自动继续。" if needs_codex else None
    message = "第 3 次复核未通过，等待 Codex 协助诊断" if needs_codex else "复核未通过，任务已重新排队"
    add_event(db, item.id, "review_rejected", message, {"feedback": feedback})
    if needs_codex:
        add_event(db, item.id, "codex_escalation_started", "第 3 次复核驳回，已启动 Codex 只读协助诊断")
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
