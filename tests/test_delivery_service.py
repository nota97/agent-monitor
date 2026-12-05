import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.workbench import router
from database.session import Base, get_db
from models.workbench import ExecutionRun, Project, TaskEvent, WorkItem
from services.delivery_service import BEGIN, COMPACT, prepare_delivery
from services.fuyun_snapshot_service import SNAPSHOT_PAIR_SUFFIX, snapshot_diff
from services.task_result_service import RESULT_FILE
from services.workbench_service import add_event, ensure_work_package


@pytest.fixture
def delivery(tmp_path):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        project = Project(id=1, name="test", repo_path=str(tmp_path))
        item = WorkItem(id="item", title="修复保存", description="保留发票号", project_id=1, mode="delivery", status="running")
        run = ExecutionRun(id="run", work_item_id="item", session_id="session", prompt="fix")
        db.add_all([project, item, run])
        db.flush()
        package = ensure_work_package(db, item, project)
        result = json.loads((package / RESULT_FILE).read_text())
        for row in result["requirements"]:
            row.update(status="covered", entry="保存入口", target="form:123", change="修复保存回调")
        result["acceptance"][0].update(status="passed", evidence="已逐项覆盖需求，证据见原始 diff")
        (package / RESULT_FILE).write_text(json.dumps(result, ensure_ascii=False))
        (package / "完成报告.md").write_text("# 改动摘要\n\n## 根因\n\n保留我写的叙述与人工步骤。\n")
        db.commit()
        yield db, project, item, package, result


def test_preparation_archives_old_narrative_is_idempotent_and_keeps_runtime_pending(delivery):
    db, project, item, package, result = delivery
    result.pop("report", None)  # 已有工作包没有摘要字段也能迁移。
    (package / RESULT_FILE).write_text(json.dumps(result, ensure_ascii=False))
    first = prepare_delivery(db, item, project, "run")
    assert first["valid"] is True
    assert "验收矩阵.md" not in first["generated"]
    assert set(first["generated"]) >= {RESULT_FILE, "完成报告.md"}
    report = (package / "完成报告.md").read_text()
    archives = list((package / "evidence").glob("report-before-compact-*.md"))
    assert len(archives) == 1 and "保留我写的叙述" in archives[0].read_text()
    assert "保留我写的叙述" not in report
    assert "业务待验" in report
    assert "<summary>验证结论与覆盖范围</summary>" in report and "保留发票号" not in report
    assert "**交付" not in report
    assert "**证据：**" in report
    assert "## 浮云平台变更" not in report
    from services.workbench_service import extract_fuyun_change_summary_for_item
    assert extract_fuyun_change_summary_for_item(item) == "无浮云平台变更。"
    before = {p.name: p.read_bytes() for p in package.iterdir() if p.is_file()}
    assert prepare_delivery(db, item, project, "run")["generated"] == []
    assert before == {p.name: p.read_bytes() for p in package.iterdir() if p.is_file()}
    assert (package / "完成报告.md").read_text().count(BEGIN) == 1
    assert len(list((package / "evidence").glob("report-before-compact-*.md"))) == 1


def _record_snapshot(db, item, package, name, target, before, after, run_id="run"):
    audit = package / "evidence" / f"{name}-审计.md"
    pair = audit.with_suffix(SNAPSHOT_PAIR_SUFFIX)
    pair.write_text(json.dumps({"version": 1, "target": target, "instance": "https://test.invalid",
                                "before": before, "after": after}), encoding="utf-8")
    add_event(db, item.id, "fuyun_write_completed", "审计", {
        "run_id": run_id, "target": target, "audit_path": str(audit),
        "snapshot_diff": snapshot_diff(package, str(audit), target),
    })
    db.flush()
    return pair.relative_to(package).as_posix()


def test_delivery_fills_platform_changes_from_current_snapshots(delivery):
    db, project, item, package, _ = delivery
    before = {"id": "123", "formName": "保存表单", "formCode": "saveForm", "modifyVersion": 3, "formModel": {"label": "旧"}}
    middle = {**before, "modifyVersion": 4, "formModel": {"label": "中间"}}
    after = {**middle, "modifyVersion": 5, "formModel": {"label": "新"}}
    first = _record_snapshot(db, item, package, "first", "form:123", before, middle)
    second = _record_snapshot(db, item, package, "second", "form:123", middle, after)
    _record_snapshot(db, item, package, "old", "form:456", {"id": "456"}, {"id": "456", "label": "old"}, "old-run")
    _record_snapshot(db, item, package, "noop", "form:789", {"id": "789"}, {"id": "789", "updateTime": 8})
    path = package / RESULT_FILE
    original = path.read_bytes()
    updates = {"platform_changes": [{"target": "form:123", "change": "改了保存按钮的提示"}]}
    assert prepare_delivery(db, item, project, "run", updates=updates, check_only=True)["valid"]
    assert path.read_bytes() == original
    assert prepare_delivery(db, item, project, "run", updates=updates)["valid"]
    result = json.loads(path.read_text())
    change, = result["platform_changes"]
    assert change["name"] == "保存表单" and change["code"] == "saveForm"
    assert change["change"] == "改了保存按钮的提示"
    assert (change["version_before"], change["version_after"]) == ("3", "5")
    assert change["evidence"].split(";") == [first, second]
    assert result["runtime"]["status"] == "pending"
    assert prepare_delivery(db, item, project, "run")["generated"] == []


def test_snapshot_view_still_requires_basic_business_query(delivery):
    db, project, item, package, _ = delivery
    before = {"id": "456", "viewCode": "orders", "viewVersion": 1}
    _record_snapshot(db, item, package, "view", "view:456", before, {**before, "viewVersion": 2})
    checked = prepare_delivery(db, item, project, "run", check_only=True)
    assert not checked["valid"]
    assert any("列表 orders 缺少本轮业务账号基础查询" in issue for issue in checked["issues"])


def test_reviewer_updates_both_axes_but_other_run_is_not_reused(delivery):
    db, project, item, package, _ = delivery
    db.add(TaskEvent(work_item_id=item.id, kind="reviewer_completed", message="review", payload=json.dumps({
        "run_id": "old-run", "standards_status": "pass", "spec_status": "block", "behavior_revision": 1})))
    db.flush()
    prepare_delivery(db, item, project, "run")
    assert "Standards：unknown" in (package / "完成报告.md").read_text()
    db.add(TaskEvent(work_item_id=item.id, kind="reviewer_completed", message="review", payload=json.dumps({
        "run_id": "run", "standards_status": "pass", "spec_status": "block", "behavior_revision": 1, "blockers": "缺少入口"})))
    db.flush()
    prepare_delivery(db, item, project, "run")
    report = (package / "完成报告.md").read_text()
    assert "Standards：pass" in report and "Spec：block" in report and "缺少入口" in report


@pytest.mark.parametrize("mutation", ["requirement", "enum", "evidence", "runtime"])
def test_invalid_result_returns_specific_errors_without_writing(delivery, mutation):
    db, project, item, package, result = delivery
    if mutation == "requirement":
        result["requirements"][0]["requirement"] = "其他需求"
    elif mutation == "enum":
        result["runtime"]["status"] = "ok"
    elif mutation == "evidence":
        result["platform_changes"] = [{"target": "form:1", "name": "表单", "change": "保存", "evidence": "../outside.json"}]
    else:
        result["runtime"].update(status="passed", method="none", evidence="离线检查")
    (package / RESULT_FILE).write_text(json.dumps(result))
    before = {p.name: p.read_bytes() for p in package.iterdir() if p.is_file()}
    response = prepare_delivery(db, item, project, "run")
    assert response["valid"] is False and response["issues"]
    if mutation == "enum":
        assert "runtime.status" in response["issues"][0]
    assert before == {p.name: p.read_bytes() for p in package.iterdir() if p.is_file()}


