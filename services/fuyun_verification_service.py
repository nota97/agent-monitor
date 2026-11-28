"""将当前运行的浮云验证证据接入交付校验，不用无关成功覆盖失败。"""
from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path

from sqlalchemy.orm import Session

from models.workbench import Blocker, ExecutionRun, TaskEvent, WorkItem
from services.fuyun_snapshot_service import SNAPSHOT_PAIR_SUFFIX


def _evidence_json(package: Path, filename: str, expected_hash: str | None = None) -> tuple[dict, str]:
    path = (package / filename).resolve()
    root = (package / "evidence").resolve()
    if not root.is_relative_to(package.resolve()) or not path.is_relative_to(root):
        raise ValueError("验证证据必须位于本工作包 evidence 内")
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if expected_hash is not None and digest != expected_hash:
        raise ValueError("验证证据已变化")
    return json.loads(data), digest


def _case_evidence(payload: dict, check: dict, package: Path) -> tuple[dict, dict]:
    if not payload.get("summary_sha256") or not payload.get("response_sha256", {}).get(check["check_id"]):
        raise ValueError("缺少记录时的证据哈希")
    summary, _ = _evidence_json(package, payload["summary_path"], payload["summary_sha256"])
    case = next(row for row in summary["checks"] if row["check_id"] == check["check_id"])
    if any(case.get(key) != check.get(key) for key in ("request_id", "status", "scope", "phase", "view_code", "http_status")):
        raise ValueError("验证事件与证据不一致")
    body, _ = _evidence_json(package, case["evidence"], payload["response_sha256"][check["check_id"]])
    if not isinstance(body, dict) or not 200 <= case["http_status"] < 300 or body.get("success") is False or (
            "code" in body and (type(body["code"]) not in (int, str) or body["code"] not in (0, 200, "0", "200"))):
        raise ValueError("请求未业务成功")
    return case, body


def _equivalent_array_min(old: TaskEvent, new: TaskEvent, old_check: dict, new_check: dict, package: Path) -> bool:
    before, after = json.loads(old.payload), json.loads(new.payload)
    if old.work_item_id != new.work_item_id or old.id >= new.id or not before.get("run_id") or after.get("kind") != "platform" or (
            before.get("run_id"), before.get("behavior_revision", 1), before.get("kind")) != (
            after.get("run_id"), after.get("behavior_revision", 1), "platform"):
        return False
    if old_check.get("status") != "failed" or new_check.get("status") != "passed" or not old_check.get("request_id") or (
            old_check["request_id"] != new_check.get("request_id")):
        return False
    try:
        left, original = _case_evidence(before, old_check, package)
        right, replacement = _case_evidence(after, new_check, package)
        # 顶层 timestamp 不参与业务结果；其余数据必须一致，不能把真实失败当成断言误用。
        canonical = lambda body: json.dumps({k: v for k, v in body.items() if k != "timestamp"}, sort_keys=True, ensure_ascii=False)
        if canonical(original) != canonical(replacement) or not left["checks"] or len(left["checks"]) != len(right["checks"]):
            return False
        changed = False
        for a, b in zip(left["checks"], right["checks"]):
            spec = lambda check: {key: check.get(key) for key in ("path", "op", "expected", "field")}
            if not b["passed"]:
                return False
            if spec(a) == spec(b) and a["passed"]:
                continue
            value = original
            for key in a["path"].split("."):
                value = value[int(key)] if isinstance(value, list) else value[key]
            threshold = a["expected"]
            if a["passed"] or a["op"] != "min" or not isinstance(value, list) or (
                    type(threshold) not in (int, float) or not math.isfinite(threshold)) or a.get("field") != b.get("field"):
                return False
            if not (b["path"] == a["path"] + ".length" and b["op"] == "min" and type(b["expected"]) in (int, float)
                    and b["expected"] == threshold) and not (
                    threshold == 1 and b["path"] == a["path"] and b["op"] == "non_empty" and b["expected"] is True):
                return False
            changed = True
        return changed
    except (OSError, ValueError, KeyError, TypeError, IndexError, StopIteration):
        return False


