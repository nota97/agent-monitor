from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.orm import Session

from contracts import CONTRACT
from models.workbench import Review, TaskEvent, WorkItem

RESULT_FILE = CONTRACT["work_package"]["result_file"]


class RequirementResult(BaseModel):
    id: str
    requirement: str
    entry: str = ""
    target: str = ""
    change: str = ""
    status: Literal["pending", "covered", "n/a"] = "pending"
    verification: Literal["pending", "passed", "failed", "n/a"] = "pending"
    evidence: str = ""


class PlatformChange(BaseModel):
    target: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]*:[^\s:]+$")
    name: str = Field(min_length=1)
    change: str = Field(min_length=1)
    status: Literal["applied", "reverted"] = "applied"
    version_before: str = ""
    version_after: str = ""
    evidence: str = Field(min_length=1)


class RuntimeResult(BaseModel):
    status: Literal["pending", "passed", "failed", "n/a"] = "pending"
    method: Literal["none", "api", "business", "manual"] = "none"
    evidence: str = ""


class FailureEvidence(BaseModel):
    symptom: str = Field(min_length=1)
    observed: str = Field(min_length=1)
    source: str = Field(min_length=1)
    hypothesis: str = ""
    decision: str = Field(min_length=1)


class TaskResult(BaseModel):
    version: Literal[1] = 1
    work_item_id: str
    behavior_revision: int = Field(default=1, ge=1)
    requirements: list[RequirementResult] = Field(max_length=100)
    platform_changes: list[PlatformChange] = Field(default_factory=list, max_length=100)
    runtime: RuntimeResult = Field(default_factory=RuntimeResult)
    failure_evidence: list[FailureEvidence] = Field(default_factory=list, max_length=50)


def _event(db: Session, item_id: str, kind: str, message: str, payload: dict) -> None:
    db.add(TaskEvent(work_item_id=item_id, kind=kind, message=message, payload=json.dumps(payload, ensure_ascii=False)))
    db.flush()


def latest_task_result(db: Session, item_id: str) -> dict | None:
    event = db.query(TaskEvent).filter(
        TaskEvent.work_item_id == item_id,
        TaskEvent.kind.in_(["task_result", "task_result_prepared"]),
    ).order_by(TaskEvent.id.desc()).first()
    return json.loads(event.payload) if event else None


def _requirements(db: Session, item: WorkItem) -> list[dict]:
    text = item.description or item.prompt or item.title
    parts = [part.strip() for part in re.split(r"(?m)^\s*(?:\d+[、.．)）]\s*|[-*]\s+)", text) if part.strip()]
    if item.prompt and item.prompt != text:
        parts.append(item.prompt)
    rows = [{"id": f"R{i + 1}", "requirement": part} for i, part in enumerate(parts)]
    for review in db.query(Review).filter_by(work_item_id=item.id, status="rejected").order_by(Review.created_at).all():
        rows.append({"id": f"review-{review.id}", "requirement": review.feedback or "复核要求修复"})
    return rows


def prepare_task_result(db: Session, item: WorkItem, package: Path) -> None:
    previous = latest_task_result(db, item.id) or {}
    expected = _requirements(db, item)
    previous_rows = {row["id"]: row for row in previous.get("requirements", [])}
    rows = [RequirementResult(**{
        **(previous_rows[row["id"]] if previous_rows.get(row["id"], {}).get("requirement") == row["requirement"] else {}),
        **row,
    }).model_dump() for row in expected]
    result = TaskResult(
        work_item_id=item.id,
        behavior_revision=previous.get("behavior_revision", 1),
        requirements=rows,
        platform_changes=previous.get("platform_changes", []),
        runtime=previous.get("runtime", {}),
        failure_evidence=previous.get("failure_evidence", []),
    ).model_dump()
    path = package / RESULT_FILE
    if not path.resolve().is_relative_to(package.resolve()):
        raise ValueError("结果文件越界")
    if not path.exists() or expected != [{"id": r["id"], "requirement": r["requirement"]} for r in previous.get("requirements", [])]:
        path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        _event(db, item.id, "task_result_prepared", "已准备需求入口与结构化结果记录", result)