def test_local_api_uses_same_preparation_and_read_only_history_check(delivery):
    db, project, item, package, _ = delivery
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    client = TestClient(app)
    response = client.post("/api/workbench/items/item/delivery/prepare", json={"run_id": "run"})
    assert response.status_code == 200 and response.json()["valid"]
    item.status = "done"
    db.commit()
    before = (package / "完成报告.md").read_bytes()
    assert client.post("/api/workbench/items/item/delivery/prepare", json={}).status_code == 400
    assert client.post("/api/workbench/items/item/delivery/prepare", json={"check_only": True}).json()["valid"]
    assert (package / "完成报告.md").read_bytes() == before


def test_missing_generated_artifacts_do_not_block_but_unsafe_paths_do(delivery):
    db, project, item, package, _ = delivery
    legacy_matrix = package / "验收矩阵.md"
    legacy_matrix.write_text("旧工作包矩阵\n", encoding="utf-8")
    checked = prepare_delivery(db, item, project, "run", check_only=True)
    assert checked["valid"] is True
    assert legacy_matrix.read_text(encoding="utf-8") == "旧工作包矩阵\n"

    (package / "完成报告.md").unlink()
    for name in ("开发切片.md", "验证记录.md", "复核记录.md"):
        (package / name).write_text("legacy", encoding="utf-8")
    legacy = prepare_delivery(db, item, project, "run", check_only=True)
    assert legacy["valid"] is True
    assert prepare_delivery(db, item, project, "run")["valid"]
    assert (package / "完成报告.md").is_file() and (package / RESULT_FILE).is_file()
    outside = package.parent / "outside.md"
    outside.write_text("不可覆盖")
    (package / "完成报告.md").unlink()
    (package / "完成报告.md").symlink_to(outside)
    assert not prepare_delivery(db, item, project, "run", check_only=True)["valid"]
    assert outside.read_text() == "不可覆盖"


def test_matrix_and_description_gaps_are_normalized_without_inventing_a_pass(delivery):
    db, project, item, package, result = delivery
    result["behavior_revision"] = 2  # 版本变化不等于发生了新的失败。
    result["requirements"][0]["entry"] = ""
    result["acceptance"][2].update(status="passed", evidence="")
    result["acceptance"][4].update(status="passed", evidence="离线检查")
    (package / RESULT_FILE).write_text(json.dumps(result))
    response = prepare_delivery(db, item, project, "run")
    assert response["valid"] and any("入口" in warning for warning in response["soft_warnings"])
    saved = json.loads((package / RESULT_FILE).read_text())
    assert saved["acceptance"][2]["status"] == saved["acceptance"][4]["status"] == "pending"
    response = prepare_delivery(db, item, project, "run", updates={
        "runtime": {"status": "passed", "method": "api", "evidence": "保存入口输入发票号123，保存后回查仍为123"}})
    assert response["valid"]  # 真实范围说明无需固定文本前缀。


def test_local_checks_do_not_become_a_business_pass_summary(delivery):
    db, project, item, package, result = delivery
    for row in result["requirements"]:
        row.update(verification="passed", evidence="evidence/unit-test.json")
    result["acceptance"][1].update(status="passed", evidence="表单配置已回读")
    result["acceptance"][2].update(status="passed", evidence="Mock 回调测试，未覆盖实际加载时序")
    result["runtime"].update(method="manual", evidence="原单据刷新后联系人是否显示待验；测试未覆盖原生加载顺序")
    (package / RESULT_FILE).write_text(json.dumps(result, ensure_ascii=False))
    response = prepare_delivery(db, item, project, "run")
    assert response["valid"]
    report = (package / "完成报告.md").read_text()
    assert "需求验证 1/1 项通过" not in report
    assert "原失败复验结果未概括" in report
    assert "局部测试/静态检查：已记录通过" in report
    assert "配置回读：已记录通过" in report
    assert "业务待验" in report and "业务验证通过" not in report
    assert "未覆盖原生加载顺序" not in report  # 完整待验步骤保留在 runtime.evidence。
    assert "未覆盖原生加载顺序" in json.loads((package / RESULT_FILE).read_text())["runtime"]["evidence"]


def test_reviewer_source_context_contains_user_facts_without_agent_conclusions(delivery):
    db, _, item, _, _ = delivery
    item.prompt = "测试账号只能读取原单据"
    item.next_prompt = "刷新后联系人仍为空"
    item.result_summary = "Agent 声称所有测试通过"
    for kind, payload in [
        ("review_rejected", {"feedback": "保存后重新打开仍为空"}),
        ("supplement_sent", {"message": "检查原生挂载顺序"}),
        ("model_response", {"text": "Agent 推断根因已经解决"}),
    ]:
        db.add(TaskEvent(work_item_id=item.id, kind=kind, message=kind, payload=json.dumps(payload)))
    db.commit()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    with TestClient(app) as client:
        response = client.get("/api/workbench/items/item/review/context")
        assert response.status_code == 200
        context = response.json()
        assert context["description"] == "保留发票号"
        assert context["user_prompt"] == item.prompt
        assert context["current_feedback"] == item.next_prompt
        assert [row["text"] for row in context["feedback_history"]] == ["保存后重新打开仍为空", "检查原生挂载顺序"]
        assert "Agent" not in response.text
        assert client.get("/api/workbench/items/missing/review/context").status_code == 404


def test_reviewer_context_projects_current_evidence_without_full_objects(delivery):
    db, _, item, package, result = delivery
    result["behavior_revision"] = 4
    result["failure_evidence"] = [{"symptom": "保存失败", "observed": "回调未执行", "source": "evidence/before.json", "decision": "核对保存路径"}]
    result["report"] = {"change": "实现摘要待核对", "verification": "配置已回读，业务待验"}
    result["runtime"] = {"status": "pending", "method": "none", "evidence": "真实入口尚未执行"}
    audit = package / "evidence" / "audit.md"
    audit.write_text("已有审计")
    result["platform_changes"] = [{"target": "form:1", "name": "保存表单", "code": "saveForm", "code_path": "events.save",
        "change": "调整保存路径", "code_before": "不应注入的完整配置", "code_after": "不应注入的大对象",
        "evidence": "evidence/audit.md"}]
    (package / RESULT_FILE).write_text(json.dumps(result, ensure_ascii=False))
    db.add(TaskEvent(work_item_id=item.id, kind="fuyun_verification", message="验证记录", payload=json.dumps({
        "run_id": "run", "behavior_revision": 4, "kind": "platform", "status": "pending", "runtime": "pending",
        "summary_path": "evidence/check.json", "response": "无关运行元数据",
        "checks": [{"check_id": "save", "name": "保存业务入口", "status": "pending", "scope": "runtime",
                    "reason": "样本不足", "evidence": "evidence/response.json", "response_body": "不应注入的长响应"}],
    })))
    db.commit()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    with TestClient(app) as client:
        response = client.get("/api/workbench/items/item/review/context")
        assert response.status_code == 200
        context = response.json()
    assert context["description"] == "保留发票号"
    assert context["behavior_revision"] == 4
    assert context["failure_evidence"][0]["source"] == "evidence/before.json"
    assert context["result_source"]["run_id"] == "run"
    assert context["result_source"]["kind"] == "work_package"
    implementation = context["implementation"]
    assert implementation["change_summary"] == "实现摘要待核对"
    assert implementation["runtime"]["status"] == "pending"
    assert implementation["verification_records"][0]["behavior_revision"] == 4
    assert implementation["verification_records"][0]["checks"][0]["reason"] == "样本不足"
    assert implementation["platform_changes"][0]["evidence"] == "evidence/audit.md"
    assert "不应注入" not in response.text and "无关运行元数据" not in response.text


