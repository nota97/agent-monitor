from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.orm import Session

from contracts import CONTRACT
from models.workbench import ExecutionRun, Review, TaskEvent, WorkItem
from services.fuyun_snapshot_service import SNAPSHOT_EVENT_KINDS, read_snapshot_pair
from services.fuyun_verification_service import sample_unavailable_dispositions, verification_corrections, verification_issues

RESULT_FILE = CONTRACT["work_package"]["result_file"]
_PLATFORM_TARGET_PATTERN = r"^[A-Za-z][A-Za-z0-9_]*:[^\s:]+$"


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
    target: str = Field(pattern=_PLATFORM_TARGET_PATTERN)
    name: str = Field(min_length=1)
    change: str = Field(min_length=1)
    code: str = ""
    code_path: str = ""
    code_before: str = ""
    code_after: str = ""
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


class AcceptanceResult(BaseModel):
    id: Literal["scope", "platform", "code", "data", "runtime", "evidence"]
    status: Literal["pending", "passed", "failed", "n/a"] = "pending"
    evidence: str = ""


class Deliverable(BaseModel):
    title: str = Field(min_length=1)
    path: str = Field(min_length=1)


class ReportSummary(BaseModel):
    change: str = ""
    verification: str = ""
    todo: str = ""
    standards: str = ""
    spec: str = ""
    deliverables: list[Deliverable] = Field(default_factory=list, max_length=30)


class TaskResult(BaseModel):
    version: Literal[1] = 1
    work_item_id: str
    behavior_revision: int = Field(default=1, ge=1)
    requirements: list[RequirementResult] = Field(max_length=100)
    platform_changes: list[PlatformChange] = Field(default_factory=list, max_length=100)
    runtime: RuntimeResult = Field(default_factory=RuntimeResult)
    failure_evidence: list[FailureEvidence] = Field(default_factory=list, max_length=50)
    acceptance: list[AcceptanceResult] = Field(default_factory=list, max_length=6)
    report: ReportSummary = Field(default_factory=ReportSummary)
    verification_records: list[dict] = Field(default_factory=list)
    reviewer: dict = Field(default_factory=dict)


def _merge_result_updates(result: dict, updates: dict) -> dict:
    """按身份合并本轮结论；需求原文和自动取证字段不由 Agent 重写。"""
    allowed = {"behavior_revision", "requirements", "platform_changes", "runtime", "failure_evidence", "acceptance", "report"}
    if unknown := updates.keys() - allowed:
        raise ValueError("不支持更新字段：" + ", ".join(sorted(unknown)))
    result = dict(result)
    keyed = {"requirements": ("id", RequirementResult), "acceptance": ("id", AcceptanceResult),
             "platform_changes": ("target", PlatformChange)}
    objects = {"runtime": RuntimeResult, "report": ReportSummary}
    for field, value in updates.items():
        if field in keyed:
            key, model = keyed[field]
            rows = {row[key]: dict(row) for row in result.get(field, [])}
            seen = set()
            if not isinstance(value, list):
                raise ValueError(f"{field} 必须是数组")
            for row in value:
                if not isinstance(row, dict) or not isinstance(row.get(key), str) or not row[key]:
                    raise ValueError(f"{field} 每项必须带 {key}")
                identity = row[key]
                fields = model.model_fields.keys() - ({"requirement"} if field == "requirements" else set())
                if row.keys() - fields or identity in seen or (field == "requirements" and identity not in rows):
                    raise ValueError(f"{field}.{identity} 包含未知字段、重复条目或非预置需求")
                seen.add(identity)
                rows[identity] = {**rows.get(identity, {}), **row}
            result[field] = list(rows.values())
        elif field in objects:
            if not isinstance(value, dict) or value.keys() - objects[field].model_fields.keys():
                raise ValueError(f"{field} 必须是受支持字段组成的对象")
            result[field] = {**result.get(field, {}), **value}
        else:
            result[field] = value
    if "runtime" in updates and not any(row.get("id") == "runtime" for row in updates.get("acceptance", [])):
        rows = {row["id"]: row for row in result.get("acceptance", [])}
        rows["runtime"] = {"id": "runtime", "status": result["runtime"].get("status", "pending"),
                           "evidence": result["runtime"].get("evidence", "")}
        result["acceptance"] = list(rows.values())
    return result


