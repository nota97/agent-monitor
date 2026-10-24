import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.session import Base
from models.workbench import ExecutionRun, Project, Review, TaskEvent, WorkItem
from services.task_result_service import RESULT_FILE, prepare_task_result, record_task_result, task_result_summary
from services.workbench_service import ensure_work_package, item_dict


@pytest.fixture
def task(tmp_path):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    db = factory()
    project = Project(name="结果测试", repo_path=str(tmp_path))
    db.add(project)
    db.flush()
    item = WorkItem(id="result-item", project_id=project.id, title="项目代码校验", mode="change", description="1、表体编辑校验\n2、回填 BOI 项目代码按钮\n3、批量导入校验")
    db.add(item)
    db.flush()
    package = ensure_work_package(db, item, project)
    yield db, factory, project, item, package
    db.close()
    engine.dispose()


def load(package):
    return json.loads((package / RESULT_FILE).read_text())


def save(package, result):
    (package / RESULT_FILE).write_text(json.dumps(result, ensure_ascii=False))


def cover(result):
    for row in result["requirements"]:
        row.update(entry="表体/" + row["requirement"], target="view:123", change="补充校验", status="covered")
    return result


def change(package, target, status="applied"):
    evidence = package / "evidence" / (target.replace(":", "-") + ".json")
    evidence.write_text('{"readback": true}')
    return dict(target=target, name="表体", change="校验逻辑", status=status, version_before="1", version_after="2", evidence=str(evidence.relative_to(package)))


def test_original_requirements_include_independent_button(task):
    db, _, _, item, package = task
    result = load(package)
    assert [r["requirement"] for r in result["requirements"]] == ["表体编辑校验", "回填 BOI 项目代码按钮", "批量导入校验"]
    assert all(r["status"] == "pending" for r in result["requirements"])
    assert item_dict(db, item)["task_result"]["runtime"]["status"] == "pending"


@pytest.mark.parametrize("mutation", ["delete", "replace", "duplicate", "identity"])
def test_original_requirement_identity_is_checked_at_recording(task, mutation):
    db, _, _, item, package = task
    result = cover(load(package))
    if mutation == "delete":
        result["requirements"].pop(1)
    elif mutation == "replace":
        result["requirements"][1]["requirement"] = "其他按钮"
    elif mutation == "duplicate":
        result["requirements"].append(result["requirements"][0])
    else:
        result["work_item_id"] = "another-item"
    save(package, result)
    record_task_result(db, item, package, "run-1")
    assert db.query(TaskEvent).filter_by(kind="task_result").count() == 0
    assert item_dict(db, item)["task_result"]["issues"]


@pytest.mark.parametrize("defect", ["entry", "evidence", "failed", "method"])
def test_incomplete_or_failed_verification_cannot_claim_business_passed(task, defect):
    db, _, _, item, package = task
    result = cover(load(package))
    result["runtime"] = dict(status="passed", method="business", evidence="business: 业务账号调用按钮，返回预期错误")
    if defect == "entry":
        result["requirements"][1]["entry"] = ""
    elif defect == "evidence":
        result["requirements"][1]["verification"] = "passed"
    elif defect == "failed":
        result["requirements"][1].update(verification="failed", evidence="接口返回500")
    else:
        result["runtime"]["method"] = "none"
    save(package, result)
    record_task_result(db, item, package, "run-1")
    summary = task_result_summary(db, item)
    assert summary["issues"]
    assert summary["runtime"]["status"] == "pending"


def test_platform_objects_accumulate_and_rollback_replaces_same_object(task):
    db, _, _, item, package = task
    result = cover(load(package))
    result["platform_changes"] = [change(package, "view:123")]
    save(package, result)
    record_task_result(db, item, package, "run-1")
    result["platform_changes"] = [change(package, "flow:456")]
    save(package, result)
    record_task_result(db, item, package, "run-2")
    result["platform_changes"] = [change(package, "view:123", "reverted")]
    save(package, result)
    record_task_result(db, item, package, "run-3")
    detail = item_dict(db, item)
    assert {r["target"]: r["status"] for r in detail["task_result"]["platform_changes"]} == {"view:123": "reverted", "flow:456": "applied"}
    assert "已回滚" in detail["fuyun_change_summary"]
    assert "flow:456" in detail["fuyun_change_summary"]


@pytest.mark.parametrize("evidence", ["../outside.json", "evidence/missing.json", "linked"])
def test_platform_audit_evidence_must_be_real_file_inside_package(task, evidence):
    db, _, project, item, package = task
    result = cover(load(package))
    row = change(package, "view:123")
    if evidence == "linked":
        outside = package.parent / "external-evidence"
        outside.mkdir()
        (outside / "proof.json").write_text("{}")
        (package / "linked-evidence").symlink_to(outside)
        evidence = "linked-evidence/proof.json"
    row["evidence"] = evidence
    result["platform_changes"] = [row]
    save(package, result)
    record_task_result(db, item, package, "run-1")
    assert db.query(TaskEvent).filter_by(kind="task_result").count() == 0