def test_reviewer_context_marks_unreadable_current_result_as_historical(delivery):
    db, _, _, package, _ = delivery
    (package / RESULT_FILE).write_text("not valid JSON")
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    with TestClient(app) as client:
        context = client.get("/api/workbench/items/item/review/context").json()
    assert context["description"] == "保留发票号"
    assert context["result_source"]["kind"] == "recorded"
    assert "当前结果文件不可用" in context["result_source"]["error"]
    assert context["implementation"]["runtime"]["status"] == "pending"


def test_runtime_completion_updates_report_after_reviewer(delivery, monkeypatch):
    from services import pi_workbench_service as service

    db, project, item, package, _ = delivery
    repo = Path(project.repo_path) / "backend"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    (repo / "existing.txt").write_text("already staged\n")
    subprocess.run(["git", "add", "--", "existing.txt"], cwd=repo, check=True)
    baseline = service.capture_review_baseline(project.repo_path)
    (repo / "new-source.py").write_text("pass\n")
    platform_copy = repo / "db/fuyun/other-task/form.json"
    platform_copy.parent.mkdir(parents=True)
    platform_copy.write_text('{"formModel": {}}')
    index_before = (repo / ".git/index").read_bytes()
    prepare_delivery(db, item, project, "run")
    db.add(TaskEvent(work_item_id=item.id, kind="reviewer_completed", message="review", payload=json.dumps({
        "run_id": "run", "standards_status": "pass", "spec_status": "pass", "behavior_revision": 1, "blockers": "无"})))
    db.commit()
    factory = sessionmaker(bind=db.bind)
    runtime = service.PiRuntime(item.id, "run", project, "session", "fix", "delivery", str(package))
    runtime.review_baseline = baseline
    runtime.final_text = "已完成"
    monkeypatch.setattr(service, "SessionLocal", factory)
    monkeypatch.setattr(service, "_runtimes", {item.id: runtime})
    monkeypatch.setattr(service, "_work_package_strays", lambda *args: [])
    monkeypatch.setattr(service, "_notify", Mock())
    runtime._complete()
    assert (repo / ".git/index").read_bytes() == index_before
    with factory() as refreshed:
        assert refreshed.query(TaskEvent).filter_by(work_item_id=item.id, kind="git_files_staged").count() == 0
        assert refreshed.get(WorkItem, item.id).status == "review"
        assert "Standards：pass" in refreshed.get(WorkItem, item.id).result_summary
        assert "业务待验" in refreshed.get(WorkItem, item.id).result_summary
        assert "已完成" not in refreshed.get(WorkItem, item.id).result_summary
        assert COMPACT not in refreshed.get(WorkItem, item.id).result_summary
    report = (package / "完成报告.md").read_text()
    assert "Standards：pass" in report and "Spec：pass" in report
    assert "业务待验" in report


def test_managed_delivery_returns_real_validation_failure_for_repair(delivery):
    from services.pi_workbench_service import PiRuntime

    db, project, item, package, result = delivery
    prepare_delivery(db, item, project, "run")
    result["requirements"][0]["verification"] = "failed"
    (package / RESULT_FILE).write_text(json.dumps(result))
    runtime = PiRuntime(item.id, "run", project, "session", "fix", "delivery", str(package))
    runtime.send = Mock()
    assert runtime._check_task_result(db, item, db.get(ExecutionRun, "run")) is False
    assert "验证未通过" in runtime.send.call_args.args[0]["message"]


def test_disabled_reviewer_report_records_skip_without_claiming_pass(delivery):
    db, project, item, package, _ = delivery
    item.reviewer_enabled = False
    response = prepare_delivery(db, item, project, "run")
    assert response["valid"]
    report = (package / "完成报告.md").read_text()
    assert "主 Agent 自检，独立复核未启用" in report
    assert "Standards：pass" not in report
    assert "Spec：pass" not in report


@pytest.mark.parametrize("reviewer_status", ["skipped", "failed"])
def test_json_summary_retains_actionable_todo_and_risk_without_promoting_runtime(delivery, reviewer_status):
    db, project, item, package, result = delivery
    item.reviewer_enabled = reviewer_status != "skipped"
    if reviewer_status == "failed":
        db.add(TaskEvent(work_item_id=item.id, kind="reviewer_failed", message="review", payload=json.dumps({
            "run_id": "run", "behavior_revision": 1})))
        db.flush()
    result["report"] = {"change": "首行承载物流，其余行清空", "verification": "隔离回归6/6通过",
                        "todo": "未部署；发布后刷新样本123，先保存快照，清空值不可自动恢复。",
                        "standards": "通过", "spec": "代码规则通过，真实刷新待验"}
    (package / RESULT_FILE).write_text(json.dumps(result, ensure_ascii=False))
    prepared = prepare_delivery(db, item, project, "run")
    report = (package / "完成报告.md").read_text()
    assert "隔离回归6/6通过" in report and "清空值不可自动恢复" in report
    assert "Standards：通过" in report and "Spec：代码规则通过" in report
    assert ("独立复核未完成" if reviewer_status == "failed" else "独立复核未启用") in report
    assert "业务待验" in report and "业务验证通过" not in report
    assert "**交付" not in report and "需求与验证明细" not in report
    assert json.loads((package / RESULT_FILE).read_text())["runtime"]["status"] == "pending"
    assert COMPACT not in prepared["summary"] and BEGIN not in prepared["summary"]


def test_completed_report_omits_empty_todo_and_keeps_current_reviewer_revision(delivery):
    db, project, item, package, result = delivery
    result["behavior_revision"] = 2
    result["failure_evidence"] = [{"symptom": "保存未生效", "observed": "字段仍为空", "source": "evidence/before.json", "decision": "修正赋值"}]
    for row in result["requirements"]:
        row.update(verification="passed", evidence="evidence/test.json")
    result["runtime"].update(status="passed", method="api", evidence="runtime: 保存入口，输入123后查询结果一致")
    result["acceptance"][4].update(status="passed", evidence=result["runtime"]["evidence"])
    result["report"] = {"verification": "保存和查询通过"}
    (package / RESULT_FILE).write_text(json.dumps(result, ensure_ascii=False))
    db.add(TaskEvent(work_item_id=item.id, kind="reviewer_completed", message="old review", payload=json.dumps({
        "run_id": "run", "behavior_revision": 1, "standards_status": "pass", "spec_status": "pass"})))
    db.flush()
    prepared = prepare_delivery(db, item, project, "run")
    assert prepared["valid"]
    report = (package / "完成报告.md").read_text()
    assert "**待办" not in report and "业务验证通过" in report
    assert "Standards：unknown" in report and "Spec：unknown" in report
    assert "行为版本" not in report


def test_compact_report_keeps_platform_changes_in_json(delivery):
    from services.workbench_service import extract_fuyun_change_summary_for_item

    db, project, item, package, result = delivery
    (package / "evidence" / "platform.json").write_text('{}')
    result["platform_changes"] = [{"name": "查询字段", "target": "view:123", "change": "增加发票号查询", "evidence": "evidence/platform.json"}]
    (package / RESULT_FILE).write_text(json.dumps(result, ensure_ascii=False))
    assert prepare_delivery(db, item, project, "run")["valid"]
    report = (package / "完成报告.md").read_text()
    assert "## 浮云平台变更" not in report
    assert "view:123" in extract_fuyun_change_summary_for_item(item)