_SNAPSHOT_CHANGE = "配置已回读，前后差异见快照"
_SNAPSHOT_FIELDS = {
    "form": ("formName", "formCode", ("modifyVersion", "formVersion")),
    "view": ("viewName", "viewCode", ("viewVersion", "modifyVersion")),
    "table": ("tableDesc", "tableName", ()),
    "object": ("objName", "objCode", ()),
}


def _fill_snapshot_changes(db: Session, item: WorkItem, package: Path, payload: dict, run_id: str | None) -> None:
    rows = payload.get("platform_changes", [])
    if not run_id or not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        return
    snapshots = {}
    events = db.query(TaskEvent).filter(TaskEvent.work_item_id == item.id, TaskEvent.kind.in_(SNAPSHOT_EVENT_KINDS)).order_by(TaskEvent.id)
    for event in events:
        audit = json.loads(event.payload or "{}")
        target, audit_path = audit.get("target"), audit.get("audit_path")
        if audit.get("run_id") != run_id or not (audit.get("snapshot_diff") or {}).get("lines"):
            continue
        if not isinstance(target, str) or not re.fullmatch(_PLATFORM_TARGET_PATTERN, target):
            continue
        if isinstance(audit_path, str) and (capture := read_snapshot_pair(package, audit_path, target)):
            snapshots.setdefault(target, {})[str(capture[0])] = capture[1]

    by_target = {row.get("target"): row for row in rows if isinstance(row.get("target"), str)}
    for target, captures in snapshots.items():
        if len({pair["instance"] for pair in captures.values()}) != 1:
            continue
        before = next(iter(captures.values()))["before"]
        after = next(reversed(captures.values()))["after"]
        name_key, code_key, version_keys = _SNAPSHOT_FIELDS.get(target.split(":", 1)[0], ("", "", ()))
        version_key = next((key for key in version_keys if key in before and key in after), "")
        values = {"name": after.get(name_key), "code": after.get(code_key),
                  "version_before": before.get(version_key), "version_after": after.get(version_key)}
        row = by_target.get(target)
        if row is None:
            row = {"target": target}
            rows.append(row)
        auto = row.get("change") == _SNAPSHOT_CHANGE
        for field, value in values.items():
            if type(value) in (str, int) and str(value).strip() and (not row.get(field) or auto):
                row[field] = str(value).strip()
        row.setdefault("name", target)
        row.setdefault("change", _SNAPSHOT_CHANGE)
        evidence = row.get("evidence") or ""
        if isinstance(evidence, str):
            paths = [path.strip() for path in re.split(r"[;；\n]+", evidence) if path.strip()]
            row["evidence"] = ";".join(dict.fromkeys([*paths, *captures]))
    if snapshots:
        payload["platform_changes"] = rows


def _fill_recorded_evidence(db: Session, item: WorkItem, result: dict, run_id: str | None) -> None:
    from services.workbench_service import latest_reviewer_snapshot

    records = []
    corrections = verification_corrections(db, item.id, run_id, Path(item.work_package_path) if item.work_package_path else None)
    dispositions = sample_unavailable_dispositions(db, item.id, run_id, Path(item.work_package_path) if item.work_package_path else None)
    for event in db.query(TaskEvent).filter_by(work_item_id=item.id, kind="fuyun_verification").order_by(TaskEvent.id):
        payload = json.loads(event.payload or "{}")
        if not run_id or payload.get("run_id") != run_id or payload.get("behavior_revision", 1) != result["behavior_revision"]:
            continue
        records.append({"event_id": event.id, **{key: payload[key] for key in (
            "run_id", "behavior_revision", "kind", "status", "runtime", "target", "scope", "summary_path", "checks",
        ) if key in payload}})
        records[-1]["checks"] = [{**check, **({"superseded_by": corrections[(event.id, check["check_id"])]}
                                             if (event.id, check.get("check_id")) in corrections else {})}
                                 for check in payload.get("checks", [])]
        for check in records[-1]["checks"]:
            decision = dispositions.get((event.id, check.get("check_id")))
            if decision and decision["behavior_revision"] == result["behavior_revision"]:
                check["disposition"] = decision
    result["verification_records"] = records
    result["reviewer"] = latest_reviewer_snapshot(db, item.id, run_id, result["behavior_revision"])


