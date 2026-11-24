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
    assert item_dict(db, item)["task_result"]["soft_warnings"]


def test_pending_business_verification_is_soft_warning(task):
    db, _, _, item, package = task
    result = cover(load(package))
    result["runtime"] = dict(status="pending", method="manual", evidence="开发环境账号暂不可用，补充人工步骤见完成报告")
    save(package, result)

    record_task_result(db, item, package, "run-soft")

    summary = task_result_summary(db, item)
    assert summary["issues"] == []
    assert summary["soft_warnings"] == ["开发环境业务验证待执行；该状态不阻塞复核或任务完成"]


def test_failed_business_verification_is_recorded_as_hard_issue(task):
    db, _, _, item, package = task
    result = cover(load(package))
    result["runtime"] = dict(status="failed", method="business", evidence="business: 开发环境真实入口返回错误")
    save(package, result)

    record_task_result(db, item, package, "run-failed")

    assert "开发环境业务验证失败" in task_result_summary(db, item)["issues"]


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


@pytest.mark.parametrize("defect", ["evidence", "failed", "method"])
def test_incomplete_or_failed_verification_cannot_claim_business_passed(task, defect):
    db, _, _, item, package = task
    result = cover(load(package))
    result["runtime"] = dict(status="passed", method="business", evidence="business: 业务账号调用按钮，返回预期错误")
    if defect == "evidence":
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


def test_missing_entry_is_a_soft_warning_and_preserves_business_verification(task):
    db, _, _, item, package = task
    result = cover(load(package))
    result["requirements"][1]["entry"] = ""
    result["runtime"] = dict(status="passed", method="business", evidence="business: 业务账号调用按钮，返回预期错误")
    save(package, result)
    record_task_result(db, item, package, "run-1")
    summary = task_result_summary(db, item)
    assert summary["issues"] == []
    assert any("入口" in warning for warning in summary["soft_warnings"])
    assert summary["runtime"] == result["runtime"]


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


def test_platform_change_evidence_array_is_normalized_and_displayed(task):
    db, _, _, item, package = task
    result = cover(load(package))
    first = package / "evidence" / "first.json"
    second = package / "evidence" / "second.json"
    first.write_text("{}")
    second.write_text("{}")
    result["platform_changes"] = [{
        "target": "view:123",
        "name": "实际账单列表",
        "change": "新增回查状态列",
        "status": "applied",
        "evidence": ["evidence/first.json", "evidence/second.json"],
    }]
    save(package, result)

    record_task_result(db, item, package, "run-array-evidence")

    detail = item_dict(db, item)
    assert detail["task_result"]["platform_changes"][0]["evidence"] == "evidence/first.json;evidence/second.json"
    assert "新增回查状态列" in detail["fuyun_change_summary"]
    assert db.query(TaskEvent).filter_by(kind="task_result_warning").count() == 0


def test_requirement_line_endings_do_not_reject_platform_changes(task):
    db, _, _, item, package = task
    item.description = "第一行\r\n第二行"
    prepare_task_result(db, item, package)
    result = cover(load(package))
    result["requirements"][0]["requirement"] = "第一行\n第二行"
    result["platform_changes"] = [change(package, "businessItem:123")]
    save(package, result)

    record_task_result(db, item, package, "run-newlines")

    assert len(item_dict(db, item)["fuyun_changes"]) == 1
    assert db.query(TaskEvent).filter_by(kind="task_result_warning").count() == 0


def test_platform_change_passed_status_is_normalized(task):
    db, _, _, item, package = task
    result = cover(load(package))
    result["platform_changes"] = [change(package, "form:123") | {"status": "passed"}]
    save(package, result)

    record_task_result(db, item, package, "run-passed-status")

    detail = item_dict(db, item)
    assert detail["task_result"]["platform_changes"][0]["status"] == "applied"
    assert detail["fuyun_changes"][0]["status"] == "已变更"
    assert db.query(TaskEvent).filter_by(kind="task_result_warning").count() == 0


def test_platform_code_and_code_diff_survive_recording(task):
    db, _, _, item, package = task
    result = cover(load(package))
    result["platform_changes"] = [change(package, "form:123") | {
        "code": "thaDecIListEdit", "code_path": "formModel.curr.sql",
        "code_before": "select rate order by date desc", "code_after": "select rate where month = current_month",
    }]
    save(package, result)
    record_task_result(db, item, package, "run-code-diff")
    row = item_dict(db, item)["fuyun_changes"][0]
    assert row["code"] == "thaDecIListEdit"
    assert row["code_path"] == "formModel.curr.sql"
    assert row["code_before"] == "select rate order by date desc"
    assert row["code_after"] == "select rate where month = current_month"
    assert load(package)["platform_changes"][0]["code"] == "thaDecIListEdit"


@pytest.mark.parametrize("before,after,expected", [(None, None, ("", "")), (0, 116, ("0", "116"))])
def test_platform_versions_accept_null_and_numbers(task, before, after, expected):
    db, _, _, item, package = task
    result = cover(load(package))
    result["platform_changes"] = [change(package, "form:123") | {
        "version_before": before, "version_after": after,
    }]
    save(package, result)
    record_task_result(db, item, package, "run-versions")
    row = item_dict(db, item)["task_result"]["platform_changes"][0]
    assert (row["version_before"], row["version_after"]) == expected
    assert db.query(TaskEvent).filter_by(kind="task_result_warning").count() == 0


