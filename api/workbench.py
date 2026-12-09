from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from sqlalchemy.orm import Session

from database.session import get_db
from models.workbench import ExecutionRun, Project, TaskEvent, WorkItem
from schemas import BlockerResponse, ConversationComplete, DeliveryPrepareRequest, KnowledgeAdoptRequest, KnowledgeReadRequest, KnowledgeScoutReport, KnowledgeSearchRequest, ProjectCreate, ProjectTemplateCreate, ReviewApprove, ReviewReject, ToolingResumeRequest, WorkItemCreate, WorkItemImport, WorkItemModuleUpdate, WorkItemSupplement
from services.agent_workbench_service import complete_conversation, queue_conversation_message
from services.delivery_service import prepare_delivery
from services.task_result_service import RESULT_FILE, latest_task_result, load_task_result
from services.knowledge_query_service import read_knowledge, search_knowledge, validate_knowledge_path
from services.pi_workbench_service import capture_knowledge, refresh_review_report, reload_pi_resources, respond_to_blocker, restart_pi_in_new_session, restart_pi_runtime, retry_failed_item, schedule_codex_escalation, send_work_item_supplement
from services.redmine_service import RedmineError, fetch_attachment
from services.fuyun_tooling_service import resume_after_tooling_repair
from services.timing_service import item_timing
from services.workbench_service import (
    WorkItemImportConflict,
    approve_review,
    add_event,
    create_project,
    create_project_from_template,
    create_work_item,
    import_work_items,
    item_attachments,
    item_dict,
    item_events,
    project_dict,
    reject_review,
    retry_redmine_sync,
    snapshot,
    update_module_key,
    work_package_path,
)
from services.workbench_scheduler import EXECUTORS
from settings import BASE_DIR


def require_local_request(request: Request) -> None:
    host = request.client.host if request.client else ""
    if host not in {"127.0.0.1", "::1", "testclient"}:
        raise HTTPException(status_code=403, detail="工作台首版仅允许本机访问")


router = APIRouter(tags=["workbench"], dependencies=[Depends(require_local_request)])