def verification_corrections(db: Session, item_id: str, run_id: str | None, package: Path | None) -> dict:
    """只认可有完整、未变更证据的受限纠错；读取不产生事件。"""
    if package is None or not run_id:
        return {}
    events = db.query(TaskEvent).filter_by(work_item_id=item_id).filter(
        TaskEvent.kind.in_(["fuyun_verification", "fuyun_verification_correction"])).order_by(TaskEvent.id).all()
    verifications, corrections = {}, {}
    for event in events:
        payload = json.loads(event.payload or "{}")
        if payload.get("run_id") != run_id:
            continue
        if event.kind == "fuyun_verification":
            verifications[event.id] = event
        elif payload.get("rule") == "array_min_length_v1":
            old, new = verifications.get(payload.get("original_event_id")), verifications.get(payload.get("replacement_event_id"))
            if old is None or new is None:
                continue
            a = next((c for c in json.loads(old.payload).get("checks", []) if c.get("check_id") == payload.get("original_check_id")), {})
            b = next((c for c in json.loads(new.payload).get("checks", []) if c.get("check_id") == payload.get("replacement_check_id")), {})
            if _equivalent_array_min(old, new, a, b, package):
                corrections[(old.id, a["check_id"])] = new.id
    return corrections


def _sample_unavailable_evidence(db: Session, item_id: str, run_id: str, package: Path, decision: dict) -> None:
    blocker = db.get(Blocker, decision["blocker_id"])
    if not blocker or (blocker.work_item_id, blocker.run_id, blocker.status) != (item_id, run_id, "approved") or not (blocker.response or "").strip():
        raise ValueError("缺少本任务、本轮已批准且有明确回复的人工决策")
    if decision["human_response"] != blocker.response or not decision["reason"].strip():
        raise ValueError("人工决策不一致或缺少处置原因")
    cases = []
    for prefix in ("original", "confirmation"):
        event = db.get(TaskEvent, decision[f"{prefix}_event_id"])
        if not event or event.work_item_id != item_id or event.kind != "fuyun_verification":
            raise ValueError("验证事件不属于本任务")
        payload = json.loads(event.payload)
        if (payload.get("run_id"), payload.get("behavior_revision", 1), payload.get("kind")) != (run_id, decision["behavior_revision"], "platform"):
            raise ValueError("验证事件不属于指定运行或行为版本")
        check = next(c for c in payload["checks"] if c["check_id"] == decision[f"{prefix}_check_id"])
        case, body = _case_evidence(payload, check, package)
        if case.get("phase") in {"basic", "race"} or case.get("scope") != "runtime" or (
                case.get("endpoint", "").split("?")[0] != "/api/eform/engine/viewEngine/queryViewListPage"):
            raise ValueError("仅支持业务只读样本定位，不支持基础查询、竞态或其他检查")
        if body.get("result", {}).get("records") != [] or body["result"].get("total") != 0:
            raise ValueError("样本定位并非成功请求的零条结果")
        cases.append((case, body))
    (original, before), (confirmation, after) = cases
    failed = [c for c in original["checks"] if not c["passed"]]
    if original["status"] != "failed" or not failed or any(c.get("path") != "result.records" or c.get("op") != "all_eq" for c in failed):
        raise ValueError("原失败不只是空正样本 all_eq 断言，不能按样本不可用处置")
    if confirmation["status"] != "passed" or not all(c["passed"] for c in confirmation["checks"]) or not any(
            c.get("path") == "result.records.length" and c.get("op") == "eq" and type(c.get("expected")) is int and c["expected"] == 0
            for c in confirmation["checks"]):
        raise ValueError("复查未明确证实零条样本")
    canonical = lambda body: {k: v for k, v in body.items() if k != "timestamp"}
    if not original.get("request_id") or original["request_id"] != confirmation.get("request_id") or (
            original["endpoint"] != confirmation["endpoint"] or canonical(before) != canonical(after)):
        raise ValueError("复查必须是相同请求、相同空结果")
    if decision["confirmation_event_id"] <= decision["original_event_id"]:
        raise ValueError("必须使用原失败之后的复查记录")
    plan = (package / decision["manual_plan"]).resolve()
    if not plan.is_relative_to((package / "evidence").resolve()) or not plan.is_relative_to(package.resolve()) or not plan.is_file():
        raise ValueError("人工验收步骤必须在当前工作包 evidence 内")
    content = plan.read_bytes()
    if not content.strip() or hashlib.sha256(content).hexdigest() != decision["manual_plan_sha256"]:
        raise ValueError("人工验收证据为空或已变化")