def test_compact_report_refresh_uses_json_and_keeps_history_read_only(delivery, monkeypatch):
    from services import pi_workbench_service as service

    db, project, item, package, result = delivery
    result["report"] = {"change": "修正当前保存回调", "verification": "定向验证通过", "todo": "补齐账号后实跑保存"}
    (package / RESULT_FILE).write_text(json.dumps(result, ensure_ascii=False))
    prepare_delivery(db, item, project, "run")
    item.session_id, item.status = "session", "done"
    db.commit()
    before = {str(p.relative_to(package)): p.read_bytes() for p in package.rglob('*') if p.is_file()}
    monkeypatch.setattr(service, "SessionLocal", sessionmaker(bind=db.bind))
    monkeypatch.setattr(service, "_latest_pi_report", Mock(side_effect=AssertionError("结构化报告不再依赖模型最终回复")))
    assert service.refresh_review_report(item.id)
    db.expire_all()
    assert "修正当前保存回调" in db.get(WorkItem, item.id).result_summary
    assert "过期的长报告" not in db.get(WorkItem, item.id).result_summary
    assert before == {str(p.relative_to(package)): p.read_bytes() for p in package.rglob('*') if p.is_file()}


def test_report_archive_rejects_symlinked_evidence_directory(delivery, tmp_path):
    db, project, item, package, _ = delivery
    outside = tmp_path / 'outside'
    outside.mkdir()
    (package / 'evidence').rmdir()
    (package / 'evidence').symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="归档不能越出工作包"):
        prepare_delivery(db, item, project, "run")
    assert list(outside.iterdir()) == []
    assert "保留我写的叙述" in (package / '完成报告.md').read_text()


def test_report_lists_real_deliverables_and_keeps_verification_collapsed(delivery):
    from services.task_result_service import record_task_result
    from services.workbench_service import item_dict

    db, project, item, package, result = delivery
    artifact = package / "evidence" / "单损耗 来源说明.md"
    artifact.write_text("# 来源说明\n表头与明细独立存储。", encoding="utf-8")
    result["report"] = {"change": "表头合并两张当前表，明细通过head_id关联",
                        "deliverables": [{"title": "单损耗来源说明", "path": "evidence/单损耗 来源说明.md"}]}
    (package / RESULT_FILE).write_text(json.dumps(result, ensure_ascii=False))
    assert prepare_delivery(db, item, project, "run")["valid"]
    report = (package / "完成报告.md").read_text()
    assert report.index("单损耗来源说明") < report.index("<details>") < report.index("**验证：**")
    assert record_task_result(db, item, package, "run")
    assert item_dict(db, item)["deliverables"] == result["report"]["deliverables"]
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    client = TestClient(app)
    response = client.get("/api/workbench/items/item/files", params={"path": "evidence/单损耗 来源说明.md"})
    assert response.status_code == 200 and "表头与明细独立存储" in response.text
    assert response.headers["content-type"].startswith("text/plain")
    assert response.headers["content-disposition"].startswith("inline")
    outside = package.parent / "private.txt"
    outside.write_text("secret")
    (package / "evidence" / "linked.txt").symlink_to(outside)
    for path in ("../private.txt", str(outside), "evidence/linked.txt", "evidence/missing.md"):
        assert client.get("/api/workbench/items/item/files", params={"path": path}).status_code == 404
    assert client.get("/api/workbench/items/missing/files", params={"path": "x"}).status_code == 404


def test_legacy_report_recovers_referenced_document_without_rewriting_history(delivery):
    from services.task_result_service import report_deliverables

    _, _, _, package, result = delivery
    (package / "evidence" / "单损耗数据来源梳理.md").write_text("说明正文")
    result.pop("report", None)
    result["requirements"][0]["evidence"] = "evidence/单损耗数据来源梳理.md；evidence/platform.json；详见evidence/单损耗数据来源梳理.md第5节"
    before = (package / RESULT_FILE).read_bytes()
    assert report_deliverables(result, package) == [{"title": "单损耗数据来源梳理", "path": "evidence/单损耗数据来源梳理.md"}]
    assert (package / RESULT_FILE).read_bytes() == before


def test_delivery_rejects_missing_or_external_declared_artifact(delivery):
    db, project, item, package, result = delivery
    for path in ("../outside.txt", "evidence/missing.md"):
        result["report"] = {"deliverables": [{"title": "说明", "path": path}]}
        (package / RESULT_FILE).write_text(json.dumps(result))
        prepared = prepare_delivery(db, item, project, "run")
        assert prepared["valid"] is False
        assert "成果文件不存在或越出工作包" in prepared["issues"][0]


def verification_event(db, item, check_id, status, *, behavior_revision=1, completed_at=None, **fields):
    db.add(TaskEvent(work_item_id=item.id, kind="fuyun_verification", message="验证", payload=json.dumps({
        "run_id": "run", "kind": "platform", "status": status,
        "behavior_revision": behavior_revision, "completed_at": completed_at, "checks": [{
            "check_id": check_id, "name": "列表基础查询：orders", "scope": "runtime",
            "phase": "basic", "view_code": "orders", "status": status, **fields,
        }],
    })))
    db.flush()


def test_single_delivery_update_preserves_identity_and_imports_current_evidence(delivery):
    db, project, item, package, original = delivery
    verification_event(db, item, "orders-basic", "passed", http_status=200)
    verification_event(db, item, "old-check", "passed", behavior_revision=2)
    db.add(TaskEvent(work_item_id=item.id, kind="fuyun_verification", message="other run", payload=json.dumps({
        "run_id": "other-run", "behavior_revision": 1, "status": "passed"})))
    db.add(TaskEvent(work_item_id=item.id, kind="reviewer_completed", message="review", payload=json.dumps({
        "run_id": "run", "behavior_revision": 1, "standards_status": "pass", "spec_status": "pass"})))
    db.flush()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    updates = {"requirements": [{"id": "R1", "change": "保存时保留原发票号"}],
               "report": {"change": "保存时保留原发票号"},
               "runtime": {"evidence": "缺少可写样本，保存链路仍待验"}}
    before = {p: p.read_bytes() for p in package.rglob('*') if p.is_file()}
    with TestClient(app) as client:
        preview = client.post("/api/workbench/items/item/delivery/prepare", json={"run_id": "run", "check_only": True, "updates": updates})
        assert preview.json()["valid"] and "保存时保留原发票号" in preview.json()["summary"]
        assert before == {p: p.read_bytes() for p in package.rglob('*') if p.is_file()}
        response = client.post("/api/workbench/items/item/delivery/prepare", json={"run_id": "run", "updates": updates})
    assert response.json()["valid"]
    result = json.loads((package / RESULT_FILE).read_text())
    assert result["requirements"][0]["requirement"] == original["requirements"][0]["requirement"]
    assert result["requirements"][0]["entry"] == "保存入口"
    assert result["requirements"][0]["change"] == "保存时保留原发票号"
    assert len(result["verification_records"]) == 1
    assert result["verification_records"][0]["checks"][0]["check_id"] == "orders-basic"
    assert result["reviewer"]["standards_status"] == "pass"
    assert result["runtime"]["status"] == "pending"  # 单个查询通过不能提升整条保存链路。
    assert result["acceptance"][4]["evidence"] == result["runtime"]["evidence"]
    assert prepare_delivery(db, item, project, "run")["generated"] == []


@pytest.mark.parametrize("updates", [
    {"work_item_id": "other"},
    {"requirements": [{"id": "R1", "requirement": "替换原文"}]},
    {"requirements": [{"id": "missing", "change": "遗漏需求"}]},
    {"requirements": [{"id": "R1"}, {"id": "R1"}]},
    {"report": {"todo": "保留待办", "unknown": "typo"}},
    {"runtime": {"status": "ok"}},
    {"report": {"deliverables": [{"title": "越界", "path": "../secret.txt"}]}},
])
def test_invalid_consolidated_update_does_not_write_files_or_events(delivery, updates):
    db, project, item, package, _ = delivery
    before = {p: p.read_bytes() for p in package.rglob('*') if p.is_file()}
    count = db.query(TaskEvent).count()
    response = prepare_delivery(db, item, project, "run", updates=updates)
    assert not response["valid"] and response["issues"]
    assert before == {p: p.read_bytes() for p in package.rglob('*') if p.is_file()}
    assert db.query(TaskEvent).count() == count