def test_rejection_adds_requirement_and_retains_previous_objects(task):
    db, _, _, item, package = task
    result = cover(load(package))
    result["platform_changes"] = [change(package, "view:123")]
    save(package, result)
    record_task_result(db, item, package, "run-1")
    db.add(Review(id="feedback", work_item_id=item.id, run_id="run-1", status="rejected", summary="", feedback="补充弹窗错误提示"))
    db.flush()
    prepare_task_result(db, item, package)
    prepared = load(package)
    assert prepared["requirements"][-1]["id"] == "review-feedback"
    assert prepared["requirements"][-1]["status"] == "pending"
    assert prepared["platform_changes"][0]["target"] == "view:123"
    assert prepared["runtime"]["status"] == "pending"


def test_changed_requirement_does_not_inherit_covered_status(task):
    db, _, _, item, package = task
    save(package, cover(load(package)))
    record_task_result(db, item, package, "run-1")
    item.description = "1、修改后的新入口要求"
    prepare_task_result(db, item, package)
    assert load(package)["requirements"][0]["status"] == "pending"


def test_preparation_does_not_overwrite_external_symlink(task):
    db, _, project, item, package = task
    external = package.parent / "outside.json"
    external.write_text("keep")
    (package / RESULT_FILE).unlink()
    (package / RESULT_FILE).symlink_to(external)
    item.description += "\n4、新需求"
    with pytest.raises(ValueError, match="越界"):
        prepare_task_result(db, item, package)
    assert external.read_text() == "keep"


def test_runtime_completion_persists_structured_result(task, monkeypatch):
    from services import pi_workbench_service as pi

    db, factory, project, item, package = task
    item.status = "running"
    run = ExecutionRun(id="run-result", work_item_id=item.id, session_id="session-result", prompt="do it")
    db.add(run)
    db.commit()
    save(package, cover(load(package)))
    runtime = pi.PiRuntime(item.id, run.id, project, run.session_id, "do it", "change")
    runtime.final_text = "完成"
    monkeypatch.setattr(pi, "SessionLocal", factory)
    monkeypatch.setattr(pi, "_notify", lambda *args, **kwargs: None)
    with pi._runtime_lock:
        pi._runtimes[item.id] = runtime
    try:
        runtime._complete()
    finally:
        pi._remove_runtime(item.id, runtime)
    db.expire_all()
    assert item.status == "review"
    assert db.query(TaskEvent).filter_by(kind="task_result").one()
    assert item_dict(db, item)["task_result"]["requirements"][1]["entry"].endswith("回填 BOI 项目代码按钮")


def test_legacy_item_without_result_file_keeps_compatibility(task):
    db, _, _, item, package = task
    (package / RESULT_FILE).unlink()
    db.query(TaskEvent).filter_by(kind="task_result_prepared").delete()
    record_task_result(db, item, package, "legacy")
    assert item_dict(db, item)["task_result"] is None


def test_failed_business_evidence_remains_visible_and_unchanged_result_is_not_duplicated(task):
    db, _, _, item, package = task
    result = cover(load(package))
    result["requirements"][1]["verification"] = "failed"
    result["runtime"] = dict(status="failed", method="api", evidence="业务接口返回500")
    save(package, result)
    assert record_task_result(db, item, package, "run-1") is True
    assert record_task_result(db, item, package, "run-1") is False
    assert task_result_summary(db, item)["runtime"] == result["runtime"]


def test_behavior_revision_requires_failure_evidence(task):
    db, _, _, item, package = task
    result = cover(load(package))
    result["behavior_revision"] = 2
    result["runtime"] = dict(status="pending", method="none", evidence="")
    save(package, result)
    record_task_result(db, item, package, "run-2")
    summary = task_result_summary(db, item)
    assert "行为版本已变化但缺少重复失败取证记录" in summary["issues"]


def test_behavior_revision_accepts_structured_failure_evidence(task):
    db, _, _, item, package = task
    result = cover(load(package))
    result["behavior_revision"] = 2
    result["failure_evidence"] = [{
        "symptom": "保存误报混报",
        "observed": "查询接口返回 500",
        "source": "evidence/runtime.json",
        "hypothesis": "查询失败被当成业务结果",
        "decision": "改用分页查询并保留接口错误",
    }]
    save(package, result)
    record_task_result(db, item, package, "run-2")
    assert "行为版本已变化但缺少重复失败取证记录" not in task_result_summary(db, item)["issues"]


def test_report_refresh_updates_structured_result_even_when_markdown_is_unchanged(task, monkeypatch):
    from services import pi_workbench_service as pi

    db, factory, _, item, package = task
    item.status = "review"
    item.session_id = "session"
    item.result_summary = "同一报告"
    db.add(Review(id="refresh", work_item_id=item.id, run_id="run-1", status="pending", summary="同一报告"))
    db.commit()
    monkeypatch.setattr(pi, "SessionLocal", factory)
    monkeypatch.setattr(pi, "_latest_pi_report", lambda *args: "同一报告")
    save(package, cover(load(package)))
    assert pi.refresh_review_report(item.id) is True
    assert pi.refresh_review_report(item.id) is False
    assert task_result_summary(db, item)["requirements"][1]["status"] == "covered"