def result_issues(result: dict) -> list[str]:
    issues = []
    for row in result["requirements"]:
        if row["status"] == "pending" or (row["status"] == "covered" and not all(row[k].strip() for k in ("entry", "target", "change"))):
            issues.append(f"{row['id']} 缺少需求入口、实际对象或改动结论")
        if row["status"] == "n/a" and not row["change"].strip():
            issues.append(f"{row['id']} 未说明不适用依据")
        if row["verification"] == "passed" and not row["evidence"].strip():
            issues.append(f"{row['id']} 验证通过但缺少证据")
        if row["verification"] == "failed":
            issues.append(f"{row['id']} 验证未通过")
    runtime = result["runtime"]
    if runtime["status"] == "passed" and (runtime["method"] == "none" or not runtime["evidence"].strip()):
        issues.append("业务验证通过但缺少实际验证方式或证据")
    if runtime["status"] == "passed" and not re.search(r"(?im)^\s*(?:runtime|business)\s*:", runtime["evidence"]):
        issues.append("业务验证通过但证据未标明 runtime: 或 business: 真实运行范围")
    if runtime["status"] == "n/a" and not runtime["evidence"].strip():
        issues.append("业务验证不适用但缺少依据")
    if result.get("behavior_revision", 1) > 1 and not result.get("failure_evidence"):
        issues.append("行为版本已变化但缺少重复失败取证记录")
    return issues


def record_task_result(db: Session, item: WorkItem, package: Path | None, run_id: str) -> bool:
    if package is None:
        return False
    path = package / RESULT_FILE
    if not path.exists() and latest_task_result(db, item.id) is None:
        return False  # 兼容尚未采用结构化结果的历史任务。
    try:
        if not path.resolve().is_relative_to(package.resolve()) or path.stat().st_size > 256_000:
            raise ValueError("结果文件越界或超过 256 KB")
        result = TaskResult.model_validate_json(path.read_text(encoding="utf-8")).model_dump()
        if result["work_item_id"] != item.id:
            raise ValueError("结果文件不属于当前任务")
        expected = _requirements(db, item)
        actual = [{"id": row["id"], "requirement": row["requirement"]} for row in result["requirements"]]
        if actual != expected:
            raise ValueError("需求条目被遗漏、替换或重复，请保留系统预置的 id 和 requirement")
        for change in result["platform_changes"]:
            evidence = (package / change["evidence"]).resolve()
            if not evidence.is_relative_to(package.resolve()) or not evidence.is_relative_to((package / CONTRACT["work_package"]["evidence_dir"]).resolve()) or not evidence.is_file():
                raise ValueError(f"平台对象 {change['target']} 缺少本工作包内的审计证据文件")
        previous = latest_task_result(db, item.id) or {}
        changes = {change["target"]: change for change in previous.get("platform_changes", [])}
        changes.update({change["target"]: change for change in result["platform_changes"]})
        result["platform_changes"] = list(changes.values())
        issues = result_issues(result)
        if issues and result["runtime"]["status"] == "passed":
            result["runtime"]["status"] = "pending"
        payload = {**result, "run_id": run_id, "issues": issues}
        latest = db.query(TaskEvent).filter(TaskEvent.work_item_id == item.id, TaskEvent.kind.in_(["task_result", "task_result_prepared", "task_result_warning"])).order_by(TaskEvent.id.desc()).first()
        if previous == payload and (latest.kind == "task_result" or json.loads(latest.payload).get("issues") == issues):
            return False
        _event(db, item.id, "task_result", "已保存结构化任务结果", payload)
        if issues:
            _event(db, item.id, "task_result_warning", "需求覆盖或验证证据不完整：" + "；".join(issues), {"run_id": run_id, "issues": issues})
    except (OSError, ValueError, ValidationError) as exc:
        _event(db, item.id, "task_result_warning", f"结构化任务结果未通过校验：{exc}", {"run_id": run_id, "issues": [str(exc)], "invalid_result": True})
    return True


def task_result_summary(db: Session, item: WorkItem) -> dict | None:
    latest = db.query(TaskEvent).filter(
        TaskEvent.work_item_id == item.id,
        TaskEvent.kind.in_(["task_result", "task_result_prepared", "task_result_warning"]),
    ).order_by(TaskEvent.id.desc()).first()
    if latest is None:
        return None
    payload = json.loads(latest.payload)
    result = latest_task_result(db, item.id) if latest.kind == "task_result_warning" else payload
    if result is None:
        return None
    result = {**result, "issues": result.get("issues", result_issues(result))}
    if latest.kind == "task_result_warning":
        result["issues"] = payload["issues"]
        if payload.get("invalid_result"):
            result["runtime"] = {"status": "pending", "method": "none", "evidence": "本轮结果校验未通过"}
    return result


def platform_change_summary(result: dict) -> str | None:
    changes = result.get("platform_changes", [])
    if not changes:
        return None
    return "\n\n".join(
        f"{change['name']}（{change['target']}）{'已回滚' if change['status'] == 'reverted' else '已变更'}\n"
        f"{change['change']}\n版本：{change['version_before'] or '未记录'} → {change['version_after'] or '未记录'}\n证据：{change['evidence']}"
        for change in changes
    )