def test_runtime_update_syncs_matrix_but_does_not_overwrite_other_layers(delivery):
    db, project, item, package, _ = delivery
    response = prepare_delivery(db, item, project, "run", updates={
        "runtime": {"status": "passed", "method": "api", "evidence": "runtime: 保存入口，输入123后回查发票号保留"}})
    assert response["valid"]
    result = json.loads((package / RESULT_FILE).read_text())
    assert result["acceptance"][4]["status"] == "passed"
    assert result["acceptance"][2]["status"] == "pending"


def test_rejected_requirement_can_be_prepared_before_current_reviewer(delivery):
    from models.workbench import Review
    from services.task_result_service import prepare_task_result, record_task_result

    db, project, item, package, _ = delivery
    record_task_result(db, item, package, "run")
    db.add(Review(id="feedback", work_item_id=item.id, run_id="run", status="rejected",
                  feedback="表体的导入和修改导入按钮里也补充此逻辑"))
    db.add(TaskEvent(work_item_id=item.id, kind="reviewer_completed", message="旧复核", payload=json.dumps({
        "run_id": "previous-run", "behavior_revision": 1, "standards_status": "pass", "spec_status": "pass"})))
    db.flush()
    prepare_task_result(db, item, package)
    before = {p: p.read_bytes() for p in package.rglob("*") if p.is_file()}
    rejected = prepare_delivery(db, item, project, "run")
    assert not rejected["valid"]
    assert "review-feedback" in rejected["issues"][0]
    assert "不是 Reviewer 记录" in rejected["issues"][0]
    assert "requirements" in rejected["issues"][0]
    assert before == {p: p.read_bytes() for p in package.rglob("*") if p.is_file()}

    updates = {"requirements": [{"id": "review-feedback", "entry": "表体导入/修改导入/在线编辑",
        "target": "businessItem:add；businessItem:edit；asyncImport:add；asyncImport:edit",
        "change": "after 节点补值，两个模板版本字段允许空值", "status": "covered",
        "verification": "pending", "evidence": "真实导入写链路待验"}]}
    assert prepare_delivery(db, item, project, "run", check_only=True, updates=updates)["valid"]
    assert before == {p: p.read_bytes() for p in package.rglob("*") if p.is_file()}
    prepared = prepare_delivery(db, item, project, "run", updates=updates)
    assert prepared["valid"]
    assert set(prepared["generated"]) >= {RESULT_FILE, "完成报告.md"}
    saved = json.loads((package / RESULT_FILE).read_text())
    assert saved["requirements"][-1]["requirement"] == "表体的导入和修改导入按钮里也补充此逻辑"
    assert saved["requirements"][-1]["verification"] == saved["runtime"]["status"] == "pending"
    assert saved["reviewer"]["execution_status"] == "unknown"
    assert prepare_delivery(db, item, project, "run", check_only=True)["valid"]


def test_list_500_blocks_delivery_until_same_check_passes(delivery):
    db, project, item, package, result = delivery
    result["runtime"].update(status="passed", method="api", evidence="runtime: Agent 声称通过")
    result["acceptance"][4].update(status="passed", evidence="runtime: Agent 声称通过")
    (package / RESULT_FILE).write_text(json.dumps(result))
    before = (package / "完成报告.md").read_bytes()
    verification_event(db, item, "orders-basic", "failed", http_status=500)
    verification_event(db, item, "orders-basic", "pending", http_status=403)
    verification_event(db, item, "other-config", "passed", phase=None, scope="configuration")
    verification_event(db, item, "orders-basic", "skipped")
    failed = prepare_delivery(db, item, project, "run")
    assert failed["valid"] is False
    assert any("浮云验证失败" in issue and "HTTP 500" in issue for issue in failed["issues"])
    assert (package / "完成报告.md").read_bytes() == before
    verification_event(db, item, "orders-basic", "passed", http_status=200)
    verification_event(db, item, "orders-specific", "failed", phase=None, http_status=200)
    verification_event(db, item, "orders-basic", "passed", http_status=200)
    assert prepare_delivery(db, item, project, "run")["valid"] is False
    verification_event(db, item, "orders-specific", "passed", phase=None, http_status=200)
    assert prepare_delivery(db, item, project, "run")["valid"] is True


def test_changed_list_requires_basic_query_and_pending_cannot_claim_pass(delivery):
    db, project, item, package, result = delivery
    (package / "evidence" / "view-audit.json").write_text('{}')
    result["platform_changes"] = [{"target": "view:123", "code": "orders", "name": "订单列表",
        "change": "增加查询列", "evidence": "evidence/view-audit.json"}]
    (package / RESULT_FILE).write_text(json.dumps(result))
    missing = prepare_delivery(db, item, project, "run")
    assert missing["valid"] is False
    assert any("缺少本轮业务账号基础查询" in issue for issue in missing["issues"])
    verification_event(db, item, "orders-basic", "pending", http_status=403)
    assert prepare_delivery(db, item, project, "run")["valid"] is True
    assert "业务待验" in (package / "完成报告.md").read_text()
    result["runtime"].update(status="passed", method="api", evidence="runtime: Agent 声称通过")
    result["acceptance"][4].update(status="passed", evidence="runtime: Agent 声称通过")
    (package / RESULT_FILE).write_text(json.dumps(result))
    assert prepare_delivery(db, item, project, "run")["valid"] is False
    verification_event(db, item, "orders-basic", "passed", http_status=200)
    assert prepare_delivery(db, item, project, "run")["valid"] is True


def test_list_verification_must_cover_current_revision_and_final_write(delivery):
    db, project, item, package, result = delivery
    audit = package / "evidence" / "view-123-审计.md"
    audit.write_text('写入审计')
    changed_at = audit.stat().st_mtime * 1000
    result["behavior_revision"] = 2
    result["failure_evidence"] = [{"symptom": "列表500", "observed": "旧SQL失败", "source": "evidence/before.json", "decision": "修正SQL"}]
    result["platform_changes"] = [{"target": "view:123", "code": "orders", "name": "订单列表",
        "change": "修正SQL", "evidence": "evidence/view-123-审计.md"}]
    (package / RESULT_FILE).write_text(json.dumps(result))
    verification_event(db, item, "orders-basic", "passed", behavior_revision=1, completed_at=changed_at + 1)
    assert prepare_delivery(db, item, project, "run")["valid"] is False
    verification_event(db, item, "orders-basic", "passed", behavior_revision=2, completed_at=changed_at - 1)
    assert prepare_delivery(db, item, project, "run")["valid"] is False
    verification_event(db, item, "orders-basic", "passed", behavior_revision=2, completed_at=changed_at + 1)
    assert prepare_delivery(db, item, project, "run")["valid"] is True


def test_real_fuyun_failure_returns_to_agent_even_before_managed_report(delivery):
    from services.pi_workbench_service import PiRuntime

    db, project, item, package, _ = delivery
    verification_event(db, item, "orders-basic", "failed", http_status=500)
    runtime = PiRuntime(item.id, "run", project, "session", "fix", "delivery", str(package))
    runtime.send = Mock()
    assert runtime._check_task_result(db, item, db.get(ExecutionRun, "run")) is False
    message = runtime.send.call_args.args[0]["message"]
    assert "HTTP 500" in message and "修复" in message and "重跑同一检查" in message
    assert "本轮仅修复结果文件格式" not in message