_RUNTIME_METHODS = {"none", "api", "business", "manual"}


def _normalize_runtime_method(value: object) -> tuple[str, str | None]:
    if isinstance(value, str) and value in _RUNTIME_METHODS:
        return value, None
    raw = str(value or "").strip()
    lowered = raw.lower()
    if lowered.startswith("manual") or "人工" in raw or "回归" in raw:
        method = "manual"
    elif "business" in lowered or "业务" in raw:
        method = "business"
    elif "api" in lowered or "http" in lowered or "接口" in raw:
        method = "api"
    else:
        method = "none"
    return method, f"runtime.method 已从自由文本归一化为 {method}：{raw or '空值'}"


def _find_change_evidence(change: dict, package: Path | None) -> str | None:
    if package is None:
        return None
    evidence_dir = package / CONTRACT["work_package"]["evidence_dir"]
    if not evidence_dir.is_dir():
        return None
    tokens = [str(change.get("type") or "").lower(), str(change.get("id") or "").lower(), str(change.get("name") or "").lower()]
    candidates = []
    for path in evidence_dir.iterdir():
        name = path.name.lower()
        if not path.is_file() or not any(token and token in name for token in tokens):
            continue
        score = (0 if "审计" in path.name else 1, 0 if "after" in name else 1, len(name))
        candidates.append((score, path))
    if not candidates:
        return None
    return str(min(candidates, key=lambda item: item[0])[1].relative_to(package))


