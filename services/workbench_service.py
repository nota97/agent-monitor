from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from sqlalchemy import desc
from sqlalchemy.orm import Session

from models.workbench import Blocker, ExecutionRun, Project, Review, TaskEvent, WorkItem
from schemas import ProjectCreate, ReviewApprove, ReviewReject, WorkItemCreate
from services.redmine_service import resolve_issue


ACTIVE_PROJECT_STATUSES = {"running", "blocked", "review", "sync_failed"}


def new_id() -> str:
    return uuid4().hex[:16]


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
        prompt=payload.prompt.strip() if payload.prompt else None,
    )
    db.add(item)
    add_event(db, item.id, "created", "任务已加入待执行队列")
    db.commit()
    db.refresh(item)
    return item


def build_task_prompt(item: WorkItem, project: Project) -> str:
    source = f"Redmine 工单 #{item.external_id}" if item.external_id else "本地任务"
    task_context = item.prompt or item.description or item.title
    continuation = f"\n\n复核补充要求：\n{item.next_prompt}" if item.next_prompt else ""
    return f"""你正在由 Agent Workbench 执行一个受控开发任务。

项目：{project.name}
代码目录：{project.repo_path}
任务来源：{source}
任务标题：{item.title}
任务内容：
{task_context}{continuation}

执行要求：
1. 先读取项目规范并复现或确认需求，再做最小必要改动。
2. 使用命令行测试或脚本验证，不使用浏览器自动化。
3. 遇到权限、信息或环境阻塞时，明确请求用户处理，不要猜测绕过。
4. 不提交、不推送、不合并、不部署，也不要更新 Redmine 状态或登记工时。
5. 完成后说明：改动内容、验证命令及结果、遗留风险，供用户复核。
"""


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
        "session_id": item.session_id,
        "result_summary": item.result_summary,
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
    items = db.query(WorkItem).order_by(desc(WorkItem.priority), desc(WorkItem.created_at)).limit(300).all()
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


def reject_review(db: Session, item: WorkItem, payload: ReviewReject) -> None:
    if item.status != "review":
        raise ValueError("任务当前不在待复核状态")
    review = latest_review(db, item.id)
    if review is None:
        raise ValueError("未找到复核记录")
    now = datetime.now().astimezone()
    review.status = "rejected"
    review.feedback = payload.feedback.strip()
    review.decided_at = now
    item.status = "queued"
    item.next_prompt = payload.feedback.strip()
    item.error = None
    add_event(db, item.id, "review_rejected", "复核未通过，任务已重新排队", {"feedback": payload.feedback})
    db.commit()


def approve_review(db: Session, item: WorkItem, payload: ReviewApprove) -> None:
    if item.status not in {"review", "sync_failed"}:
        raise ValueError("任务当前不能通过复核")
    review = latest_review(db, item.id)
    if review is None:
        raise ValueError("未找到复核记录")

    notes = payload.resolution_notes.strip() or item.result_summary or f"完成：{item.title}"
    if item.external_id:
        try:
            resolve_issue(item.external_id, notes, payload.hours)
        except Exception as exc:
            item.status = "sync_failed"
            item.error = str(exc)
            review.resolution_notes = notes
            review.hours = payload.hours
            add_event(db, item.id, "redmine_sync_failed", "复核已通过，但 Redmine 更新失败", {"error": str(exc)})
            db.commit()
            raise

    now = datetime.now().astimezone()
    review.status = "approved"
    review.resolution_notes = notes
    review.hours = payload.hours
    review.decided_at = now
    item.status = "done"
    item.error = None
    item.completed_at = now
    add_event(db, item.id, "completed", "复核通过，任务已完成")
    db.commit()
