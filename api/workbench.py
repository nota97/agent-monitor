from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from sqlalchemy.orm import Session

from database.session import get_db
from models.workbench import WorkItem
from schemas import BlockerResponse, ProjectCreate, ProjectTemplateCreate, ReviewApprove, ReviewReject, WorkItemCreate, WorkItemModuleUpdate, WorkItemSupplement
from services.pi_workbench_service import capture_knowledge, refresh_review_report, reload_pi_resources, respond_to_blocker, restart_pi_in_new_session, restart_pi_runtime, retry_failed_item, schedule_codex_escalation, send_work_item_supplement
from services.redmine_service import RedmineError, fetch_attachment
from services.workbench_service import (
    approve_review,
    create_project,
    create_project_from_template,
    create_work_item,
    item_attachments,
    item_dict,
    item_events,
    project_dict,
    reject_review,
    retry_redmine_sync,
    snapshot,
    update_module_key,
)
from settings import BASE_DIR


def require_local_request(request: Request) -> None:
    host = request.client.host if request.client else ""
    if host not in {"127.0.0.1", "::1", "testclient"}:
        raise HTTPException(status_code=403, detail="工作台首版仅允许本机访问")


router = APIRouter(tags=["workbench"], dependencies=[Depends(require_local_request)])


@router.get("/workbench", response_class=HTMLResponse)
def workbench_page() -> HTMLResponse:
    return HTMLResponse((BASE_DIR / "templates" / "workbench.html").read_text(encoding="utf-8"))


@router.get("/api/workbench")
def workbench_snapshot(db: Session = Depends(get_db)) -> dict:
    return snapshot(db)


@router.post("/api/workbench/projects")
def add_project(payload: ProjectCreate, db: Session = Depends(get_db)) -> dict:
    try:
        return project_dict(create_project(db, payload))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/workbench/projects/template")
def add_project_from_template(payload: ProjectTemplateCreate, db: Session = Depends(get_db)) -> dict:
    try:
        return project_dict(create_project_from_template(db, payload))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/workbench/items")
def add_work_item(payload: WorkItemCreate, db: Session = Depends(get_db)) -> dict:
    try:
        item = create_work_item(db, payload)
        return item_dict(db, item)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RedmineError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/api/workbench/items/{item_id}")
def work_item_detail(item_id: str, db: Session = Depends(get_db)) -> dict:
    item = db.get(WorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    data = item_dict(db, item)
    data["events"] = item_events(db, item.id)
    return data


@router.patch("/api/workbench/items/{item_id}/module")
def update_work_item_module(item_id: str, payload: WorkItemModuleUpdate, db: Session = Depends(get_db)) -> dict[str, bool]:
    item = db.get(WorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    update_module_key(db, item, payload.module_key)
    return {"success": True}


@router.get("/api/workbench/items/{item_id}/attachments/{attachment_id}")
def work_item_attachment(item_id: str, attachment_id: int, db: Session = Depends(get_db)) -> FileResponse:
    item = db.get(WorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    attachment = next((entry for entry in item_attachments(item) if entry["id"] == attachment_id), None)
    if attachment is None:
        raise HTTPException(status_code=404, detail="附件不属于当前任务")
    try:
        path = fetch_attachment(attachment_id)
    except RedmineError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return FileResponse(
        path,
        media_type=attachment["content_type"],
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.post("/api/workbench/items/{item_id}/retry")
def retry_work_item(item_id: str) -> dict[str, bool]:
    try:
        retry_failed_item(item_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"success": True}


@router.post("/api/workbench/items/{item_id}/redmine/retry")
def retry_work_item_redmine_sync(
    item_id: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    item = db.get(WorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    try:
        retry_redmine_sync(db, item)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RedmineError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    background_tasks.add_task(capture_knowledge, item.id)
    return {"success": True}


@router.post("/api/workbench/items/{item_id}/pi/reload")
def reload_work_item_pi(item_id: str) -> dict[str, bool]:
    try:
        reload_pi_resources(item_id)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"success": True}


@router.post("/api/workbench/items/{item_id}/pi/restart")
def restart_work_item_pi(item_id: str) -> dict[str, bool]:
    try:
        restart_pi_runtime(item_id)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"success": True}


@router.post("/api/workbench/items/{item_id}/pi/new-session")
def restart_work_item_in_new_session(item_id: str) -> dict[str, bool]:
    try:
        restart_pi_in_new_session(item_id)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"success": True}


@router.post("/api/workbench/blockers/{blocker_id}/respond")
def answer_blocker(blocker_id: str, payload: BlockerResponse) -> dict[str, bool]:
    try:
        respond_to_blocker(blocker_id, payload.approved, payload.value)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"success": True}


@router.post("/api/workbench/items/{item_id}/supplement")
def supplement_work_item(item_id: str, payload: WorkItemSupplement) -> dict[str, bool]:
    try:
        send_work_item_supplement(item_id, payload.message)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"success": True}


@router.post("/api/workbench/items/{item_id}/review/reject")
def reject_work_item(item_id: str, payload: ReviewReject, db: Session = Depends(get_db)) -> dict[str, bool]:
    item = db.get(WorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    try:
        needs_codex = reject_review(db, item, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if needs_codex:
        schedule_codex_escalation(item.id)
    return {"success": True}


@router.post("/api/workbench/items/{item_id}/review/refresh")
def refresh_work_item_review_report(item_id: str) -> dict[str, bool]:
    try:
        updated = refresh_review_report(item_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"success": True, "updated": updated}


@router.post("/api/workbench/items/{item_id}/review/approve")
def approve_work_item(
    item_id: str,
    payload: ReviewApprove,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    item = db.get(WorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    try:
        approve_review(db, item, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RedmineError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    background_tasks.add_task(capture_knowledge, item.id)
    return {"success": True}