def emit_platform_verification(delivery, monkeypatch, *, assertions, response=None, query_payload=None,
                               run_id="run", behavior_revision=1, endpoint="/api/eform/engine/sqlDictEngine/getDictItems?sqlCode=clients", purpose=None):
    """只替代网络，执行真实 JS 断言、证据落盘、Pi 事件接收和交付校验。"""
    import services.pi_workbench_service as runtime_service

    db, project, item, package, _ = delivery
    call_id = str(db.query(TaskEvent).count())
    params = {"kind": "platform", "cases": [{"name": "客户代码和名称", "scope": "runtime",
              "endpoint": endpoint, "query_payload": query_payload or {"customerCode": "002"}, "assertions": assertions}]}
    if purpose:
        params["cases"][0]["purpose"] = purpose
    response = response or {"status": 200, "json": {"success": True, "code": 200, "timestamp": call_id,
                                                   "result": [{"code": "002", "name": "客户"}]}}
    script = """
import { registerFuyunVerify } from './extensions/fuyun-verification.mjs';
import { join } from 'node:path';
let tool;
const [directory, params, response] = process.argv.slice(1);
registerFuyunVerify({ registerTool: value => { tool = value; } }, new Proxy({}, { get: () => () => ({}) }), {
  outputPath: name => join(directory, 'evidence', name), validate: () => {},
  request: async () => JSON.parse(response),
});
const result = await tool.execute('test', JSON.parse(params), undefined, undefined, { cwd: directory });
process.stdout.write(JSON.stringify(result));
"""
    result = json.loads(subprocess.run(["node", "--input-type=module", "-e", script, str(package),
                                       json.dumps(params), json.dumps(response)], cwd=Path(__file__).resolve().parents[1],
                                      capture_output=True, text=True, check=True, timeout=10).stdout)
    monkeypatch.setattr(runtime_service, "SessionLocal", sessionmaker(bind=db.get_bind()))
    runtime = runtime_service.PiRuntime(item.id, run_id, project, "session", "verify", "delivery", str(package))
    runtime._handle_event({"type": "tool_execution_start", "toolName": "fuyun_verify", "toolCallId": call_id, "args": params})
    runtime.tool_timings[call_id]["behavior_revision"] = behavior_revision
    runtime._handle_event({"type": "tool_execution_end", "toolName": "fuyun_verify", "toolCallId": call_id,
                           "result": result, "isError": result["isError"]})
    return db.query(TaskEvent).filter_by(kind="fuyun_verification").order_by(TaskEvent.id.desc()).first()


CLIENT_ASSERTION = {"path": "result", "op": "all_eq", "field": "code", "expected": "002"}


def test_unavailable_lookup_sample_finishes_without_a_blocker_but_behavior_failure_remains(delivery, monkeypatch):
    from models.workbench import Blocker
    db, project, item, package, _ = delivery
    options = {"endpoint": "/api/eform/engine/viewEngine/queryViewListPage?viewCode=orders",
        "response": {"status": 200, "json": {"success": True, "code": 200, "result": {"total": 0, "records": []}}},
        "assertions": [{"path": "result.records", "op": "all_eq", "field": "code", "expected": "002"}]}
    sample = emit_platform_verification(delivery, monkeypatch, purpose="sample_lookup", **options)
    check = json.loads(sample.payload)["checks"][0]
    assert check["status"] == "pending" and check["reason_code"] == "sample_unavailable"
    assert prepare_delivery(db, item, project, "run")["valid"]
    assert db.query(Blocker).count() == 0
    functional = emit_platform_verification(delivery, monkeypatch, **options)
    assert json.loads(functional.payload)["status"] == "failed"
    # 同一请求改标样本定位不能消除已记录的功能失败。
    emit_platform_verification(delivery, monkeypatch, purpose="sample_lookup", **options)
    assert not prepare_delivery(db, item, project, "run", check_only=True)["valid"]


def execute_registered_race(delivery, monkeypatch, mode="fixed", *, new_write=False):
    """真实 Node 成对执行、证据落盘、Pi 事件、Python 交付门禁。"""
    import services.pi_workbench_service as runtime_service

    db, project, item, package, _ = delivery
    script = r"""
import { registerRaceRisk, verifyRegisteredRaces } from './extensions/fuyun-race.mjs';
import { registerFuyunVerify } from './extensions/fuyun-verification.mjs';
import { readFileSync, writeFileSync, existsSync } from 'node:fs';
import { join } from 'node:path';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
const [pkg, mode, newWrite] = process.argv.slice(1), dir = join(pkg, 'evidence');
if (!existsSync(join(dir, 'fuyun-race-requirements.json')) || newWrite === 'true') {
  registerRaceRisk({evidenceDir:dir, target:'form:123', baseUrl:'http://test', behaviorRevision:1,
    before:{id:'123',afterLoad:'old'}, after:{id:'123',afterLoad:'new',label:newWrite}});
}
writeFileSync(join(dir, 'input.json'), JSON.stringify({mode}));
writeFileSync(join(dir, 'order.json'), '["supplier","client","supplier-response"]');
writeFileSync(join(dir, 'runner.cjs'), `
const fs = require('node:fs'), q = JSON.parse(fs.readFileSync(process.argv[2]));
const model = JSON.parse(fs.readFileSync(q.snapshot_path)), fixture = JSON.parse(fs.readFileSync(q.fixture_path));
console.log(JSON.stringify({ protocol:1,phase:q.phase,target:q.target,behavior_revision:q.behavior_revision,
  snapshot_sha256:q.snapshot_sha256,fixture_sha256:q.fixture_sha256,order_sha256:q.order_sha256,
  request_order:JSON.parse(fs.readFileSync(q.order_path)),
  observations:{selected:fixture.mode !== 'broken' && model.afterLoad === 'new' ? 'client' : 'supplier'} }));
`);
const state = JSON.parse(readFileSync(join(dir, 'fuyun-race-requirements.json')));
if (mode !== 'pending') writeFileSync(join(dir,'fuyun-race-cases.json'), JSON.stringify({version:1,
  cases:state.requirements.map(r=>({requirement_id:r.id,target:r.target,behavior_revision:1,
    before_sha256:r.before_sha256,after_sha256:r.after_sha256,script_path:'runner.cjs',fixture_path:'input.json',
    order_path:'order.json',dependency_paths:[],assertions:[{path:'selected',expected:'client'}]}))}));
let tool;
registerFuyunVerify({registerTool:value=>tool=value},new Proxy({}, {get:()=>()=>({})}),{
  outputPath:name=>join(dir,name),validate:()=>{},request:async()=>{},
  raceVerify:()=>verifyRegisteredRaces({evidenceDir:dir,behaviorRevision:1,execute:async(script,request)=>{
    const result=await promisify(execFile)(process.execPath,[script,request]);return {code:0,...result};
  }}),
});
process.stdout.write(JSON.stringify(await tool.execute('test',{kind:'platform'},undefined,undefined,{cwd:pkg})));
"""
    response = json.loads(subprocess.run(["node", "--input-type=module", "-e", script, str(package), mode, str(new_write).lower()],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, check=True, timeout=10).stdout)
    monkeypatch.setattr(runtime_service, "SessionLocal", sessionmaker(bind=db.get_bind()))
    runtime = runtime_service.PiRuntime(item.id, "run", project, "session", "verify", "delivery", str(package))
    runtime._handle_event({"type":"tool_execution_start", "toolName":"fuyun_verify", "toolCallId":"race", "args":{}})
    runtime._handle_event({"type":"tool_execution_end", "toolCallId":"race", "result":response, "isError":response["isError"]})
    return response["details"]["fuyun_verification"]


def test_race_pending_cannot_be_claimed_as_business_pass_even_manual(delivery, monkeypatch):
    from services.fuyun_verification_service import verification_issues
    db, _, item, package, result = delivery
    response = execute_registered_race(delivery, monkeypatch, "pending")
    assert response["status"] == "pending"
    assert verification_issues(db, item.id, "run", result, package) == []
    result["runtime"] = {"status":"passed", "method":"manual"}
    assert "竞态验证待验" in verification_issues(db, item.id, "run", result, package)[0]