def sample_unavailable_dispositions(db: Session, item_id: str, run_id: str | None, package: Path | None) -> dict:
    if not package or not run_id:
        return {}
    decisions = {}
    for event in db.query(TaskEvent).filter_by(work_item_id=item_id, kind="fuyun_sample_unavailable").order_by(TaskEvent.id):
        decision = json.loads(event.payload)
        if decision.get("run_id") != run_id:
            continue
        try:
            _sample_unavailable_evidence(db, item_id, run_id, package, decision)
        except (OSError, ValueError, KeyError, TypeError, IndexError, StopIteration):
            continue
        decisions[(decision["original_event_id"], decision["original_check_id"])] = {"event_id": event.id, **decision}
    return decisions


def record_sample_unavailable(db: Session, item: WorkItem, run_id: str, package: Path, *, original_event_id: int,
                              original_check_id: str, confirmation_event_id: int, confirmation_check_id: str,
                              blocker_id: str, reason: str, manual_plan: str) -> dict:
    """维护入口：人工批准的空样本检查转待验，原验证事件保持不变。"""
    run = db.query(ExecutionRun).filter_by(work_item_id=item.id).order_by(ExecutionRun.started_at.desc()).first()
    if item.status not in {"running", "blocked", "review"} or not run or run.id != run_id:
        raise ValueError("只能处置当前任务运行的验证")
    original = db.get(TaskEvent, original_event_id)
    blocker = db.get(Blocker, blocker_id)
    plan = (package / manual_plan).resolve()
    # 先限制路径再读取，不能借维护入口读取工作包外文件。
    if not plan.is_relative_to(package.resolve()) or not plan.is_relative_to((package / "evidence").resolve()):
        raise ValueError("人工验收步骤必须在当前工作包 evidence 内")
    decision = {"run_id": run_id, "behavior_revision": json.loads(original.payload).get("behavior_revision", 1) if original else None,
        "original_event_id": original_event_id, "original_check_id": original_check_id,
        "confirmation_event_id": confirmation_event_id, "confirmation_check_id": confirmation_check_id,
        "blocker_id": blocker_id, "human_response": blocker.response if blocker else None, "reason": reason,
        "manual_plan": str(plan.relative_to(package.resolve())), "manual_plan_sha256": hashlib.sha256(plan.read_bytes()).hexdigest(),
        "status": "sample_unavailable", "effective_status": "pending"}
    _sample_unavailable_evidence(db, item.id, run_id, package, decision)
    for previous in sample_unavailable_dispositions(db, item.id, run_id, package).values():
        if {k: v for k, v in previous.items() if k != "event_id"} == decision:
            return previous
    event = TaskEvent(work_item_id=item.id, kind="fuyun_sample_unavailable", message="人工确认样本不可用，原失败保留，转待人工验证",
                      payload=json.dumps(decision, ensure_ascii=False))
    db.add(event)
    db.flush()
    return {"event_id": event.id, **decision}


