from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from uuid import uuid4

from sqlalchemy.orm import Session

from models.workbench import Blocker, Project, TaskEvent, WorkItem, now
from settings import BASE_DIR, get_settings
from services.work_item_state import transition_work_item


TOOLING_FAILURE_KIND = "tooling_defect"
TOOLING_OWNER = "fuyun-tool-agent"
REPAIRABLE_CODES = {
    "FUYUN_ALLOWLIST_MISSING",
    "FUYUN_READBACK_ENDPOINT_MISSING",
    "FUYUN_CONTRACT_MISMATCH",
}
_STRUCTURED_ERROR = re.compile(r"\[FUYUN_TOOL_ERROR\](\{.*?\})(?:\s|$)")


def _compact(value: object, limit: int = 4000) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)
    return text[:limit]


def parse_fuyun_failure(message: str, payload: dict | None = None, tool: str | None = None) -> dict | None:
    data = dict(payload or {})
    structured = _STRUCTURED_ERROR.search(message or "")
    if structured:
        try:
            data = {**json.loads(structured.group(1)), **data}
        except json.JSONDecodeError:
            pass
    nested = data.get("fuyun_failure")
    if isinstance(nested, dict):
        data = {**nested, **{key: value for key, value in data.items() if key != "fuyun_failure"}}

    error_code = str(data.get("error_code") or data.get("code") or "").strip()
    text = str(data.get("message") or message or "")
    if not error_code:
        if "生产业务只读白名单" in text or "不在白名单" in text:
            error_code = "FUYUN_ALLOWLIST_MISSING"
        elif "回读" in text and ("接口" in text or "endpoint" in text.lower()):
            error_code = "FUYUN_READBACK_ENDPOINT_MISSING"
        elif "回读不一致" in text or "响应结构" in text:
            error_code = "FUYUN_CONTRACT_MISMATCH"
        else:
            return None

    if error_code not in REPAIRABLE_CODES:
        return None
    failure = {
        "error_code": error_code,
        "tool": str(data.get("tool") or tool or "fuyun"),
        "operation": str(data.get("operation") or ""),
        "message": text,
        "endpoint": str(data.get("endpoint") or ""),
        "method": str(data.get("method") or ""),
        "evidence_path": str(data.get("evidence_path") or ""),
        "safe_to_resume": bool(data.get("safe_to_resume", True)),
        "resume_strategy": str(data.get("resume_strategy") or "readback_only"),
    }
    failure["repairable"] = True
    return failure