def test_race_failure_blocks_delivery_across_runs_and_only_valid_repair_releases_it(delivery, monkeypatch):
    from services.fuyun_verification_service import verification_issues
    db, project, item, package, result = delivery
    assert execute_registered_race(delivery, monkeypatch, "broken")["status"] == "failed"
    assert "竞态验证失败" in prepare_delivery(db, item, project, "run")["issues"][0]
    assert "竞态验证失败" in verification_issues(db, item.id, "new-run", result, package)[0]
    (package / 'evidence/fuyun-race-cases.json').unlink()
    assert execute_registered_race(delivery, monkeypatch, "pending")["status"] == "failed"
    assert execute_registered_race(delivery, monkeypatch, new_write=True)["status"] == "passed"
    result["runtime"] = {"status":"passed", "method":"api"}
    assert verification_issues(db, item.id, "run", result, package) == []


def test_legacy_race_failure_survives_config_readback_and_unrelated_pass(delivery, monkeypatch):
    from services.fuyun_verification_service import verification_issues
    db, _, item, package, result = delivery
    db.add(TaskEvent(work_item_id=item.id, kind="race_reproduction_failed", message="旧实现竞态失败",
                     payload=json.dumps({"target":"form:123", "run_id":"previous"})))
    db.flush()
    verification_event(db, item, "unrelated", "passed")
    assert "竞态验证失败" in verification_issues(db, item.id, "run", result, package)[0]
    assert execute_registered_race(delivery, monkeypatch)["status"] == "passed"
    assert verification_issues(db, item.id, "run", result, package) == []


@pytest.mark.parametrize("mutation", ["runner", "proof", "registry", "revision", "assertion"])
def test_race_pass_requires_unchanged_evidence_and_current_revision(delivery, monkeypatch, mutation):
    from services.fuyun_verification_service import verification_issues
    db, _, item, package, result = delivery
    summary = execute_registered_race(delivery, monkeypatch)
    result["runtime"] = {"status":"passed", "method":"api"}
    assert verification_issues(db, item.id, "run", result, package) == []
    directory = package / 'evidence'
    if mutation == "runner":
        (directory / 'runner.cjs').write_text('process.exit(0)')
    elif mutation == "proof":
        Path(summary["race"][0]["evidence"]).write_text('{}')
    elif mutation == "registry":
        (directory / 'fuyun-race-requirements.json').unlink()
    elif mutation == "assertion":
        manifest = json.loads((directory / 'fuyun-race-cases.json').read_text())
        manifest['cases'][0]['assertions'][0]['expected'] = 'supplier'
        (directory / 'fuyun-race-cases.json').write_text(json.dumps(manifest))
    else:
        result["behavior_revision"] = 2
    assert any("竞态" in issue for issue in verification_issues(db, item.id, "run", result, package))


@pytest.mark.parametrize("corrected", [
    {"path": "result.length", "op": "min", "expected": 1},
    {"path": "result", "op": "non_empty", "expected": True},
])
def test_array_min_correction_unblocks_delivery_with_immutable_audit(delivery, monkeypatch, corrected):
    db, project, item, package, _ = delivery
    old = emit_platform_verification(delivery, monkeypatch, assertions=[
        {"path": "result", "op": "min", "expected": 1}, CLIENT_ASSERTION])
    old_payload = old.payload
    assert not prepare_delivery(db, item, project, "run", check_only=True)["valid"]
    new = emit_platform_verification(delivery, monkeypatch, assertions=[corrected, CLIENT_ASSERTION])
    count = db.query(TaskEvent).count()
    assert prepare_delivery(db, item, project, "run", check_only=True)["valid"]
    assert db.query(TaskEvent).count() == count  # 只读预检不补写纠错事件。
    assert prepare_delivery(db, item, project, "run")["valid"]
    db.refresh(old)
    assert old.payload == old_payload
    correction = db.query(TaskEvent).filter_by(kind="fuyun_verification_correction").one()
    audit = json.loads(correction.payload)
    assert audit["original_event_id"] == old.id and audit["replacement_event_id"] == new.id
    result = json.loads((package / RESULT_FILE).read_text())
    assert result["runtime"]["status"] == "pending"
    assert result["verification_records"][0]["checks"][0]["status"] == "failed"
    assert result["verification_records"][0]["checks"][0]["superseded_by"] == new.id


def unavailable_sample(delivery, monkeypatch, *, original_response=None, confirmation_response=None,
                       confirmation_payload=None, original_assertions=None):
    from models.workbench import Blocker
    db, _, item, package, _ = delivery
    empty = {"status": 200, "json": {"success": True, "code": 200, "result": {"records": [], "total": 0}}}
    endpoint = "/api/eform/engine/viewEngine/queryViewListPage?viewCode=orders"
    original = emit_platform_verification(delivery, monkeypatch, endpoint=endpoint, response=original_response or empty,
        assertions=original_assertions or [{"path": "result.records", "op": "all_eq", "field": "code", "expected": "002"}])
    confirmation = emit_platform_verification(delivery, monkeypatch, endpoint=endpoint, response=confirmation_response or empty,
        query_payload=confirmation_payload, assertions=[{"path": "result.records.length", "op": "eq", "expected": 0}])
    blocker = Blocker(id="decision", work_item_id=item.id, run_id="run", request_id="decision", method="input",
        title="截图样本不可用", status="approved", response="截图样本不可用，转人工验证")
    db.add(blocker)
    db.flush()
    (package / "evidence/manual-plan.md").write_text("使用有权限的可写样本检查保存、重开和字段回填；真实业务仍待验。")
    args = {"original_event_id": original.id, "original_check_id": json.loads(original.payload)["checks"][-1]["check_id"],
        "confirmation_event_id": confirmation.id, "confirmation_check_id": json.loads(confirmation.payload)["checks"][-1]["check_id"],
        "blocker_id": blocker.id, "reason": "当前账号无法取得截图单据，人工已确认转待验", "manual_plan": "evidence/manual-plan.md"}
    return original, confirmation, blocker, args


def test_human_sample_disposition_unblocks_delivery_without_turning_failure_into_pass(delivery, monkeypatch):
    from services.fuyun_verification_service import record_sample_unavailable
    db, project, item, package, _ = delivery
    old, _, _, args = unavailable_sample(delivery, monkeypatch)
    original = old.payload
    assert not prepare_delivery(db, item, project, "run", check_only=True)["valid"]
    decision = record_sample_unavailable(db, item, "run", package, **args)
    assert record_sample_unavailable(db, item, "run", package, **args) == decision
    assert db.query(TaskEvent).filter_by(kind="fuyun_sample_unavailable").count() == 1
    count = db.query(TaskEvent).count()
    assert prepare_delivery(db, item, project, "run", check_only=True)["valid"]
    assert db.query(TaskEvent).count() == count
    assert prepare_delivery(db, item, project, "run")["valid"]
    saved = json.loads((package / RESULT_FILE).read_text())
    check = saved["verification_records"][0]["checks"][-1]
    assert check["status"] == "failed" and check["disposition"]["effective_status"] == "pending"
    assert saved["runtime"]["status"] == "pending"
    assert "样本不可用，已按人工决策转待验证（原断言失败保留）" in (package / "完成报告.md").read_text()
    assert not prepare_delivery(db, item, project, "run", check_only=True, updates={
        "runtime": {"status": "passed", "method": "api", "evidence": "runtime: 声称通过"}})["valid"]
    verification_event(db, item, "another-failure", "failed", http_status=500)
    assert "HTTP 500" in prepare_delivery(db, item, project, "run", check_only=True)["issues"][0]
    db.refresh(old)
    assert old.payload == original