def record_verification(db: Session, item_id: str, payload: dict, package: Path | None) -> None:
    payload = dict(payload)
    if package is not None:
        try:
            summary, payload["summary_sha256"] = _evidence_json(package, payload["summary_path"])
            payload["response_sha256"] = {c["check_id"]: _evidence_json(package, c["evidence"])[1]
                                          for c in summary.get("checks", []) if c.get("evidence")}
        except (OSError, ValueError, KeyError, TypeError):
            payload.pop("summary_sha256", None)
            payload.pop("response_sha256", None)
    current = TaskEvent(work_item_id=item_id, kind="fuyun_verification", message="已记录浮云定向验证结果",
                        payload=json.dumps(payload, ensure_ascii=False))
    db.add(current)
    db.flush()
    if package is None:
        return
    corrected = verification_corrections(db, item_id, payload.get("run_id"), package)
    for old in db.query(TaskEvent).filter_by(work_item_id=item_id, kind="fuyun_verification").filter(TaskEvent.id < current.id).all():
        for a in json.loads(old.payload or "{}").get("checks", []):
            if (old.id, a.get("check_id")) in corrected:
                continue
            for b in payload.get("checks", []):
                if _equivalent_array_min(old, current, a, b, package):
                    db.add(TaskEvent(work_item_id=item_id, kind="fuyun_verification_correction",
                        message="数组数值断言已由同请求等价修正替代，原失败保留", payload=json.dumps({
                            "rule": "array_min_length_v1", "run_id": payload["run_id"],
                            "behavior_revision": payload.get("behavior_revision", 1),
                            "original_event_id": old.id, "original_check_id": a["check_id"],
                            "replacement_event_id": current.id, "replacement_check_id": b["check_id"],
                            "original_summary_sha256": json.loads(old.payload)["summary_sha256"],
                            "replacement_summary_sha256": payload["summary_sha256"],
                        }, ensure_ascii=False)))
                    break
    db.flush()


def record_race_requirements(db: Session, item_id: str, package: Path | None) -> None:
    """独立记录写入登记，工具中途返回/抛错也不丢失交付约束。"""
    if package is None or not (package / "evidence/fuyun-race-requirements.json").exists():
        return
    state, _ = _evidence_json(package, "evidence/fuyun-race-requirements.json")
    known = {json.loads(e.payload or "{}").get("id") for e in db.query(TaskEvent).filter_by(
        work_item_id=item_id, kind="fuyun_race_requirement").all()}
    for row in state["requirements"]:
        if row["id"] not in known:
            db.add(TaskEvent(work_item_id=item_id, kind="fuyun_race_requirement", message="已登记浮云竞态风险，待定向验证",
                payload=json.dumps({k: row[k] for k in ("id", "key", "target", "behavior_revision", "before_sha256", "after_sha256", "known_failed")}, ensure_ascii=False)))
    db.flush()


def _race_proof(package: Path, row: dict, payload: dict, revision: int) -> bool:
    try:
        summary, _ = _evidence_json(package, payload["summary_path"], payload["summary_sha256"])
        check = next(c for c in summary["checks"] if c.get("requirement_id") == row["id"] and c.get("phase") == "race")
        if payload.get("behavior_revision", 1) != revision or check["status"] != "passed" or check["behavior_revision"] != revision:
            return False
        if any(check.get(k) != row["result"].get(k) for k in ("evidence", "evidence_sha256", "binding")):
            return False
        proof, _ = _evidence_json(package, check["evidence"], check["evidence_sha256"])
        if proof["requirement_id"] != row["id"] or proof["binding"] != check["binding"] or proof["files"] != check["files"]:
            return False
        files = proof["files"]
        for file in files.values():
            # 脚本也可为非 JSON；此处只核对路径和字节哈希。
            path = (package / file["path"]).resolve()
            root = (package / "evidence").resolve()
            if not root.is_relative_to(package.resolve()) or not path.is_relative_to(root) or hashlib.sha256(path.read_bytes()).hexdigest() != file["sha256"]:
                return False
        if files["before"]["sha256"] != row["before_sha256"] or files["after"]["sha256"] != row["after_sha256"]:
            return False
        manifest, _ = _evidence_json(package, files["manifest"]["path"], files["manifest"]["sha256"])
        case = next(c for c in manifest["cases"] if c["requirement_id"] == row["id"])
        if any(case[k] != row[k] for k in ("target", "before_sha256", "after_sha256")) or case["behavior_revision"] != revision or case["assertions"] != proof["assertions"]:
            return False
        if not proof["assertions"]:
            return False
        order, _ = _evidence_json(package, files["order"]["path"], files["order"]["sha256"])
        if not isinstance(order, list) or not order:
            return False
        verdicts = {}
        for phase in ("before", "after"):
            report = proof[phase]
            if report["protocol"] != 1 or report["phase"] != phase or report["target"] != row["target"] or report["behavior_revision"] != revision or (
                    report["snapshot_sha256"] != files[phase]["sha256"] or report["fixture_sha256"] != files["fixture"]["sha256"] or
                    report["order_sha256"] != files["order"]["sha256"] or report["request_order"] != order):
                return False
            checks = []
            for assertion in proof["assertions"]:
                value = report["observations"]
                for key in assertion["path"].split("."):
                    value = value[int(key)] if isinstance(value, list) else value[key]
                checks.append(json.dumps(value, sort_keys=True) == json.dumps(assertion["expected"], sort_keys=True))
            verdicts[phase] = all(checks)
        return not verdicts["before"] and verdicts["after"]
    except (OSError, ValueError, KeyError, TypeError, IndexError, StopIteration):
        return False