def _fingerprint(failure: dict) -> str:
    stable = {key: failure.get(key, "") for key in ("error_code", "tool", "operation", "endpoint", "method")}
    return hashlib.sha256(json.dumps(stable, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _tooling_project(db: Session) -> Project:
    config = get_settings().workbench
    name = config.fuyun_tooling_project_name.strip()
    project = db.query(Project).filter(Project.name == name).first()
    if project:
        if not project.active:
            project.active = True
        return project
    repo_path = Path(config.fuyun_tooling_repo_path).expanduser().resolve()
    if not repo_path.is_dir():
        repo_path = BASE_DIR
    project = Project(name=name, repo_path=str(repo_path), color="#ff9f0a", active=True)
    db.add(project)
    db.flush()
    return project


def _repair_prompt(source_item: WorkItem, failure: dict) -> str:
    evidence = failure.get("evidence_path") or "未提供"
    return f"""你是 Fuyun Tooling Repair Agent，负责修复 Agent Workbench 的浮云工具链。

原业务任务：{source_item.id} · {source_item.title}
工具：{failure['tool']}
故障码：{failure['error_code']}
接口：{failure.get('method') or '-'} {failure.get('endpoint') or '-'}
操作：{failure.get('operation') or '-'}
错误：{failure['message']}
证据：{evidence}

只修改当前仓库中 extensions/、contracts/、tests/ 及必要的工具说明。不要修改客户业务项目、数据库、浮云实例或 Redmine。

请完成以下工作：
1. 定位白名单、回读适配或响应契约的根因。
2. 做最小修复，并为故障码补充回归测试。
3. 运行与本次改动相关的 Python 和 Node 测试。
4. 在最终报告中列出修改文件、测试命令、测试结果和原任务的恢复动作。

原任务恢复策略：{failure.get('resume_strategy') or 'readback_only'}
安全边界：原对象如果已经写入，只能执行 recover 或只读回读，不能重复 apply。
"""


def create_tooling_repair_task(db: Session, source_item: WorkItem, run_id: str, failure: dict) -> WorkItem | None:
    config = get_settings().workbench
    if not config.fuyun_tooling_enabled:
        return None
    fingerprint = _fingerprint(failure)
    existing_event = (
        db.query(TaskEvent)
        .filter(TaskEvent.work_item_id == source_item.id, TaskEvent.kind == "fuyun_tooling_task_created")
        .order_by(TaskEvent.id.desc())
        .all()
    )
    for event in existing_event:
        try:
            if json.loads(event.payload or "{}").get("fingerprint") == fingerprint:
                repair_id = json.loads(event.payload or "{}").get("repair_task_id")
                return db.get(WorkItem, repair_id) if repair_id else None
        except json.JSONDecodeError:
            continue

    project = _tooling_project(db)
    repair = WorkItem(
        id=uuid4().hex,
        project_id=project.id,
        title=f"修复 Fuyun 工具链 · {failure['error_code']}",
        description=_compact({"source_item_id": source_item.id, "failure": failure}, 18000),
        source_type="tooling",
        status="queued",
        mode="change",
        executor="pi",
        reviewer_enabled=True,
        priority=95,
        module_key="fuyun-tooling",
        prompt=_repair_prompt(source_item, failure),
    )
    db.add(repair)
    db.flush()

    blocker = Blocker(
        id=uuid4().hex,
        work_item_id=source_item.id,
        run_id=run_id,
        request_id=f"tooling:{repair.id}",
        method="tooling",
        kind=TOOLING_FAILURE_KIND,
        owner=TOOLING_OWNER,
        repair_task_id=repair.id,
        source_tool=failure["tool"],
        error_code=failure["error_code"],
        resume_strategy=failure.get("resume_strategy") or "readback_only",
        failure_fingerprint=fingerprint,
        failure_json=json.dumps(failure, ensure_ascii=False),
        title=f"Fuyun 工具需要修复 · {failure['error_code']}",
        message=f"已创建工具修复任务 {repair.id}。修复完成并复核通过后，再对原对象执行安全回读。",
        options=json.dumps([], ensure_ascii=False),
    )
    db.add(blocker)
    transition_work_item(source_item, "blocked", expected={"queued", "running"})
    source_item.error = f"等待 Fuyun 工具修复任务 {repair.id}"
    from services.workbench_service import add_event

    add_event(db, source_item.id, "fuyun_tooling_task_created", "Fuyun 工具故障已转为独立修复任务", {
        "repair_task_id": repair.id,
        "blocker_id": blocker.id,
        "fingerprint": fingerprint,
        **failure,
    })
    add_event(db, repair.id, "created", "已由业务任务阻塞自动创建 Fuyun 工具修复任务", {
        "source_item_id": source_item.id,
        "source_run_id": run_id,
        "failure": failure,
    })
    return repair


def tooling_blocker(db: Session, item_id: str) -> Blocker | None:
    return (
        db.query(Blocker)
        .filter(Blocker.work_item_id == item_id, Blocker.kind == TOOLING_FAILURE_KIND, Blocker.status == "pending")
        .order_by(Blocker.created_at.desc())
        .first()
    )


def resume_after_tooling_repair(db: Session, item_id: str, repair_task_id: str | None = None) -> WorkItem:
    item = db.get(WorkItem, item_id)
    if item is None:
        raise ValueError("任务不存在")
    blocker = tooling_blocker(db, item_id)
    if blocker is None:
        raise ValueError("当前任务没有待处理的 Fuyun 工具阻塞")
    if repair_task_id and blocker.repair_task_id != repair_task_id:
        raise ValueError("修复任务不属于当前阻塞")
    repair = db.get(WorkItem, blocker.repair_task_id) if blocker.repair_task_id else None
    if repair is None or repair.status != "done":
        raise ValueError("工具修复任务尚未完成并通过复核")

    blocker.status = "approved"
    blocker.response = "工具修复任务已完成，等待原对象安全回读"
    blocker.resolved_at = now()
    transition_work_item(item, "queued", expected={"blocked"})
    item.error = None
    item.next_prompt = (
        f"Fuyun 工具修复任务 {repair.id} 已完成。先重新加载工具并核对工作包证据，"
        "对原对象执行 recover 或只读回读，确认状态后再继续。禁止重复 apply。"
    )
    from services.workbench_service import add_event

    add_event(db, item.id, "fuyun_tooling_repair_resolved", "Fuyun 工具修复完成，原任务已重新排队", {
        "repair_task_id": repair.id,
        "blocker_id": blocker.id,
        "resume_strategy": blocker.resume_strategy,
    })
    return item