def _knowledge_item(item_id: str, db: Session) -> tuple[WorkItem, Project]:
    item = db.get(WorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    project = db.get(Project, item.project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="任务所属项目不存在")
    return item, project


def _validate_run(item: WorkItem, run_id: str | None, db: Session) -> str | None:
    if not run_id:
        return None
    run = db.get(ExecutionRun, run_id)
    if run is None or run.work_item_id != item.id:
        raise HTTPException(status_code=400, detail="运行记录不属于当前任务")
    return run_id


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


@router.post("/api/workbench/items/import")
def import_work_item_batch(payload: WorkItemImport, db: Session = Depends(get_db)) -> dict:
    try:
        return import_work_items(db, payload)
    except WorkItemImportConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/workbench/items/{item_id}")
def work_item_detail(item_id: str, db: Session = Depends(get_db)) -> dict:
    item = db.get(WorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    data = item_dict(db, item)
    data["events"] = item_events(db, item.id)
    data["timing"] = item_timing(db, item)
    return data


@router.get("/api/workbench/items/{item_id}/conversation")
def work_item_conversation(item_id: str, cursor: str | None = None, db: Session = Depends(get_db)) -> dict:
    item = db.get(WorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    executor = EXECUTORS.get(item.executor)
    if item.mode != "conversation" or executor is None or executor.history is None:
        raise HTTPException(status_code=400, detail="该任务没有对话历史")
    session_id = item.session_id
    if not session_id:
        return {"turns": [], "next_cursor": None}
    db.close()
    try:
        return executor.history(session_id, cursor)
    except (RuntimeError, OSError, ValueError, KeyError) as exc:
        raise HTTPException(status_code=502, detail=f"无法读取 Agent 会话：{str(exc)[:500]}") from exc


@router.post("/api/workbench/items/{item_id}/conversation")
def send_conversation_message(item_id: str, payload: WorkItemSupplement, db: Session = Depends(get_db)) -> dict:
    message = payload.message.strip()
    if not message:
        raise HTTPException(status_code=400, detail="请填写消息")
    if not queue_conversation_message(db, item_id, message):
        item = db.get(WorkItem, item_id)
        if item is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        if item.mode != "conversation":
            raise HTTPException(status_code=400, detail="该任务不支持对话")
        raise HTTPException(status_code=409, detail="当前已有轮次排队或运行")
    add_event(db, item_id, "conversation_queued", "消息已加入队列")
    db.commit()
    return {"success": True}


@router.post("/api/workbench/items/{item_id}/conversation/complete")
def mark_conversation_complete(item_id: str, payload: ConversationComplete, db: Session = Depends(get_db)) -> dict:
    if not complete_conversation(db, item_id, payload.review_updated_at):
        item = db.get(WorkItem, item_id)
        if item is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        if item.mode != "conversation":
            raise HTTPException(status_code=400, detail="该任务请使用复核流程")
        raise HTTPException(status_code=409, detail="任务状态已变化，请刷新后再确认")
    add_event(db, item_id, "conversation_completed", "用户确认完成")
    db.commit()
    return {"success": True}


@router.get("/api/workbench/items/{item_id}/files")
def work_item_file(item_id: str, path: str, download: bool = False, db: Session = Depends(get_db)) -> FileResponse:
    item, project = _knowledge_item(item_id, db)
    package = work_package_path(item, project)
    relative = Path(path)
    if package is None or relative.is_absolute():
        raise HTTPException(status_code=404, detail="工作包文件不存在")
    file = (package / relative).resolve()
    if not file.is_relative_to(package) or not file.is_file():
        raise HTTPException(status_code=404, detail="工作包文件不存在")
    # 文本在新标签直接阅读，其余成果下载；不执行工作包中的 HTML/JS。
    text = file.suffix.lower() in {".md", ".txt", ".json", ".sql", ".csv", ".log"}
    return FileResponse(file, media_type="text/plain; charset=utf-8" if text else "application/octet-stream",
                        filename=file.name, content_disposition_type="attachment" if download else ("inline" if text else "attachment"),
                        headers={"X-Content-Type-Options": "nosniff"})


@router.get("/api/workbench/items/{item_id}/review/context")
def review_context(item_id: str, db: Session = Depends(get_db)) -> dict:
    item, project = _knowledge_item(item_id, db)
    events = db.query(TaskEvent).filter(
        TaskEvent.work_item_id == item.id,
        TaskEvent.kind.in_(["review_rejected", "supplement_sent", "supplement_queued"]),
    ).order_by(TaskEvent.id).all()
    package = work_package_path(item, project)
    result = latest_task_result(db, item.id) or {}
    source = {"result_file": str(package / RESULT_FILE) if package else None,
              "run_id": result.get("run_id"), "kind": "recorded" if result else "unavailable"}
    if package:
        try:
            result, _ = load_task_result(db, item, package)
            run = db.query(ExecutionRun).filter_by(work_item_id=item.id).order_by(ExecutionRun.started_at.desc()).first()
            source.update(kind="work_package", run_id=run.id if run else None)
        except (OSError, ValueError) as exc:
            source.update(error="当前结果文件不可用，以下仅为已有记录；详情回读结果文件。", error_type=type(exc).__name__)
    implementation = {
        "change_summary": (result.get("report") or {}).get("change", ""),
        "requirements": [
            {key: row[key] for key in ("id", "entry", "target", "change", "status", "verification", "evidence") if key in row}
            for row in result.get("requirements", [])
        ],
        "platform_changes": [
            {key: row[key] for key in ("target", "name", "code", "code_path", "change", "status", "evidence") if key in row}
            for row in result.get("platform_changes", [])
        ],
        "runtime": {key: value for key, value in result.get("runtime", {}).items() if key in {"status", "method", "evidence"}},
        "verification_summary": (result.get("report") or {}).get("verification", ""),
        "verification_records": [
            {**{key: row[key] for key in ("event_id", "run_id", "behavior_revision", "kind", "status", "runtime", "target", "scope", "summary_path") if key in row},
             "checks": [{key: check[key] for key in ("check_id", "name", "requirement_id", "status", "scope", "view_code", "http_status", "response_code", "evidence", "reason", "reason_code", "superseded_by", "disposition") if key in check}
                        for check in row.get("checks", [])]}
            for row in result.get("verification_records", [])
        ],
    }
    return {
        "work_item_id": item.id, "title": item.title, "description": item.description,
        "user_prompt": item.prompt, "current_feedback": item.next_prompt,
        "feedback_history": [
            {"kind": event.kind, "text": (json.loads(event.payload or "{}") or {}).get("feedback" if event.kind == "review_rejected" else "message", "")}
            for event in events
        ],
        "behavior_revision": result.get("behavior_revision"), "result_source": source,
        "requirements": [{key: row[key] for key in ("id", "requirement") if key in row} for row in result.get("requirements", [])],
        "failure_evidence": [
            {key: row[key] for key in ("symptom", "observed", "source", "hypothesis", "decision") if key in row}
            for row in result.get("failure_evidence", [])
        ],
        "implementation": implementation,
    }


@router.post("/api/workbench/items/{item_id}/delivery/prepare")
def prepare_item_delivery(item_id: str, payload: DeliveryPrepareRequest, db: Session = Depends(get_db)) -> dict:
    item, project = _knowledge_item(item_id, db)
    try:
        result = prepare_delivery(db, item, project, payload.run_id, check_only=payload.check_only, updates=payload.updates)
        db.commit()
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/workbench/items/{item_id}/knowledge/search")
def search_item_knowledge(item_id: str, payload: KnowledgeSearchRequest, db: Session = Depends(get_db)) -> dict:
    item, project = _knowledge_item(item_id, db)
    run_id = _validate_run(item, payload.run_id, db)
    result = search_knowledge(project, payload.question, payload.domains or None, payload.limit)
    add_event(
        db,
        item.id,
        "knowledge_query",
        f"知识查询返回 {len(result['sources'])} 条候选",
        {"run_id": run_id, "actor": payload.actor, **result},
    )
    db.commit()
    return result


@router.post("/api/workbench/items/{item_id}/knowledge/read")
def read_item_knowledge(item_id: str, payload: KnowledgeReadRequest, db: Session = Depends(get_db)) -> dict:
    item, _ = _knowledge_item(item_id, db)
    run_id = _validate_run(item, payload.run_id, db)
    try:
        result = read_knowledge(payload.path, payload.section)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    add_event(
        db,
        item.id,
        "knowledge_read",
        f"已读取知识页：{result['path']}",
        {"run_id": run_id, "actor": payload.actor, "path": result["path"], "section": payload.section,
         "read_hash": result["read_hash"], "truncated": result["truncated"],
         "status": result["status"], "verified_on": result["verified_on"],
         "applies_to": result["applies_to"], "superseded_by": result["superseded_by"]},
    )
    db.commit()
    return result


@router.post("/api/workbench/items/{item_id}/knowledge/adopt")
def adopt_item_knowledge(item_id: str, payload: KnowledgeAdoptRequest, db: Session = Depends(get_db)) -> dict[str, bool]:
    item, _ = _knowledge_item(item_id, db)
    run_id = _validate_run(item, payload.run_id, db)
    try:
        path = validate_knowledge_path(payload.path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if path not in _knowledge_read_paths(db, item.id, actor="main"):
        raise HTTPException(status_code=400, detail="只能标记本人已通过 knowledge_read 读取的知识页；探查子代理的读取不算数")
    reads = db.query(TaskEvent).filter(TaskEvent.work_item_id == item.id, TaskEvent.kind == "knowledge_read").order_by(TaskEvent.id.desc()).all()
    for read_event in reads:
        evidence = _event_payload(read_event.payload or "")
        if evidence.get("path") != path or evidence.get("actor", "main") != "main":
            continue
        if payload.section and evidence.get("section") not in (None, payload.section):
            continue
        if payload.section and evidence.get("section") is None and evidence.get("truncated"):
            continue
        if payload.read_hash and evidence.get("read_hash") != payload.read_hash:
            continue
        if evidence.get("read_hash"):
            break
    else:
        raise HTTPException(status_code=400, detail="缺少对应章节或版本的本人读取记录，请重新 knowledge_read")
    section = payload.section or evidence.get("section")
    try:
        current = read_knowledge(path, section)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if current["status"] == "retired":
        raise HTTPException(status_code=400, detail=f"知识页已留档，停止采用；替代来源：{current['superseded_by'] or '无，请核对当前证据'}")
    if current["status"] == "review" and payload.usage != "clue":
        raise HTTPException(status_code=400, detail="待复核知识仅能以 usage=clue 记录排查线索，不能作为确定规则")
    if current["read_hash"] != evidence["read_hash"]:
        raise HTTPException(status_code=400, detail="知识页在读取后已变化，请重新 knowledge_read 后再采用")
    add_event(
        db,
        item.id,
        "knowledge_adopted",
        f"已采用知识页：{path}",
        {"run_id": run_id, "path": path, "reason": payload.reason, "section": section,
         "read_hash": evidence["read_hash"], "read_event_id": read_event.id,
         "read_truncated": evidence.get("truncated", False), "usage": payload.usage,
         "status": current["status"], "verified_on": current["verified_on"],
         "applies_to": current["applies_to"], "superseded_by": current["superseded_by"]},
    )
    db.commit()
    return {"success": True}


@router.post("/api/workbench/items/{item_id}/knowledge/scout")
def report_item_knowledge_scout(item_id: str, payload: KnowledgeScoutReport, db: Session = Depends(get_db)) -> dict[str, bool]:
    item, _ = _knowledge_item(item_id, db)
    run_id = _validate_run(item, payload.run_id, db)
    if payload.status == "ok":
        if payload.not_found:
            if not payload.searched:
                raise HTTPException(status_code=400, detail="负结论必须列出查证范围（searched）")
        else:
            if not payload.conclusion.strip():
                raise HTTPException(status_code=400, detail="结论不能为空")
            if not payload.evidence:
                raise HTTPException(status_code=400, detail="结论必须附证据页（evidence）")
            scout_read = _knowledge_read_paths(db, item.id, actor="scout")
            for evidence in payload.evidence:
                try:
                    evidence_path = validate_knowledge_path(evidence.path)
                    current = read_knowledge(evidence_path, evidence.section)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=f"证据页无效：{exc}") from exc
                if current["status"] == "retired":
                    raise HTTPException(status_code=400, detail=f"探查证据页已留档，请跟进替代来源：{current['superseded_by'] or '无'}")
                if evidence_path not in scout_read:
                    raise HTTPException(status_code=400, detail=f"证据页未经探查读取：{evidence_path}")
    add_event(
        db,
        item.id,
        "knowledge_scout",
        f"知识探查[{payload.status}]：{payload.question[:80]}",
        {"run_id": run_id, "search_calls": _scout_query_count(db, item.id, run_id), **payload.model_dump(exclude={"run_id"})},
    )
    db.commit()
    return {"success": True}


@router.get("/api/workbench/items/{item_id}/knowledge/context")
def item_knowledge_context(item_id: str, db: Session = Depends(get_db)) -> dict:
    item, _ = _knowledge_item(item_id, db)
    read_paths: list[str] = []
    adopted: dict[str, dict] = {}
    for event in db.query(TaskEvent).filter(TaskEvent.work_item_id == item.id, TaskEvent.kind.in_(["knowledge_read", "knowledge_adopted"])).order_by(TaskEvent.id).all():
        data = _event_payload(event.payload or "")
        path = str(data.get("path") or "")
        if not path:
            continue
        if event.kind == "knowledge_read":
            if path not in read_paths:
                read_paths.append(path)
        else:
            adopted[path] = {"path": path, "reason": str(data.get("reason") or ""),
                             "section": data.get("section"), "read_hash": data.get("read_hash"),
                             "read_event_id": data.get("read_event_id"), "usage": data.get("usage", "rule"),
                             "status": data.get("status", "legacy")}
    return {"read_paths": read_paths, "adopted": list(adopted.values())}


def _scout_query_count(db: Session, item_id: str, run_id: str | None) -> int:
    # 止损观测字段：本 run 内 scout 已发起的 knowledge_query 累计数（同 run 多次探查时含前次）
    count = 0
    for event in db.query(TaskEvent).filter(TaskEvent.work_item_id == item_id, TaskEvent.kind == "knowledge_query").all():
        data = _event_payload(event.payload or "")
        if data.get("actor") == "scout" and data.get("run_id") == run_id:
            count += 1
    return count


def _knowledge_read_paths(db: Session, item_id: str, actor: str) -> set[str]:
    # 无 actor 的历史事件按 main 计（actor 字段 2026-09-02 起才有）
    paths: set[str] = set()
    for event in db.query(TaskEvent).filter(TaskEvent.work_item_id == item_id, TaskEvent.kind == "knowledge_read").all():
        data = _event_payload(event.payload or "")
        if data.get("path") and data.get("actor", "main") == actor:
            paths.add(str(data["path"]))
    return paths


def _event_payload(payload: str) -> dict:
    try:
        value = json.loads(payload)
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


@router.patch("/api/workbench/items/{item_id}/module")
def update_work_item_module(item_id: str, payload: WorkItemModuleUpdate, db: Session = Depends(get_db)) -> dict[str, bool]:
    item = db.get(WorkItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    update_module_key(db, item, payload.module_key)
    return {"success": True}


@router.get("/api/workbench/items/{item_id}/attachments/{attachment_id}")
def work_item_attachment(item_id: str, attachment_id: int, download: bool = False, db: Session = Depends(get_db)) -> FileResponse:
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
        filename=attachment["filename"] if download else None,
        content_disposition_type="attachment" if download else "inline",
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


@router.post("/api/workbench/items/{item_id}/tooling/resume")
def resume_tooling_blocked_item(
    item_id: str,
    payload: ToolingResumeRequest,
    db: Session = Depends(get_db),
) -> dict[str, bool | str]:
    try:
        item = resume_after_tooling_repair(db, item_id, payload.repair_task_id)
        db.commit()
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"success": True, "item_id": item.id}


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
    if item.status == "done":
        background_tasks.add_task(capture_knowledge, item.id)
    return {"success": True}