def race_verification_issues(db: Session, item_id: str, result: dict, package: Path | None) -> list[str]:
    if package is None:
        return []
    expected = {}
    legacy_failures = set()
    for event in db.query(TaskEvent).filter_by(work_item_id=item_id, kind="race_reproduction_failed").all():
        payload = json.loads(event.payload or "{}")
        if payload.get("target") and not payload.get("requirement_id"):
            legacy_failures.add(payload["target"])
    for event in db.query(TaskEvent).filter_by(work_item_id=item_id, kind="fuyun_race_requirement").order_by(TaskEvent.id).all():
        row = json.loads(event.payload)
        expected[row["key"]] = row
    path = package / "evidence/fuyun-race-requirements.json"
    if not path.exists() and not expected:
        return [f"浮云竞态验证失败：{target}；旧失败需由有效成对验证解除" for target in sorted(legacy_failures)]
    try:
        state, _ = _evidence_json(package, str(path))
        rows = {row["key"]: row for row in state["requirements"]}
        if state["version"] != 1 or any(key not in rows or any(rows[key].get(k) != row.get(k) for k in (
                "id", "target", "behavior_revision", "before_sha256", "after_sha256")) for key, row in expected.items()):
            return ["浮云竞态风险登记缺失或与写入记录不一致；请恢复本任务登记"]
    except (OSError, ValueError, KeyError, TypeError):
        return ["浮云竞态风险登记不可用，不能确认交付状态"]
    events = [json.loads(e.payload or "{}") for e in db.query(TaskEvent).filter_by(
        work_item_id=item_id, kind="fuyun_verification").order_by(TaskEvent.id).all()]
    issues = []
    for row in rows.values():
        valid = row.get("result", {}).get("status") == "passed" and any(
            _race_proof(package, row, payload, result.get("behavior_revision", 1)) for payload in reversed(events))
        if valid:
            legacy_failures.discard(row["target"])
            continue
        failed = row.get("known_failed") or expected.get(row["key"], {}).get("known_failed") or row.get("result", {}).get("status") == "failed" or any(
            c.get("check_id") == f"race:{row['key']}" and c.get("requirement_id") == row["id"] and c.get("status") == "failed"
            for payload in events for c in payload.get("checks", []))
        if failed:
            issues.append(f"浮云竞态验证失败：{row['target']}；阻止交付，允许继续修配置后重新验证")
        elif (result.get("runtime") or {}).get("status") == "passed":
            issues.append(f"浮云竞态验证待验：{row['target']}；缺少当前版本有效成对证据，runtime 不能标记为 passed")
    for target in sorted(legacy_failures):
        if not any(target in issue and "失败" in issue for issue in issues):
            issues.append(f"浮云竞态验证失败：{target}；旧失败需由有效成对验证解除")
    return issues