def _normalize_result_payload(payload: object, package: Path | None = None) -> tuple[object, list[str]]:
    if not isinstance(payload, dict):
        return payload, []
    result = dict(payload)
    notes: list[str] = []

    platform_changes = result.get("platform_changes", [])
    if isinstance(platform_changes, list):
        normalized_changes: list[dict] = []
        for index, entry in enumerate(platform_changes):
            if not isinstance(entry, dict):
                normalized_changes.append(entry)
                continue
            row = dict(entry)
            for field, alias in (("code", "formCode"), ("code_path", "attribute")):
                if not row.get(field) and row.get(alias):
                    row[field] = row[alias]
            if row.get("status") in {"passed", "success", "successful"}:
                row["status"] = "applied"
                notes.append(f"platform_changes[{index}].status 已从 {entry['status']} 归一化为 applied")
            if not row.get("target"):
                object_type = str(row.get("type") or "platform").strip()
                object_id = str(row.get("id") or row.get("name") or f"item-{index + 1}").strip()
                row["target"] = f"{object_type}:{object_id}"
                notes.append(f"platform_changes[{index}] 已从 type/id 归一化为 target")
            if not row.get("change"):
                row["change"] = str(row.get("attributes") or row.get("properties") or "平台对象属性已更新").strip()
                notes.append(f"platform_changes[{index}] 已从 attributes 补齐 change")
            if "version_after" not in row and row.get("version") is not None:
                row["version_after"] = str(row["version"])
            for field in ("version_before", "version_after"):
                if field in row and (row[field] is None or isinstance(row[field], (int, float))):
                    row[field] = "" if row[field] is None else str(row[field])
                    notes.append(f"platform_changes[{index}].{field} 已归一化为字符串")
            if isinstance(row.get("evidence"), (list, tuple)):
                row["evidence"] = ";".join(str(path).strip() for path in row["evidence"] if str(path).strip())
                notes.append(f"platform_changes[{index}].evidence 已从数组归一化为分号分隔路径")
            if not row.get("evidence"):
                row["evidence"] = _find_change_evidence(row, package) or f"{RESULT_FILE} 中的结构化平台变更记录"
                notes.append(f"platform_changes[{index}] 已补齐证据路径")
            normalized_changes.append(row)
        result["platform_changes"] = normalized_changes

    runtime = result.get("runtime")
    if not isinstance(runtime, dict):
        runtime = {}
        notes.append("runtime 不是对象，已按默认运行时记录处理")
    else:
        runtime = dict(runtime)
    method, note = _normalize_runtime_method(runtime.get("method", "none"))
    runtime["method"] = method
    if note:
        notes.append(note)
    result["runtime"] = runtime

    acceptance = result.get("acceptance", [])
    for row in acceptance if isinstance(acceptance, list) else []:
        if not isinstance(row, dict):
            continue
        if row.get("id") == "runtime":
            row.update(status=runtime.get("status", "pending"), evidence=runtime.get("evidence", ""))
        elif row.get("status") == "passed" and not str(row.get("evidence") or "").strip():
            row["status"] = "pending"
            notes.append(f"acceptance.{row.get('id')} 无通过证据，已保留为 pending")

    evidence = result.get("failure_evidence", [])
    if not isinstance(evidence, list):
        evidence = [evidence]
        notes.append("failure_evidence 不是数组，已转换为单条记录")
    normalized_evidence: list[dict] = []
    for index, entry in enumerate(evidence):
        if isinstance(entry, str):
            text = entry.strip() or "未提供失败记录"
            normalized_evidence.append({
                "symptom": text,
                "observed": text,
                "source": f"{RESULT_FILE}（原始文本）",
                "decision": "已保留原始记录，待补充结构化证据",
            })
            notes.append(f"failure_evidence[{index}] 已从文本归一化为对象")
            continue
        if not isinstance(entry, dict):
            text = str(entry or "未提供失败记录")
            normalized_evidence.append({
                "symptom": text,
                "observed": text,
                "source": f"{RESULT_FILE}（原始值）",
                "decision": "已保留原始记录，待补充结构化证据",
            })
            notes.append(f"failure_evidence[{index}] 已从非对象值归一化为对象")
            continue
        row = dict(entry)
        if not row.get("symptom") and row.get("stage"):
            row["symptom"] = row["stage"]
            notes.append(f"failure_evidence[{index}] 使用 stage 补齐 symptom")
        if not row.get("symptom") and row.get("issue"):
            row["symptom"] = row["issue"]
            notes.append(f"failure_evidence[{index}] 使用 issue 补齐 symptom")
        if not row.get("observed") and row.get("observation"):
            row["observed"] = row["observation"]
            notes.append(f"failure_evidence[{index}] 使用 observation 补齐 observed")
        if not row.get("observed") and row.get("status"):
            row["observed"] = row["status"]
            notes.append(f"failure_evidence[{index}] 使用 status 补齐 observed")
        if not row.get("observed") and row.get("message"):
            row["observed"] = row["message"]
            notes.append(f"failure_evidence[{index}] 使用 message 补齐 observed")
        if not row.get("source") and row.get("evidence"):
            row["source"] = row["evidence"]
            notes.append(f"failure_evidence[{index}] 使用 evidence 补齐 source")
        if not row.get("decision") and row.get("message"):
            row["decision"] = row["message"]
            notes.append(f"failure_evidence[{index}] 使用 message 补齐 decision")
        missing = {
            "symptom": "未提供失败症状",
            "observed": "未提供真实观察",
            "source": "未提供证据来源",
            "decision": "未提供处理决策",
        }
        for field, fallback in missing.items():
            if not str(row.get(field, "")).strip():
                row[field] = fallback
                notes.append(f"failure_evidence[{index}] 缺少 {field}，已补默认值")
        normalized_evidence.append(row)
    result["failure_evidence"] = normalized_evidence
    return result, notes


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
        acceptance=previous.get("acceptance") or [{"id": layer} for layer in ("scope", "platform", "code", "data", "runtime", "evidence")],
        report=previous.get("report") or {},
    ).model_dump()
    path = package / RESULT_FILE
    if not path.resolve().is_relative_to(package.resolve()):
        raise ValueError("结果文件越界")
    if not path.exists() or expected != [{"id": r["id"], "requirement": r["requirement"]} for r in previous.get("requirements", [])]:
        path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        _event(db, item.id, "task_result_prepared", "已准备需求入口与结构化结果记录", result)


