import json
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
from services.task_result_service import RESULT_FILE
from services.workbench_service import ensure_work_package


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
    assert "验收矩阵.md" in first["generated"]
    report = (package / "完成报告.md").read_text()
    archives = list((package / "evidence").glob("report-before-compact-*.md"))
    assert len(archives) == 1 and "保留我写的叙述" in archives[0].read_text()
    assert "保留我写的叙述" not in report
    assert "业务待验" in report
    assert "<details>" not in report and "保留发票号" not in report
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
        result["acceptance"][4].update(status="passed", evidence="离线检查")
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


def test_runtime_completion_updates_report_after_reviewer(delivery, monkeypatch):
    from services import pi_workbench_service as service

    db, project, item, package, _ = delivery
    prepare_delivery(db, item, project, "run")
    db.add(TaskEvent(work_item_id=item.id, kind="reviewer_completed", message="review", payload=json.dumps({
        "run_id": "run", "standards_status": "pass", "spec_status": "pass", "behavior_revision": 1, "blockers": "无"})))
    db.commit()
    factory = sessionmaker(bind=db.bind)
    runtime = service.PiRuntime(item.id, "run", project, "session", "fix", "delivery", str(package))
    runtime.final_text = "已完成"
    monkeypatch.setattr(service, "SessionLocal", factory)
    monkeypatch.setattr(service, "_runtimes", {item.id: runtime})
    monkeypatch.setattr(service, "_work_package_strays", lambda *args: [])
    monkeypatch.setattr(service, "stage_new_non_test_files", lambda *args: [])
    monkeypatch.setattr(service, "collect_review", lambda *args: ("", "", ""))
    monkeypatch.setattr(service, "_notify", Mock())
    runtime._complete()
    with factory() as refreshed:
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


def test_json_summary_retains_actionable_todo_and_risk_without_promoting_runtime(delivery):
    db, project, item, package, result = delivery
    item.reviewer_enabled = False
    result["report"] = {"change": "首行承载物流，其余行清空", "verification": "隔离回归6/6通过",
                        "todo": "未部署；发布后刷新样本123，先保存快照，清空值不可自动恢复。",
                        "standards": "通过", "spec": "代码规则通过，真实刷新待验"}
    (package / RESULT_FILE).write_text(json.dumps(result, ensure_ascii=False))
    prepared = prepare_delivery(db, item, project, "run")
    report = (package / "完成报告.md").read_text()
    assert "隔离回归6/6通过" in report and "清空值不可自动恢复" in report
    assert "Standards：通过" in report and "Spec：代码规则通过" in report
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