def test_invalid_result_is_sent_back_then_accepted_after_repair(task):
    from unittest.mock import Mock
    from services.pi_workbench_service import PiRuntime

    db, _, project, item, package = task
    run = ExecutionRun(id="run-repair", work_item_id=item.id, session_id="session", prompt="task")
    db.add(run)
    db.commit()
    result = cover(load(package))
    result["requirements"][0]["requirement"] = "被替换的需求"
    save(package, result)
    runtime = PiRuntime(item.id, run.id, project, "session", "task")
    runtime.send = Mock()
    runtime._fail = Mock()
    assert runtime._check_task_result(db, item, run) is False
    assert "需求条目被遗漏" in runtime.send.call_args.args[0]["message"]
    assert not runtime.settled
    result["requirements"][0]["requirement"] = "表体编辑校验"
    save(package, result)
    assert runtime._check_task_result(db, item, run) is True
    runtime._fail.assert_not_called()


def test_result_repair_stops_after_two_attempts(task):
    from unittest.mock import Mock
    from services.pi_workbench_service import PiRuntime

    db, _, project, item, package = task
    run = ExecutionRun(id="run-repair-limit", work_item_id=item.id, session_id="session", prompt="task")
    db.add(run)
    db.commit()
    result = load(package)
    result["work_item_id"] = "wrong-item"
    save(package, result)
    runtime = PiRuntime(item.id, run.id, project, "session", "task")
    runtime.send = Mock()
    runtime._fail = Mock()
    for _ in range(3):
        assert runtime._check_task_result(db, item, run) is False
    assert runtime.send.call_count == 2
    runtime._fail.assert_called_once()


def test_platform_change_details_formats_legacy_dict_strings():
    from services.task_result_service import platform_change_details

    rows = platform_change_details({"platform_changes": [{
        "name": "实际账单", "target": "view:123", "status": "applied",
        "change": "{'default': '0', 'mapping': {'0': '未发起', '1': '待获取 PMR'}, 'button_script_unchanged': True}",
        "version_before": "", "version_after": "{'before': 0, 'after': 2, 'basis': '实际回读'}",
        "evidence": "evidence/before.json;evidence/after.json",
    }]})

    assert rows[0]["description"] == ""
    assert rows[0]["properties"] == [
        {"label": "默认值", "value": "0"},
        {"label": "状态映射", "value": "0：未发起；1：待获取 PMR"},
        {"label": "按钮脚本保持不变", "value": "是"},
    ]
    assert rows[0]["version"] == "0 → 2"
    assert rows[0]["version_basis"] == "实际回读"
    assert len(rows[0]["evidence"]) == 2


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


def test_behavior_revision_alone_does_not_require_failure_evidence(task):
    db, _, _, item, package = task
    result = cover(load(package))
    result["behavior_revision"] = 2
    result["runtime"] = dict(status="pending", method="none", evidence="")
    save(package, result)
    record_task_result(db, item, package, "run-2")
    summary = task_result_summary(db, item)
    assert summary["issues"] == []
    assert summary["runtime"]["status"] == "pending"
    assert summary["failure_evidence"] == []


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


def test_freeform_runtime_and_failure_evidence_are_normalized(task):
    db, _, _, item, package = task
    result = cover(load(package))
    result["behavior_revision"] = 2
    result["runtime"] = {
        "status": "pending",
        "method": "manual business regression required",
        "evidence": "人工回归待执行",
    }
    result["failure_evidence"] = [
        {
            "symptom": "接口返回 500",
            "observation": "实际请求返回 500",
            "source": "evidence/runtime.json",
            "decision": "保留 pending",
        },
        "第二次失败记录",
    ]
    save(package, result)

    assert record_task_result(db, item, package, "run-normalize") is True
    summary = task_result_summary(db, item)
    assert summary["runtime"]["method"] == "manual"
    assert summary["failure_evidence"][0]["observed"] == "实际请求返回 500"
    assert summary["failure_evidence"][1]["source"] == "任务结果.json（原始文本）"
    assert summary["issues"] == []
    assert any("归一化" in note for note in summary["normalization_notes"])
    assert json.loads((package / RESULT_FILE).read_text())["runtime"]["method"] == "manual"


def test_platform_change_aliases_are_normalized(task):
    db, _, _, item, package = task
    result = cover(load(package))
    evidence = package / "evidence" / "view-final.json"
    evidence.write_text("{}")
    result["platform_changes"] = [{
        "type": "view",
        "name": "demoView",
        "id": "123",
        "version": 9,
        "attributes": "新增 original_po 查询列",
        "evidence": "evidence/view-final.json",
    }]
    save(package, result)

    assert record_task_result(db, item, package, "run-platform-alias") is True
    stored = task_result_summary(db, item)
    assert stored["platform_changes"][0]["target"] == "view:123"
    assert stored["platform_changes"][0]["change"] == "新增 original_po 查询列"
    assert stored["platform_changes"][0]["version_after"] == "9"


@pytest.mark.parametrize("status", ["review", "done"])
def test_report_refresh_updates_structured_result_even_when_markdown_is_unchanged(task, monkeypatch, status):
    from services import pi_workbench_service as pi

    db, factory, _, item, package = task
    item.status = status
    item.session_id = "session"
    item.result_summary = "同一报告"
    db.add(ExecutionRun(id="run-1", work_item_id=item.id, session_id=item.session_id, prompt="do it", status="success"))
    db.add(Review(id="refresh", work_item_id=item.id, run_id="run-1", status="pending", summary="同一报告"))
    db.commit()
    monkeypatch.setattr(pi, "SessionLocal", factory)
    monkeypatch.setattr(pi, "_latest_pi_report", lambda *args: "同一报告")
    save(package, cover(load(package)))
    assert pi.refresh_review_report(item.id) is True
    assert pi.refresh_review_report(item.id) is False
    assert task_result_summary(db, item)["requirements"][1]["status"] == "covered"