@pytest.mark.parametrize("mutation", ["http500", "business500", "nonempty", "other_assertion", "other_request",
    "unapproved", "other_task", "other_run", "revision", "basic", "missing_plan", "plan_escape", "response_tampered"])
def test_sample_disposition_rejects_unproven_or_unrelated_failures(delivery, monkeypatch, mutation):
    from services.fuyun_verification_service import record_sample_unavailable
    db, _, item, package, _ = delivery
    options = {}
    if mutation in {"http500", "business500"}:
        options["original_response"] = {"status": 500 if mutation == "http500" else 200,
            "json": {"success": False, "code": 500, "result": {"records": [], "total": 0}}}
    elif mutation == "nonempty":
        options["original_response"] = {"status": 200, "json": {"success": True, "code": 200,
            "result": {"records": [{"code": "wrong"}], "total": 1}}}
    elif mutation == "other_assertion":
        options["original_assertions"] = [{"path": "result.total", "op": "eq", "expected": 1}]
    elif mutation == "other_request":
        options["confirmation_payload"] = {"customerCode": "other"}
    old, _, blocker, args = unavailable_sample(delivery, monkeypatch, **options)
    if mutation == "unapproved":
        blocker.status = "pending"
    elif mutation == "other_task":
        blocker.work_item_id = "other-task"
    elif mutation == "other_run":
        blocker.run_id = "other-run"
    elif mutation in {"revision", "basic"}:
        payload = json.loads(old.payload)
        if mutation == "revision":
            payload["behavior_revision"] = 2
        else:
            payload["checks"][-1]["phase"] = "basic"
        old.payload = json.dumps(payload)
    elif mutation == "missing_plan":
        (package / args["manual_plan"]).unlink()
    elif mutation == "plan_escape":
        args["manual_plan"] = "../outside.txt"
    elif mutation == "response_tampered":
        payload = json.loads(old.payload)
        summary = json.loads(Path(payload["summary_path"]).read_text())
        Path(summary["checks"][-1]["evidence"]).write_text("{}")
    with pytest.raises((OSError, ValueError)):
        record_sample_unavailable(db, item, "run", package, **args)
    assert db.query(TaskEvent).filter_by(kind="fuyun_sample_unavailable").count() == 0


@pytest.mark.parametrize("mutation", ["plan", "human_response", "original_evidence", "revision", "later_failure"])
def test_sample_disposition_is_scoped_and_revalidated(delivery, monkeypatch, mutation):
    from services.fuyun_verification_service import record_sample_unavailable
    db, project, item, package, _ = delivery
    old, _, blocker, args = unavailable_sample(delivery, monkeypatch)
    record_sample_unavailable(db, item, "run", package, **args)
    assert prepare_delivery(db, item, project, "run", check_only=True)["valid"]
    updates = None
    if mutation == "plan":
        (package / args["manual_plan"]).write_text("新的验收步骤")
    elif mutation == "human_response":
        blocker.response = "撤销同意"
    elif mutation == "original_evidence":
        Path(json.loads(old.payload)["summary_path"]).write_text("{}")
    elif mutation == "revision":
        updates = {"behavior_revision": 2, "failure_evidence": [{"symptom": "新行为", "observed": "变化",
            "source": "evidence/manual-plan.md", "decision": "重新验证"}]}
    else:
        verification_event(db, item, args["original_check_id"], "failed", http_status=500)
    db.flush()
    assert not prepare_delivery(db, item, project, "run", check_only=True, updates=updates)["valid"]


@pytest.mark.parametrize("mutation", [
    "request", "endpoint", "weaker_threshold", "drop_assertion", "change_assertion", "other_failure",
    "original_http500", "original_business500", "replacement_403", "replacement_500", "response_changed",
    "revision", "run", "response_tampered", "summary_tampered", "missing_evidence", "legacy",
])
def test_array_correction_cannot_hide_other_failures_or_weaken_assertions(delivery, monkeypatch, mutation):
    db, project, item, package, _ = delivery
    original = [{"path": "result", "op": "min", "expected": 1}, dict(CLIENT_ASSERTION)]
    old_options, new_options = {}, {}
    corrected = [{"path": "result.length", "op": "min", "expected": 1}, dict(CLIENT_ASSERTION)]
    if mutation == "other_failure":
        original[1]["expected"] = "wrong-client"
    if mutation.startswith("original_"):
        old_options["response"] = {"status": 500 if mutation == "original_http500" else 200,
                                   "json": {"success": False, "code": 500, "result": [{"code": "002", "name": "客户"}]}}
    old = emit_platform_verification(delivery, monkeypatch, assertions=original, **old_options)
    if mutation == "request":
        new_options["query_payload"] = {"customerCode": "003"}
    elif mutation == "endpoint":
        new_options["endpoint"] = "/api/eform/engine/sqlDictEngine/getDictItems?sqlCode=other"
    elif mutation == "weaker_threshold":
        corrected[0]["expected"] = 0
    elif mutation == "drop_assertion":
        corrected.pop()
    elif mutation == "change_assertion":
        corrected[1]["op"] = "all_contains"
    elif mutation in {"replacement_403", "replacement_500"}:
        status = int(mutation.rsplit("_", 1)[1])
        new_options["response"] = {"status": status, "json": {"code": status}}
    elif mutation == "response_changed":
        new_options["response"] = {"status": 200, "json": {"success": True, "code": 200,
                                                          "result": [{"code": "002", "name": "另一个客户"}]}}
    elif mutation == "revision":
        new_options["behavior_revision"] = 2
    elif mutation == "run":
        new_options["run_id"] = "another-run"
    elif mutation in {"response_tampered", "summary_tampered", "missing_evidence", "legacy"}:
        payload = json.loads(old.payload)
        summary_path = Path(payload["summary_path"])
        response_path = Path(json.loads(summary_path.read_text())["checks"][0]["evidence"])
        if mutation == "response_tampered":
            response_path.write_text(response_path.read_text() + "\n")
        elif mutation == "summary_tampered":
            summary_path.write_text(summary_path.read_text() + "\n")
        elif mutation == "missing_evidence":
            response_path.unlink()
        else:
            payload.pop("summary_sha256", None)
            old.payload = json.dumps(payload)
            db.commit()
    emit_platform_verification(delivery, monkeypatch, assertions=corrected, **new_options)
    assert not prepare_delivery(db, item, project, "run", check_only=True)["valid"]
    assert db.query(TaskEvent).filter_by(kind="fuyun_verification_correction").count() == 0


def test_correction_is_idempotent_but_later_failure_still_blocks(delivery, monkeypatch):
    db, project, item, package, _ = delivery
    emit_platform_verification(delivery, monkeypatch, assertions=[{"path": "result", "op": "min", "expected": 1}])
    corrected = [{"path": "result.length", "op": "min", "expected": 1}]
    emit_platform_verification(delivery, monkeypatch, assertions=corrected)
    emit_platform_verification(delivery, monkeypatch, assertions=corrected)
    assert prepare_delivery(db, item, project, "run", check_only=True)["valid"]
    assert db.query(TaskEvent).filter_by(kind="fuyun_verification_correction").count() == 1
    response = {"status": 200, "json": {"success": True, "code": 200, "result": []}}
    emit_platform_verification(delivery, monkeypatch, assertions=corrected, response=response)
    assert not prepare_delivery(db, item, project, "run", check_only=True)["valid"]
    # 事后修改纠错依据也不能继续沿用自动替代。
    original = db.query(TaskEvent).filter_by(kind="fuyun_verification").order_by(TaskEvent.id).first()
    payload = json.loads(original.payload)
    Path(payload["summary_path"]).write_text('{}')
    from services.fuyun_verification_service import verification_corrections
    assert verification_corrections(db, item.id, "run", package) == {}
