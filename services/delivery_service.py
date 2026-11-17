from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy.orm import Session

from contracts import CONTRACT
from models.workbench import ExecutionRun, Project, WorkItem
from services.task_result_service import RESULT_FILE, load_task_result, result_issues, runtime_soft_warnings
from services.workbench_service import (
    _acceptance_matrix, acceptance_matrix_markdown, add_event, latest_reviewer_snapshot, work_package_path,
)

BEGIN = "<!-- workbench:delivery:start -->"
END = "<!-- workbench:delivery:end -->"
COMPACT = "<!-- workbench:report:compact -->"


def _line(value: str) -> str:
    return " ".join(value.split())


def delivery_section(result: dict, reviewer: dict) -> str:
    summary = result.get("report") or {}
    changes = list(dict.fromkeys(_line(row["change"]) for row in result["requirements"] if row["change"].strip()))
    change = _line(summary.get("change", "")) or "；".join(changes) or "未记录改动结论"
    verification = _line(summary.get("verification", ""))
    if not verification:
        applicable = [row for row in result["requirements"] if row["status"] != "n/a"]
        verification = f"需求验证 {sum(row['verification'] == 'passed' for row in applicable)}/{len(applicable)} 项通过" if applicable else "无适用验证项"
    runtime = result["runtime"]
    if runtime["status"] == "passed":
        verification += "；业务验证通过（仅已记录范围）"
    elif runtime["status"] == "n/a":
        verification += "；业务验证不适用"
    if reviewer.get("execution_status") == "skipped":
        standards, spec = summary.get("standards") or "未记录", summary.get("spec") or "未记录"
        review_note = "（主 Agent 自检，独立复核未启用）"
    else:
        standards, spec = reviewer.get("standards_status") or "unknown", reviewer.get("spec_status") or "unknown"
        review_note = "" if reviewer.get("execution_status") == "completed" else "（独立复核未完成）"
    verification += f"；Standards：{_line(standards)}；Spec：{_line(spec)}{review_note}"
    todos = []
    if runtime["status"] in {"pending", "failed"}:
        todos.append("业务待验" if runtime["status"] == "pending" else "业务验证失败")
    todo = summary.get("todo", "").strip()
    if todo:
        todos.append(_line(todo))
    elif runtime["status"] in {"pending", "failed"}:
        todos.append(_line(runtime["evidence"]) or "补齐实际入口、输入及预期后验证，详见任务结果")
    unverified = [row["id"] for row in result["requirements"] if row["status"] != "n/a" and row["verification"] == "pending"]
    if unverified and not todo and runtime["status"] not in {"pending", "failed"}:
        todos.append(f"另有{len(unverified)}项需求待验，见验证明细")
    blockers = reviewer.get("blockers")
    if blockers and blockers.strip().lower() not in {"none", "无"}:
        todos.append("复核阻断：" + _line(blockers))
    lines = [COMPACT, BEGIN, f"**改动：** {change}", "", f"**验证：** {verification}"]
    if todos:
        lines.extend(["", "**待办：** " + "；".join(todos)])
    evidence_dir = CONTRACT["work_package"]["evidence_dir"]
    lines.extend(["", f"**证据：** [验证及变更明细]({RESULT_FILE}) · [验收矩阵](验收矩阵.md) · [原始记录]({evidence_dir}/)", END])
    return "\n".join(lines)


def prepare_delivery(db: Session, item: WorkItem, project: Project, run_id: str | None = None, *, check_only: bool = False) -> dict:
    started = time.monotonic()
    if not check_only and item.status not in {"running", "blocked", "review"}:
        raise ValueError("只有执行中或待复核任务可以生成交付材料；历史任务可使用 check_only")
    if run_id:
        run = db.get(ExecutionRun, run_id)
        if run is None or run.work_item_id != item.id:
            raise ValueError("运行记录不属于当前任务")
        if not check_only:
            latest = db.query(ExecutionRun).filter_by(work_item_id=item.id).order_by(ExecutionRun.started_at.desc()).first()
            if latest is None or latest.id != run_id:
                raise ValueError("只能更新当前运行的交付材料")
    package = work_package_path(item, project)
    if package is None:
        raise ValueError("任务没有工作包")
    if run_id is None:
        latest = db.query(ExecutionRun).filter_by(work_item_id=item.id).order_by(ExecutionRun.started_at.desc()).first()
        run_id = latest.id if latest else None
    try:
        result, notes = load_task_result(db, item, package)
    except (OSError, ValueError, ValidationError) as exc:
        if isinstance(exc, ValidationError):
            issues = [".".join(map(str, e["loc"])) + ": " + e["msg"] for e in exc.errors()]
        else:
            issues = [str(exc)]
        return {"valid": False, "issues": issues, "soft_warnings": [], "generated": []}
    issues = result_issues(result)
    response = {"valid": not issues, "issues": issues, "soft_warnings": runtime_soft_warnings(result),
                "normalization_notes": notes, "generated": []}
    if issues:
        return response
    report = delivery_section(result, latest_reviewer_snapshot(db, item.id, run_id, result["behavior_revision"])) + "\n"
    response["summary"] = report.replace(COMPACT, "").replace(BEGIN, "").replace(END, "").strip()
    if check_only:
        return response

    matrix = _acceptance_matrix(item)
    updates = {row["id"]: row for row in result["acceptance"]}
    # 旧工作包没有 acceptance 时保持原有状态；业务层始终以 runtime 为准。
    for row in matrix:
        update = updates.get(row["id"])
        if update:
            row.update(status=update["status"], evidence=update["evidence"])
        if row["id"] == "runtime":
            row.update(status=result["runtime"]["status"], evidence=result["runtime"]["evidence"])
    report_path = package / CONTRACT["work_package"]["report_file"]
    matrix_path = package / "验收矩阵.md"
    # 受控生成只更新当前工作包中的普通文件。
    for path in [package / RESULT_FILE, report_path, matrix_path]:
        if path.is_symlink() or not path.resolve().is_relative_to(package.resolve()):
            raise ValueError("交付文件不能是符号链接或越出工作包")
    previous_report = report_path.read_text(encoding="utf-8") if report_path.is_file() else ""
    if previous_report.strip() and not previous_report.startswith(COMPACT):
        evidence_dir = package / CONTRACT["work_package"]["evidence_dir"]
        archive = evidence_dir / f"report-before-compact-{hashlib.sha256(previous_report.encode()).hexdigest()[:12]}.md"
        if evidence_dir.is_symlink() or archive.is_symlink() or not archive.resolve().is_relative_to(package.resolve()):
            raise ValueError("报告归档不能越出工作包")
        evidence_dir.mkdir(exist_ok=True)
        if not archive.exists():
            archive.touch(mode=0o600)
            archive.write_text(previous_report, encoding="utf-8")
            response["generated"].append(str(archive.relative_to(package)))
    item.acceptance_matrix = json.dumps(matrix, ensure_ascii=False)
    for path, content in [(package / RESULT_FILE, json.dumps(result, ensure_ascii=False, indent=2) + "\n"),
                          (matrix_path, acceptance_matrix_markdown(item)), (report_path, report)]:
        if not path.is_file() or path.read_text(encoding="utf-8") != content:
            path.write_text(content, encoding="utf-8")
            response["generated"].append(path.name)
    add_event(db, item.id, "delivery_prepared", "已校验并生成交付材料", {
        "run_id": run_id, "duration_ms": round((time.monotonic() - started) * 1000),
        "generated": response["generated"], "behavior_revision": result["behavior_revision"],
    })
    return response