def result_issues(result: dict) -> list[str]:
    issues = []
    acceptance = result.get("acceptance", [])
    if len({r["id"] for r in acceptance}) != len(acceptance):
        issues.append("acceptance 包含重复层")
    for row in acceptance:
        if row["status"] == "failed":
            issues.append(f"acceptance.{row['id']} 验证失败")
    for row in result["requirements"]:
        if row["status"] == "pending":
            message = f"{row['id']} 缺少需求入口、实际对象或改动结论"
            if row["id"].startswith("review-"):
                message += (f"；这是人工驳回新增的需求条目（{row['requirement']}），不是 Reviewer 记录。"
                            f"请通过 prepare_delivery(updates=...) 的 requirements 按 id={row['id']} "
                            "补齐 entry、target、change 和 status；原文 requirement 不改。"
                            "可先保存需求映射再运行 Reviewer，业务未实跑时 verification 保持 pending")
            issues.append(message)
        if row["status"] == "n/a" and not row["change"].strip():
            issues.append(f"{row['id']} 未说明不适用依据")
        if row["verification"] == "passed" and not row["evidence"].strip():
            issues.append(f"{row['id']} 验证通过但缺少证据")
        if row["verification"] == "failed":
            issues.append(f"{row['id']} 验证未通过")
    runtime = result["runtime"]
    if runtime["status"] == "passed" and (runtime["method"] == "none" or not runtime["evidence"].strip()):
        issues.append("业务验证通过但缺少实际验证方式或证据")
    if runtime["status"] == "n/a" and not runtime["evidence"].strip():
        issues.append("业务验证不适用但缺少依据")
    if runtime["status"] == "failed":
        issues.append("开发环境业务验证失败")
    return issues


def runtime_soft_warnings(result: dict) -> list[str]:
    """开发环境业务验证的提示，不参与任务阻断。"""
    runtime = result.get("runtime") or {}
    status = runtime.get("status", "pending")
    warnings = []
    if status == "pending":
        warnings.append("开发环境业务验证待执行；该状态不阻塞复核或任务完成")
    if status == "n/a":
        warnings.append("开发环境业务验证标记为不适用；该状态不阻塞复核或任务完成")
    for row in result.get("requirements", []):
        if row["status"] == "covered" and not all(row[k].strip() for k in ("entry", "target", "change")):
            warnings.append(f"{row['id']} 已记录覆盖，入口、对象或改动说明尚未补齐；不阻塞收尾")
    return warnings