def verification_issues(db: Session, item_id: str, run_id: str | None, result: dict, package: Path | None = None) -> list[str]:
    race_issues = race_verification_issues(db, item_id, result, package)
    if not run_id:
        return race_issues
    latest = {}
    corrections = verification_corrections(db, item_id, run_id, package)
    dispositions = sample_unavailable_dispositions(db, item_id, run_id, package)
    events = db.query(TaskEvent).filter_by(work_item_id=item_id, kind="fuyun_verification").order_by(TaskEvent.id).all()
    for event in events:
        payload = json.loads(event.payload)
        if payload.get("run_id") != run_id:
            continue
        checks = payload.get("checks") or [{
            "check_id": f"{payload.get('kind')}:{payload.get('target') or ''}",
            "name": payload.get("target") or payload.get("kind") or "浮云验证",
            "status": payload.get("status"),
            "scope": "runtime" if payload.get("runtime") in {"passed", "failed"} else "configuration",
        }]
        for check in checks:
            if check.get("phase") == "race":
                continue  # 竞态按任务登记和完整证据校验，跨轮次保留失败约束。
            key = check.get("check_id")
            if (event.id, key) in corrections:
                continue
            if not key or check.get("status") == "skipped":
                continue
            previous = latest.get(key, {})
            if previous.get("status") in {"failed", "timeout"} and check.get("status") == "pending":
                continue  # 403或断网不能证明之前的500已经修复。
            latest[key] = {**check, "event_id": event.id, "behavior_revision": payload.get("behavior_revision", 1),
                           "completed_at": payload.get("completed_at") or event.created_at.timestamp() * 1000}

    issues = list(race_issues)
    runtime = result.get("runtime") or {}
    revision = result.get("behavior_revision", 1)
    for check in latest.values():
        label = check.get("name") or check["check_id"]
        decision = dispositions.get((check["event_id"], check["check_id"]))
        if decision and decision["behavior_revision"] == revision:
            if runtime.get("status") != "pending":
                issues.append(f"浮云检查 {label} 样本不可用，已转人工验证；runtime 必须保持 pending")
            continue
        if check.get("status") in {"failed", "timeout"}:
            http = f"（HTTP {check['http_status']}）" if check.get("http_status") else ""
            issues.append(f"浮云验证失败：{label}{http}；修复后重跑同一检查，不能用其他检查通过替代")
        elif check.get("status") == "pending" and check.get("scope") == "runtime" and runtime.get("status") == "passed":
            issues.append(f"浮云业务验证待验：{label}；runtime 不能标记为 passed")
        elif check.get("status") == "passed" and check["behavior_revision"] != revision and runtime.get("status") == "passed":
            issues.append(f"浮云验证 {label} 只覆盖旧行为版本，当前版本为 {revision}；请重新验证")

    # 明确记录为列表改动的对象必须有基础查询；人工回归仍沿用原有验收方式。
    if runtime.get("method") == "manual":
        return issues
    basic = [check for check in latest.values() if check.get("phase") == "basic" and check["behavior_revision"] == revision]
    for change in result.get("platform_changes", []):
        if not change.get("target", "").startswith("view:") or change.get("status") == "reverted":
            continue
        code = change.get("code", "").strip()
        changed_at = 0
        if package:
            # 原生写入审计的时间代表配置写入；报告、说明等普通证据更新不使验证失效。
            for name in re.split(r"[;；\n]+", change.get("evidence", "")):
                path = (package / name.strip()).resolve()
                if path.name.endswith(("-审计.md", SNAPSHOT_PAIR_SUFFIX)) and path.is_relative_to(package.resolve()) and path.is_file():
                    changed_at = max(changed_at, path.stat().st_mtime * 1000)
        covered = any(check.get("view_code") == code and check["completed_at"] >= changed_at for check in basic)
        if code and not covered:
            issues.append(f"列表 {code} 缺少本轮业务账号基础查询或证据早于当前改动；先用 fuyun_verify(view_codes=[\"{code}\"]) 验证")
        elif not code and runtime.get("status") == "passed":
            issues.append(f"列表 {change['target']} 缺少 viewCode，无法核对基础查询覆盖；请补 platform_changes.code")
    return issues
