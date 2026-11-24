from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from urllib.parse import quote

from pydantic import ValidationError
from sqlalchemy.orm import Session

from contracts import CONTRACT
from models.workbench import ExecutionRun, Project, WorkItem
from services.fuyun_verification_service import verification_issues
from services.task_result_service import RESULT_FILE, load_task_result, report_deliverables, result_issues, runtime_soft_warnings
from services.workbench_service import (
    _acceptance_matrix, acceptance_matrix_markdown, add_event, work_item_mode, work_package_path,
)

BEGIN = "<!-- workbench:delivery:start -->"
END = "<!-- workbench:delivery:end -->"
COMPACT = "<!-- workbench:report:compact -->"


def _line(value: str) -> str:
    return " ".join(value.split())


def delivery_section(result: dict, reviewer: dict, package: Path | None = None) -> str:
    summary = result.get("report") or {}
    changes = list(dict.fromkeys(_line(row["change"]) for row in result["requirements"] if row["change"].strip()))
    change = _line(summary.get("change", "")) or "；".join(changes) or "未记录改动结论"
    verification = _line(summary.get("verification", ""))
    if not verification:
        verification = ("本轮检查结果及范围见验证明细；业务覆盖范围以实际业务验证证据为准"
                        if result.get("verification_records") else "验证范围及原失败复验结果未概括，详见任务结果中的逐项证据")
    checks = {row["id"]: row for row in result.get("acceptance", [])}
    scope_notes = []
    for key, label in (("code", "局部测试/静态检查"), ("platform", "配置回读")):
        row = checks.get(key)
        if row and row.get("evidence", "").strip():
            status = {"passed": "已记录通过", "failed": "未通过", "pending": "待验证", "n/a": "不适用"}.get(row["status"], row["status"])
            scope_notes.append(f"{label}：{status}，范围见证据")
    if scope_notes:
        verification += "；" + "；".join(scope_notes)
    unavailable = [check.get("name") or check["check_id"] for record in result.get("verification_records", [])
                   for check in record.get("checks", []) if check.get("disposition", {}).get("status") == "sample_unavailable"]
    if unavailable:
        verification += "；样本不可用，已按人工决策转待验证（原断言失败保留）：" + "、".join(unavailable)
    runtime = result["runtime"]
    if runtime["status"] == "passed":
        verification += "；业务验证通过（仅已记录范围）"
    elif runtime["status"] == "n/a":
        verification += "；业务验证不适用"
    execution = reviewer.get("execution_status")
    if execution == "skipped" or (execution != "completed" and (summary.get("standards") or summary.get("spec"))):
        standards, spec = summary.get("standards") or "未记录", summary.get("spec") or "未记录"
        review_note = "（主 Agent 自检，独立复核未启用）" if execution == "skipped" else "（主 Agent 自检，独立复核未完成）"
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
    unverified = [row["id"] for row in result["requirements"] if row["status"] != "n/a" and row["verification"] == "pending"]
    if unverified and not todo and runtime["status"] not in {"pending", "failed"}:
        todos.append(f"另有{len(unverified)}项需求待验，见验证明细")
    blockers = reviewer.get("blockers")
    if blockers and blockers.strip().lower() not in {"none", "无"}:
        todos.append("复核阻断：" + _line(blockers))
    lines = [COMPACT, BEGIN, f"**改动：** {change}"]
    details = [value for value in changes if value != change]
    if details:
        lines.extend(["", *[f"- {value}" for value in details]])
    artifacts = report_deliverables(result, package)
    if artifacts:
        lines.extend(["", "**成果文件：**", "", *[f"- [{row['title']}]({quote(row['path'])})" for row in artifacts]])
    if todos:
        lines.extend(["", "**待办：** " + "；".join(todos)])
    lines.extend(["", "<details>", "<summary>验证结论与覆盖范围</summary>", "", f"**验证：** {verification}"])
    evidence_dir = CONTRACT["work_package"]["evidence_dir"]
    lines.extend(["", f"**证据：** [验证及变更明细]({RESULT_FILE}) · [验收矩阵](验收矩阵.md) · [原始记录]({evidence_dir}/)", "", "</details>", END])
    return "\n".join(lines)


def _delivery_artifact_issues(item: WorkItem, package: Path) -> list[str]:
    if work_item_mode(item) != "delivery":
        return []
    issues = []
    # 报告和矩阵由本入口生成；缺文件不阻断生成，只拦截不安全的写入目标。
    for name in ("验收矩阵.md", CONTRACT["work_package"]["report_file"]):
        path = package / name
        if (path.exists() or path.is_symlink()) and (
                not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(package.resolve())):
            issues.append(f"交付文件不能是符号链接、目录或越出工作包：{name}")
    return issues


def prepare_delivery(db: Session, item: WorkItem, project: Project, run_id: str | None = None, *, check_only: bool = False, updates: dict | None = None) -> dict:
    started = time.monotonic()
    if not check_only and item.status not in {"running", "blocked", "review"}:
        raise ValueError("只有执行中或待复核任务可以生成交付材料；历史任务可使用 check_only")
    if updates and item.status == "done":
        raise ValueError("历史任务仅可检查现有结果，不能提交更新")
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
        result, notes = load_task_result(db, item, package, updates=updates, run_id=run_id)
    except (OSError, ValueError, ValidationError) as exc:
        if isinstance(exc, ValidationError):
            issues = [".".join(map(str, e["loc"])) + ": " + e["msg"] for e in exc.errors()]
        else:
            issues = [str(exc)]
        return {"valid": False, "issues": issues, "soft_warnings": [], "generated": []}
    issues = [*result_issues(result), *verification_issues(db, item.id, run_id, result, package), *_delivery_artifact_issues(item, package)]
    response = {"valid": not issues, "issues": issues, "soft_warnings": runtime_soft_warnings(result),
                "normalization_notes": notes, "generated": []}
    if issues:
        return response
    report = delivery_section(result, result["reviewer"], package) + "\n"
    response["summary"] = report.replace(COMPACT, "").replace(BEGIN, "").replace(END, "").strip()
    if check_only:
        return response

    matrix = _acceptance_matrix(item)
    acceptance_updates = {row["id"]: row for row in result["acceptance"]}
    # 旧工作包没有 acceptance 时保持原有状态；业务层始终以 runtime 为准。
    for row in matrix:
        update = acceptance_updates.get(row["id"])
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