def load_task_result(db: Session, item: WorkItem, package: Path, *, updates: dict | None = None, run_id: str | None = None) -> tuple[dict, list[str]]:
    """共享交付预检与收尾校验；仅读取，不回写工作包或事件。"""
    path = package / RESULT_FILE
    if not path.resolve().is_relative_to(package.resolve()) or path.stat().st_size > 256_000:
        raise ValueError("结果文件越界或超过 256 KB")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if updates:
        payload = _merge_result_updates(payload, updates)
    if run_id is None:
        run = db.query(ExecutionRun).filter_by(work_item_id=item.id).order_by(ExecutionRun.started_at.desc()).first()
        run_id = run.id if run else None
    _fill_snapshot_changes(db, item, package, payload, run_id)
    normalized, notes = _normalize_result_payload(payload, package)
    result = TaskResult.model_validate(normalized).model_dump()
    if result["work_item_id"] != item.id:
        raise ValueError("结果文件不属于当前任务")
    expected = _requirements(db, item)
    actual = [{"id": row["id"], "requirement": row["requirement"]} for row in result["requirements"]]
    def canonical(rows):
        return [{**row, "requirement": row["requirement"].replace("\r\n", "\n").replace("\r", "\n")} for row in rows]
    if canonical(actual) != canonical(expected):
        raise ValueError("需求条目被遗漏、替换或重复，请保留系统预置的 id 和 requirement")
    for change in result["platform_changes"]:
        for evidence_path in filter(None, (part.strip() for part in re.split(r"[;；\n]+", change["evidence"]))):
            evidence = (package / evidence_path).resolve()
            if not evidence.is_relative_to(package.resolve()) or not evidence.is_relative_to((package / CONTRACT["work_package"]["evidence_dir"]).resolve()) or not evidence.is_file():
                raise ValueError(f"平台对象 {change['target']} 缺少本工作包内的审计证据文件：{evidence_path}")
    for artifact in result["report"]["deliverables"]:
        path = package / artifact["path"]
        if Path(artifact["path"]).is_absolute() or not path.resolve().is_relative_to(package.resolve()) or not path.is_file():
            raise ValueError(f"成果文件不存在或越出工作包：{artifact['path']}")
    _fill_recorded_evidence(db, item, result, run_id)
    if len((json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode("utf-8")) > 256_000:
        raise ValueError("合并后的任务结果超过 256 KB，请改用证据文件引用")
    return result, notes


def report_deliverables(result: dict | None, package: Path | None) -> list[dict]:
    if not result or package is None:
        return []
    artifacts = list((result.get("report") or {}).get("deliverables", []))
    # 历史任务未单列成果，沿用需求证据中已引用的说明文档，不扫描整个工作包。
    if not artifacts:
        for row in result.get("requirements", []):
            for path in re.findall(r"evidence/[^\s;；、，。()\[\]<>]+\.md", row.get("evidence", "")):
                artifacts.append({"title": Path(path).stem, "path": path})
    found = {}
    for artifact in artifacts:
        relative = Path(artifact["path"])
        path = package / relative
        if not relative.is_absolute() and path.is_file() and path.resolve().is_relative_to(package.resolve()):
            found.setdefault(relative.as_posix(), {"title": artifact["title"], "path": relative.as_posix()})
    return list(found.values())


def record_task_result(db: Session, item: WorkItem, package: Path | None, run_id: str) -> bool:
    if package is None:
        return False
    path = package / RESULT_FILE
    if not path.exists() and latest_task_result(db, item.id) is None:
        return False  # 兼容尚未采用结构化结果的历史任务。
    try:
        result, normalization_issues = load_task_result(db, item, package, run_id=run_id)
        previous = latest_task_result(db, item.id) or {}
        changes = {change["target"]: change for change in previous.get("platform_changes", [])}
        changes.update({change["target"]: change for change in result["platform_changes"]})
        result["platform_changes"] = list(changes.values())
        fuyun_issues = verification_issues(db, item.id, run_id, result, package)
        issues = [*result_issues(result), *fuyun_issues]
        soft_warnings = runtime_soft_warnings(result)
        if issues and result["runtime"]["status"] == "passed":
            result["runtime"]["status"] = "pending"
            soft_warnings = runtime_soft_warnings(result)
        if normalization_issues and path.is_file() and not path.is_symlink():
            path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        payload = {
            **result,
            "run_id": run_id,
            "issues": issues,
            "fuyun_verification_issues": fuyun_issues,
            "soft_warnings": soft_warnings,
            "normalization_notes": normalization_issues,
        }
        latest = db.query(TaskEvent).filter(TaskEvent.work_item_id == item.id, TaskEvent.kind.in_(["task_result", "task_result_prepared", "task_result_warning"])).order_by(TaskEvent.id.desc()).first()
        if previous == payload and (latest.kind == "task_result" or json.loads(latest.payload).get("issues") == issues):
            return False
        _event(db, item.id, "task_result", "已保存结构化任务结果", payload)
        if normalization_issues:
            _event(db, item.id, "task_result_normalized", "结构化任务结果已兼容归一化", {"run_id": run_id, "notes": normalization_issues})
        if issues:
            _event(
                db,
                item.id,
                "task_result_warning",
                "需求覆盖或验证证据不完整：" + "；".join(issues),
                {"run_id": run_id, "issues": issues, "fuyun_verification_issues": fuyun_issues, "soft_warnings": soft_warnings},
            )
    except (OSError, ValueError, ValidationError) as exc:
        _event(
            db,
            item.id,
            "task_result_warning",
            f"结构化任务结果未通过校验：{exc}",
            {
                "run_id": run_id,
                "issues": [str(exc)],
                "soft_warnings": ["开发环境业务验证状态暂无法解析；该状态不阻塞任务完成"],
                "invalid_result": True,
            },
        )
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
    result = {
        **result,
        "issues": result.get("issues", result_issues(result)),
        "soft_warnings": result.get("soft_warnings", runtime_soft_warnings(result)),
    }
    if latest.kind == "task_result_warning":
        result["issues"] = payload["issues"]
        result["soft_warnings"] = payload.get("soft_warnings", runtime_soft_warnings(result))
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


def platform_change_details(result: dict | None) -> list[dict]:
    """兼容历史记录中的 Python 字典文本，转换为可读展示字段。"""
    def structured(value):
        if isinstance(value, str) and value.strip().startswith(("{", "[")):
            try:
                return ast.literal_eval(value)
            except (ValueError, SyntaxError):
                pass
        return value

    labels = {
        "original_columns": "原字段数", "current_columns": "现字段数", "columns": "字段数",
        "buttons": "按钮数", "r2_column_count_change": "本轮字段数变化", "isSync": "同步状态",
        "state_column": "状态字段", "type": "字段类型", "default": "默认值", "dictionary": "字典",
        "snapshot_column": "快照字段", "snapshot_type": "快照类型", "r2_changed_fields": "本轮改动",
        "other221_columns_unchanged": "其他字段保持不变", "appGroupId": "应用 ID", "groupId": "应用 ID",
        "enable": "启用状态", "caller": "调用入口", "node": "节点 ID", "parentId": "所属编排",
        "executeIndex": "执行顺序", "isPersistence": "持久化配置", "transition": "状态流转",
        "preserved_states": "保留状态", "legacy_normalization": "历史数据兼容", "sql_sha256": "SQL 摘要",
        "button_script_unchanged": "按钮脚本保持不变", "permission": "权限标识",
        "isImport": "允许导入", "isExport": "允许导出", "dict_type": "字典类型",
        "sqlKey": "值字段", "sqlText": "文案字段", "mapping": "状态映射", "isCache": "缓存", "isRemote": "远程字典",
        "changed": "本轮改动",
    }

    def readable(value):
        if value is None:
            return "未记录"
        if isinstance(value, bool):
            return "是" if value else "否"
        if isinstance(value, dict):
            return "；".join(f"{labels.get(key, key)}：{readable(val)}" for key, val in value.items())
        if isinstance(value, list):
            return "、".join(readable(val) for val in value)
        return str(value)

    details = []
    for change in (result or {}).get("platform_changes", []):
        content = structured(change.get("change", ""))
        after = structured(change.get("version_after", ""))
        before = change.get("version_before", "")
        basis = ""
        if isinstance(after, dict):
            before, after, basis = after.get("before"), after.get("after"), after.get("basis", "")
        version = f"{readable(None if before == '' else before)} → {readable(None if after == '' else after)}" if before not in (None, "") or after not in (None, "") else ""
        details.append({
            "name": change["name"], "target": change["target"],
            "code": change.get("code", ""), "code_path": change.get("code_path", ""),
            "code_before": change.get("code_before", ""), "code_after": change.get("code_after", ""),
            "status": "已回滚" if change.get("status") == "reverted" else "已变更",
            "description": "" if isinstance(content, dict) else readable(content),
            "properties": [{"label": labels.get(key, key), "value": readable(value)} for key, value in content.items()] if isinstance(content, dict) else [],
            "version": version, "version_basis": basis,
            "evidence": [path.strip() for path in re.split(r"[;；\n]+", change.get("evidence", "")) if path.strip()],
        })
    return details
