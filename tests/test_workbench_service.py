import io
import json
import tarfile
from unittest.mock import Mock

import pytest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import subprocess

from database.session import Base
from models.workbench import Blocker, ExecutionRun, Project, Review, ReviewImageArtifact, TaskEvent, WorkItem
from schemas import ProjectCreate, ProjectTemplateCreate, ReviewApprove, ReviewImage, ReviewReject, WorkItemCreate
from settings import get_settings
from services.redmine_service import normalize_issue
from services.workbench_service import add_event, approve_review, archive_stale_work_packages, backfill_acceptance_matrix, cleanup_review_images, create_project, create_project_from_template, create_work_item, ensure_work_package, extract_fuyun_change_summary, item_dict, item_events, reject_review, retry_redmine_sync, snapshot, update_module_key


@pytest.fixture(autouse=True)
def isolated_workbench_notifications(monkeypatch):
    # 业务测试只记录通知调用，禁止使用本机真实 TG / 微信 / macOS 通知配置。
    notify = Mock()
    monkeypatch.setattr("services.pi_workbench_service._notify", notify)
    return notify


def make_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def make_session_factory():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def test_latest_pi_report_uses_current_session_branch(tmp_path):
    from services.pi_workbench_service import _latest_pi_report

    session_id = "session-report"
    session_dir = tmp_path / "project"
    session_dir.mkdir()
    entries = [
        {"type": "session", "id": session_id},
        {"type": "message", "id": "old", "parentId": None, "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "旧报告"}]}},
        {"type": "message", "id": "branch-user", "parentId": "old", "message": {"role": "user", "content": "分支"}},
        {"type": "message", "id": "branch-report", "parentId": "branch-user", "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "已放弃分支报告"}]}},
        {"type": "message", "id": "current-user", "parentId": "old", "message": {"role": "user", "content": "继续"}},
        {"type": "message", "id": "current-progress", "parentId": "current-user", "message": {"role": "assistant", "stopReason": "toolUse", "content": [{"type": "text", "text": "执行中"}]}},
    ]
    path = session_dir / f"2026-08-24_{session_id}.jsonl"
    path.write_text("\n".join(json.dumps(entry, ensure_ascii=False) for entry in entries) + "\n", encoding="utf-8")

    assert _latest_pi_report(session_id, tmp_path) == "旧报告"


def test_refresh_review_report_updates_pending_review(tmp_path, monkeypatch):
    from services import pi_workbench_service

    factory = make_session_factory()
    db = factory()
    project = Project(name="Refresh Report", repo_path=str(tmp_path))
    item = WorkItem(id="item-refresh-report", project_id=1, title="刷新报告", status="review", session_id="session-refresh", result_summary="旧报告", error="网关连接失败")
    run = ExecutionRun(id="run-refresh-report", work_item_id=item.id, session_id=item.session_id, prompt="do it", status="success", final_text="旧报告")
    review = Review(id="review-refresh-report", work_item_id=item.id, run_id=run.id, status="pending", summary="旧报告")
    db.add_all([project, item, run, review])
    db.commit()
    item_id = item.id
    run_id = run.id
    review_id = review.id
    db.close()
    monkeypatch.setattr(pi_workbench_service, "SessionLocal", factory)
    monkeypatch.setattr(pi_workbench_service, "_latest_pi_report", lambda session_id: "终端续接后的最新报告")

    assert pi_workbench_service.refresh_review_report(item_id) is True
    assert pi_workbench_service.refresh_review_report(item_id) is False

    db = factory()
    refreshed = db.get(WorkItem, item_id)
    refreshed_review = db.get(Review, review_id)
    refreshed_run = db.get(ExecutionRun, run_id)
    assert refreshed.status == "review"
    assert refreshed.result_summary == "终端续接后的最新报告"
    assert refreshed.error is None
    assert refreshed_review.summary == "终端续接后的最新报告"
    assert refreshed_run.final_text == "终端续接后的最新报告"
    assert db.query(TaskEvent).filter_by(work_item_id=item_id, kind="review_report_refreshed").count() == 1


@pytest.mark.parametrize("with_review", [True, False])
def test_refresh_completed_report_keeps_completion_and_review_history(tmp_path, monkeypatch, with_review):
    from services import pi_workbench_service as pi

    factory = make_session_factory()
    db = factory()
    completed_at = datetime(2026, 11, 13, 10, 0)
    project = Project(name="Completed Report", repo_path=str(tmp_path))
    item = WorkItem(id="completed", project_id=1, title="已完成任务", status="done",
                    session_id="continued-session", result_summary="原完成报告", completed_at=completed_at)
    run = ExecutionRun(id="completed-run", work_item_id=item.id, session_id=item.session_id,
                       prompt="do it", status="success", final_text="原完成报告", started_at=completed_at)
    other_run = ExecutionRun(id="other-session-run", work_item_id=item.id, session_id="other-session",
                             prompt="do it", status="success", final_text="其他会话报告",
                             started_at=completed_at + timedelta(hours=1))
    db.add_all([project, item, run, other_run])
    if with_review:
        db.add(Review(id="approved", work_item_id=item.id, run_id=run.id, status="approved",
                      summary="原复核报告", feedback="原复核意见"))
    db.commit()
    db.close()
    monkeypatch.setattr(pi, "SessionLocal", factory)
    monkeypatch.setattr(pi, "_latest_pi_report", lambda session_id: "续改后的完成报告")

    assert pi.refresh_review_report("completed") is True
    assert pi.refresh_review_report("completed") is False

    db = factory()
    refreshed = db.get(WorkItem, "completed")
    assert refreshed.status == "done"
    assert refreshed.completed_at == completed_at
    assert refreshed.result_summary == "续改后的完成报告"
    assert db.get(ExecutionRun, "completed-run").final_text == "续改后的完成报告"
    assert db.get(ExecutionRun, "other-session-run").final_text == "其他会话报告"
    if with_review:
        review = db.get(Review, "approved")
        assert (review.status, review.summary, review.feedback) == ("approved", "原复核报告", "原复核意见")
    else:
        assert db.query(Review).count() == 0
    assert db.query(TaskEvent).filter_by(work_item_id="completed", kind="review_report_refreshed").count() == 1
    db.close()


def test_local_work_item_enters_queue(tmp_path):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Demo", repo_path=str(tmp_path)))
    item = create_work_item(db, WorkItemCreate(project_id=project.id, title="修复校验", description="补充空值校验"))

    data = snapshot(db)

    assert item.status == "queued"
    assert data["counts"]["queued"] == 1
    assert data["items"][0]["title"] == "修复校验"
    assert data["items"][0]["session_id"] is None
    assert item.mode == "investigate"


def test_snapshot_loads_card_previews_without_detail_queries(tmp_path):
    from sqlalchemy import event

    db = make_db()
    project = create_project(db, ProjectCreate(name="Light Board", repo_path=str(tmp_path)))
    for index in range(4):
        item = WorkItem(id=f"light-{index}", project_id=project.id, title=f"任务 {index}",
                        status="review", description="说明" * 10000, result_summary="报告" * 50000)
        db.add(item)
        db.add(TaskEvent(work_item_id=item.id, kind="knowledge_query", message="查询",
                         payload=json.dumps({"sources": ["证据" * 50000]})))
    db.commit()
    queries = []

    def record_query(_connection, _cursor, statement, _parameters, _context, _many):
        queries.append(statement)

    event.listen(db.bind, "before_cursor_execute", record_query)
    try:
        data = snapshot(db)
    finally:
        event.remove(db.bind, "before_cursor_execute", record_query)

    assert len(queries) == 2  # 项目、任务各一条，任务数增加不触发逐任务详情查询。
    assert data["counts"]["review"] == 4
    assert len(json.dumps(data).encode()) < 20000
    for card in data["items"]:
        assert card["description"] == "说明" * 150
        assert card["result_summary"] == "报告" * 150
        assert not {"review", "task_result", "knowledge_usage", "acceptance_matrix"} & card.keys()
    detail = item_dict(db, db.get(WorkItem, "light-0"))
    assert detail["description"] == "说明" * 10000
    assert detail["result_summary"] == "报告" * 50000
    assert detail["knowledge_usage"]["queries"][0]["sources"] == ["证据" * 50000]



def test_work_item_mode_controls_work_package_shape(tmp_path):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Mode Demo", repo_path=str(tmp_path)))
    change = create_work_item(db, WorkItemCreate(project_id=project.id, title="调整字段", mode="change"))
    delivery = create_work_item(db, WorkItemCreate(project_id=project.id, title="正式交付", mode="delivery"))

    change_package = ensure_work_package(db, change, project)
    delivery_package = ensure_work_package(db, delivery, project)

    assert change_package is not None and (change_package / "evidence").is_dir()
    assert not (change_package / "开发切片.md").exists()
    assert delivery_package is not None and (delivery_package / "evidence").is_dir()
    assert (delivery_package / "完成报告.md").is_file()
    assert (delivery_package / "任务结果.json").is_file()
    assert not (delivery_package / "验收矩阵.md").exists()
    assert not any((delivery_package / name).exists() for name in ["开发切片.md", "验证记录.md", "复核记录.md"])
    assert item_dict(db, delivery, project)["work_package_path"] == str(delivery_package)


def test_template_project_creation_runs_command_and_registers_project(tmp_path, monkeypatch):
    import services.workbench_service as service

    command = tmp_path / "new-dev-project"
    command.touch()
    monkeypatch.setattr(service, "NEW_DEV_PROJECT_COMMAND", command)
    monkeypatch.setattr(service, "NEW_DEV_PROJECT_ROOT", tmp_path)

    def create_template(args, **_kwargs):
        assert args == [str(command), "demo", "fuyun"]
        (tmp_path / "demo").mkdir()
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(service.subprocess, "run", create_template)
    project = create_project_from_template(make_db(), ProjectTemplateCreate(name="中文项目", directory_name="demo", project_type="fuyun"))

    assert project.name == "中文项目"
    assert project.repo_path == str(tmp_path / "demo")


def test_local_work_item_enters_queue_with_sqlite_foreign_keys(tmp_path):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys=ON")
    db = sessionmaker(bind=engine)()
    project = create_project(db, ProjectCreate(name="Foreign Key Demo", repo_path=str(tmp_path)))

    item = create_work_item(db, WorkItemCreate(project_id=project.id, title="修复校验"))

    assert db.query(TaskEvent).filter_by(work_item_id=item.id, kind="created").count() == 1


def test_work_item_keeps_normalized_module_key(tmp_path):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Demo", repo_path=str(tmp_path)))
    item = create_work_item(
        db,
        WorkItemCreate(project_id=project.id, title="修复校验", module_key=" 出口复运匹配 "),
    )

    assert item.module_key == "出口复运匹配"
    assert snapshot(db)["items"][0]["module_key"] == "出口复运匹配"


@pytest.mark.parametrize("mode", ["investigate", "change", "delivery"])
@pytest.mark.parametrize("external_id", [None, 123])
def test_workbench_first_prompt_preserves_task_facts_without_common_rules(tmp_path, mode, external_id):
    from services.workbench_service import build_task_prompt

    db = make_db()
    project = Project(id=1, name="模板项目", repo_path=str(tmp_path))
    item = WorkItem(id="prompt-facts", project_id=1, title="表单克隆与接口修改", mode=mode,
        external_id=external_id, description="原始需求\n1. 保留字段\n2. 新增入口", prompt="用户补充原文",
        next_prompt="本轮驳回原文", module_key="出口制单")
    db.add_all([project, item])
    db.flush()
    package = ensure_work_package(db, item, project)
    prompt = build_task_prompt(item, project, "诊断尚待核对")

    assert "【原始需求】\n" + item.description in prompt
    assert "【用户补充】\n用户补充原文" in prompt
    assert "【本轮复核反馈】\n本轮驳回原文" in prompt
    assert "【只读协助诊断：待核对线索】\n诊断尚待核对" in prompt
    assert "模块：出口制单" in prompt
    assert ("Redmine 工单 #123" in prompt) is bool(external_id)
    if package:
        assert f"工作包：{package}" in prompt
        assert "无（只读探索任务）" not in prompt
    else:
        assert "模式：探索排查" in prompt and "无（只读探索任务）" in prompt
    for rule in ("runtime.method", "failure_evidence", "code_before", "knowledge_search", "prepare_delivery", "执行要求", "菜单与按钮（含权限码）"):
        assert rule not in prompt


def test_workbench_delivery_prompt_requires_initialized_package(tmp_path):
    from services.workbench_service import build_task_prompt

    project = Project(name="未初始化", repo_path=str(tmp_path))
    item = WorkItem(id="missing-package", project_id=1, title="正式交付", mode="delivery")
    with pytest.raises(ValueError, match="尚未初始化工作包"):
        build_task_prompt(item, project)


def test_workbench_continuation_only_adds_feedback_and_resolves_stale_assumptions(tmp_path):
    from services.workbench_service import build_task_prompt

    project = Project(name="续跑", repo_path=str(tmp_path))
    item = WorkItem(id="continued", project_id=1, title="修复保存", next_prompt="原方案未覆盖真实入口", description="原始长需求")
    prompt = build_task_prompt(item, project, "新增诊断证据", reuse_context=True)
    assert "【本轮反馈】\n原方案未覆盖真实入口" in prompt
    assert "新增诊断证据" in prompt
    assert "以最新事实与当前规则为准" in prompt
    assert "中断的操作先核对实际状态" in prompt
    assert "原始长需求" not in prompt
    assert "交付字段契约" not in prompt and "runtime.method" not in prompt


def test_existing_session_receives_prompt_migration_once(tmp_path):
    from services.pi_workbench_service import _execution_prompt

    db = make_db()
    project = Project(id=1, name="旧会话", repo_path=str(tmp_path))
    item = WorkItem(id="migration", project_id=1, title="继续修复", mode="investigate", session_id="legacy")
    db.add_all([project, item])
    db.flush()
    db.add(ExecutionRun(id="old-prompt", work_item_id=item.id, session_id="legacy", prompt="旧交付字段契约", status="success"))
    db.commit()
    first, _ = _execution_prompt(db, item, project, None)
    assert "本会话工作台规则已更新" in first
    assert "原始需求、用户反馈、授权边界和真实证据继续保留" in first
    second, _ = _execution_prompt(db, item, project, None)
    assert "本会话工作台规则已更新" not in second
    assert db.query(TaskEvent).filter_by(work_item_id=item.id, kind="prompt_policy").count() == 1


def test_knowledge_usage_summary_marks_unclosed_scout_run_and_counts_main_usage():
    from services.workbench_service import knowledge_usage_summary

    db = make_db()
    project = Project(name="Knowledge Metrics", repo_path="/tmp/project")
    item = WorkItem(id="item-knowledge-metrics", project_id=1, title="知识指标")
    db.add_all([project, item])
    db.commit()
    add_event(db, item.id, "knowledge_query", "主代理查询", {"run_id": "run-1", "actor": "main", "question": "A"})
    add_event(db, item.id, "knowledge_read", "主代理回读", {"run_id": "run-1", "actor": "main", "path": "wiki/demo/a.md"})
    add_event(db, item.id, "knowledge_adopted", "采用直接页", {"run_id": "run-1", "path": "wiki/demo/a.md"})
    add_event(db, item.id, "knowledge_query", "scout 搜索", {"run_id": "run-1", "actor": "scout", "question": "B"})
    add_event(db, item.id, "knowledge_query", "另一轮 scout 搜索", {"run_id": "run-2", "actor": "scout", "question": "C"})
    add_event(db, item.id, "knowledge_scout", "另一轮探查结果", {
        "run_id": "run-2", "status": "ok", "evidence": [{"path": "wiki/other/analogy.md", "relevance": "analogy"}],
    })

    summary = knowledge_usage_summary(db, item.id)

    assert summary["unclosed_scout_runs"] == ["run-1"]
    assert summary["metrics"] == {
        "main_query_count": 1,
        "main_read_count": 1,
        "adopted_count": 1,
        "analogy_unadopted_count": 1,
        "unclosed_scout_count": 1,
    }


def test_created_work_item_persists_acceptance_matrix(tmp_path):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Matrix Demo", repo_path=str(tmp_path)))

    item = create_work_item(db, WorkItemCreate(project_id=project.id, title="补充接口验证"))

    assert item.acceptance_matrix
    assert {row["id"] for row in __import__("json").loads(item.acceptance_matrix)} == {
        "scope", "platform", "code", "data", "runtime", "evidence"
    }


def test_prepare_acceptance_matrix_records_startup_event(tmp_path):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Matrix Event Demo", repo_path=str(tmp_path)))
    item = create_work_item(db, WorkItemCreate(project_id=project.id, title="补充接口验证", mode="change"))

    from services.workbench_service import prepare_acceptance_matrix

    prepare_acceptance_matrix(db, item, project)
    db.commit()

    event = db.query(TaskEvent).filter_by(work_item_id=item.id, kind="acceptance_matrix_ready").one()
    assert "runtime" in event.payload


def test_fuyun_change_summary_keeps_previous_review_after_rerun(tmp_path):
    from services.workbench_service import fuyun_change_summary_for_item

    db = make_db()
    project = Project(id=1, name="demo", repo_path=str(tmp_path))
    item = WorkItem(id="item-history", project_id=1, title="demo", result_summary="本轮仅记录修复结果")
    run = ExecutionRun(id="run-history", work_item_id=item.id, session_id="session-history", prompt="demo", status="success", final_text="旧报告")
    old = Review(id="review-old", work_item_id=item.id, run_id=run.id, status="rejected", summary="## 浮云平台变更\n\n- 视图 `demoView`：新增列")
    db.add_all([project, item, run, old])
    db.commit()

    assert "demoView" in fuyun_change_summary_for_item(db, item)
    history = item_dict(db, item)["fuyun_change_rounds"]
    assert history == [{"round": 1, "changes": [], "summary": "- 视图 `demoView`：新增列"}]
    db.close()


def test_fuyun_changes_group_actual_deltas_by_rejection_round_latest_first(tmp_path):
    db = make_db()
    start = datetime(2026, 11, 23, 9)
    project = Project(id=1, name="rounds", repo_path=str(tmp_path))
    item = WorkItem(id="rounds", project_id=1, title="表单联动", status="review")
    runs = [ExecutionRun(id=name, work_item_id=item.id, session_id=name, prompt="修复",
                         started_at=start + timedelta(hours=hours))
            for name, hours in [("r1", 0), ("r2", 3), ("r2-recovered", 4), ("r3", 6)]]
    reviews = [Review(id=name, work_item_id=item.id, run_id=run_id, status=status, summary="",
                      created_at=start + timedelta(hours=created), decided_at=start + timedelta(hours=decided))
               for name, run_id, status, created, decided in [
                   ("first", "r1", "rejected", 1, 2), ("second", "r2-recovered", "rejected", 4.5, 5),
                   ("third", "r3", "pending", 7, 8)]]
    db.add_all([project, item, *runs, *reviews])
    from services.task_result_service import TaskResult
    initial = {"target": "form:1", "name": "来源表单", "change": "补齐联动配置", "code": "sourceForm",
               "code_after": "first", "status": "applied", "version_before": "1", "version_after": "2",
               "evidence": "evidence/first.json"}
    inherited = {**initial, "target": "view:2", "name": "关联列表"}
    repaired = {**initial, "change": "等待异步加载后回填", "code_before": "first", "code_after": "fixed",
                "version_before": "2", "version_after": "3", "evidence": "evidence/second.json"}
    rolled_back = {**repaired, "status": "reverted", "change": "回滚来源表单"}
    for run_id, changes in [("r1", [initial, inherited]), ("r2", [repaired, inherited]),
                            ("r2-recovered", [repaired, inherited]), ("r3", [rolled_back, inherited]),
                            ("r3", [rolled_back, inherited])]:
        result = TaskResult(work_item_id=item.id, requirements=[], platform_changes=changes).model_dump()
        db.add(TaskEvent(work_item_id=item.id, kind="task_result", message="结果", created_at=start + timedelta(days=1),
                         payload=json.dumps({**result, "run_id": run_id})))
        db.flush()
    # 结果事件均晚于驳回时间，仍须按来源运行归属，不误标为同一轮。
    db.commit()
    groups = item_dict(db, item)["fuyun_change_rounds"]
    assert [group["round"] for group in groups] == [3, 2, 1]
    assert [len(group["changes"]) for group in groups] == [1, 1, 2]
    assert groups[0]["changes"][0]["status"] == "已回滚"
    assert groups[1]["changes"][0]["code_after"] == "fixed"
    assert groups[2]["changes"][0]["code_after"] == "first"
    assert groups[2]["changes"][1]["target"] == "view:2"
    db.close()


def test_fuyun_snapshot_diffs_show_verified_writes_without_agent_results(tmp_path, monkeypatch):
    from services.pi_workbench_service import PiRuntime

    session_factory = make_session_factory()
    db = session_factory()
    monkeypatch.setattr("services.pi_workbench_service.SessionLocal", session_factory)
    package = tmp_path / "work" / "task"
    evidence = package / "evidence"
    evidence.mkdir(parents=True)
    project = Project(id=1, name="snapshots", repo_path=str(tmp_path))
    item = WorkItem(id="snapshots", project_id=1, title="表单", work_package_path=str(package))
    run = ExecutionRun(id="run", work_item_id=item.id, session_id="session", prompt="调整配置")
    db.add_all([project, item, run])
    db.commit()
    runtime = PiRuntime(item.id, run.id, project, "session", "write", work_package_path=str(package))

    def record(name, kind, target="form:123", directory=evidence, run_id=run.id):
        before = {"id": "123", "formModel": '{"label":"旧值","updateRule":"旧规则"}', "password": "old-password", "updateTime": 1}
        after = {"id": "123", "formModel": '{"updateRule":"新规则","label":"旧值"}', "password": "new-password", "updateTime": 2}
        (directory / f"{name}.snapshots.json").write_text(json.dumps({
            "version": 1, "target": "form:123", "instance": "https://test.invalid", "before": before, "after": after,
        }), encoding="utf-8")
        runtime._event(kind, "审计", {"run_id": run_id, "target": target, "audit_path": str(directory / f"{name}.md")})

    record("first", "fuyun_write_completed")
    record("first", "fuyun_write_completed")
    record("pending", "fuyun_write_pending")
    record("other-target", "fuyun_write_completed", target="form:789")
    record("other-run", "fuyun_write_completed", run_id="unrelated")
    record("outside", "fuyun_write_completed", directory=tmp_path)
    record("second", "fuyun_readback_completed")
    for file in evidence.iterdir():
        file.unlink()
    evidence.rmdir()

    groups = item_dict(db, item)["fuyun_change_rounds"]
    assert len(groups) == 1
    change, = groups[0]["changes"]
    assert change["target"] == "form:123"
    assert len(change["snapshot_diffs"]) == 2
    lines = "\n".join(change["snapshot_diffs"][0]["lines"])
    assert '-    "updateRule": "旧规则"' in lines
    assert '+    "updateRule": "新规则"' in lines
    assert 'updateTime' not in lines and 'old-password' not in lines and 'new-password' not in lines
    db.close()


def test_fuyun_change_summary_prefers_work_package_report(tmp_path):
    from services.workbench_service import extract_fuyun_change_summary_for_item

    package = tmp_path / "RM-1-demo"
    package.mkdir()
    (package / "完成报告.md").write_text(
        "改动摘要：略\n\n## 浮云平台变更\n\n- 表单 `submitToBolForm` ID `123`：`modifyVersion 36 -> 37`。\n\n## 验证命令及结果\n\n- 略\n",
        encoding="utf-8",
    )
    item = WorkItem(
        id="item-pkg-report",
        project_id=1,
        title="demo",
        work_package_path=str(package),
        result_summary="已完成正式交付，交付材料见工作包。",
    )

    summary = extract_fuyun_change_summary_for_item(item)

    assert "submitToBolForm" in summary
    assert "36 -> 37" in summary
    assert "验证命令" not in summary


def test_fuyun_change_summary_falls_back_to_result_summary_without_package(tmp_path):
    from services.workbench_service import extract_fuyun_change_summary_for_item

    item = WorkItem(
        id="item-no-pkg",
        project_id=1,
        title="demo",
        work_package_path=None,
        result_summary="## 浮云平台变更\n\n- 列表 `demoPage` ID `456`：新增列。\n",
    )

    summary = extract_fuyun_change_summary_for_item(item)

    assert "demoPage" in summary


def test_extract_fuyun_change_summary_stops_at_next_section():
    summary = """已完成调整。

## 浮云平台变更
- 表单 `tDemoForm`（ID `100`）：版本 8 -> 9
- `agentNameEn.required`：true -> false

## 验证结果
- 回读通过
"""

    assert extract_fuyun_change_summary(summary) == (
        "- 表单 `tDemoForm`（ID `100`）：版本 8 -> 9\n"
        "- `agentNameEn.required`：true -> false"
    )


def test_extract_fuyun_change_summary_falls_back_to_legacy_completed_section():
    summary = """**已完成**

- 表单 `tDemoForm`（ID `100`）版本 `8 -> 9`：展示精度改为 6 位。
- 未改后端代码。

**验证**

- 已通过 `fuyun_write` 写入、回读和审计。
"""

    assert extract_fuyun_change_summary(summary) == (
        "以下内容从完成报告兼容提取：\n"
        "- 表单 `tDemoForm`（ID `100`）版本 `8 -> 9`：展示精度改为 6 位。\n"
        "- 未改后端代码。"
    )


def test_extract_fuyun_change_summary_falls_back_to_legacy_model_context():
    summary = """- 两张表头物理列原为 `numeric(16,4)`。已扩容为 `numeric(18,6)`：
  - `t_gw_bol_e_head.port_other_tax_rate`
  - `t_tha_dec_e_head.other_rate_at_destination_port`
- 对应 Fuyun 表模型已同步为 `colLength=18`、`colPointLength=6`，表单精度保持 6 位；两表回读均通过。

验证结果：通过
"""

    assert extract_fuyun_change_summary(summary) == (
        "以下内容从完成报告兼容提取：\n"
        "- 两张表头物理列原为 `numeric(16,4)`。已扩容为 `numeric(18,6)`：\n"
        "  - `t_gw_bol_e_head.port_other_tax_rate`\n"
        "  - `t_tha_dec_e_head.other_rate_at_destination_port`\n"
        "- 对应 Fuyun 表模型已同步为 `colLength=18`、`colPointLength=6`，表单精度保持 6 位；两表回读均通过。"
    )


def test_extract_fuyun_change_summary_accepts_appended_platform_heading():
    summary = """本轮追加的平台变更：

- 视图：`tExportDecHeadList`，ID `1793472455004655618`
- 列：`invoice_no`，`isDefaultQuery`：`N -> Y`

验证结果：回读通过
"""

    assert extract_fuyun_change_summary(summary) == (
        "- 视图：`tExportDecHeadList`，ID `1793472455004655618`\n"
        "- 列：`invoice_no`，`isDefaultQuery`：`N -> Y`"
    )


def test_backfill_acceptance_matrix_from_work_package(tmp_path):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Matrix Backfill", repo_path=str(tmp_path)))
    item = create_work_item(db, WorkItemCreate(project_id=project.id, title="平台配置", mode="change"))
    package = ensure_work_package(db, item, project)
    (package / "验收矩阵.md").write_text(
        "| 层 | 必检 | 验收要求 | 验证方式 | 状态 | 证据 |\n"
        "|---|---|---|---|---|---|\n"
        "| 平台/配置 | 是 | req | verify | passed | `evidence/post.json` |\n"
        "| 运行时/业务 | 是 | req | verify | n/a | `验证记录.md` |\n",
        encoding="utf-8",
    )

    backfill_acceptance_matrix(db, item, project, "完成")
    db.commit()

    rows = {row["id"]: row for row in json.loads(item.acceptance_matrix)}
    assert rows["platform"]["status"] == "passed"
    assert rows["platform"]["evidence"] == "`evidence/post.json`"
    assert rows["runtime"]["status"] == "n/a"
    assert db.query(TaskEvent).filter_by(work_item_id=item.id, kind="acceptance_matrix_backfilled").count() == 1


def test_backfill_acceptance_matrix_accepts_reformatted_table(tmp_path):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Matrix Reformat", repo_path=str(tmp_path)))
    item = create_work_item(db, WorkItemCreate(project_id=project.id, title="平台配置", mode="change"))
    package = ensure_work_package(db, item, project)
    (package / "验收矩阵.md").write_text(
        "| 层 | 必检 | 状态 | 核验结果与证据 |\n"
        "|---|---|---|---|\n"
        "| scope 需求与范围 | 是 | passed | 见开发切片 |\n"
        "| runtime 运行时/业务动作 | 是 | n/a | 后端未启动，交人工 |\n",
        encoding="utf-8",
    )

    backfill_acceptance_matrix(db, item, project, "完成")
    db.commit()

    rows = {row["id"]: row for row in json.loads(item.acceptance_matrix)}
    assert rows["scope"]["status"] == "passed"
    assert rows["scope"]["evidence"] == "见开发切片"
    assert rows["runtime"]["status"] == "n/a"
    assert db.query(TaskEvent).filter_by(work_item_id=item.id, kind="warning").count() == 0


def test_backfill_acceptance_matrix_locates_columns_by_header(tmp_path):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Matrix Header", repo_path=str(tmp_path)))
    item = create_work_item(db, WorkItemCreate(project_id=project.id, title="平台配置", mode="change"))
    package = ensure_work_package(db, item, project)
    (package / "验收矩阵.md").write_text(
        "| 层 | 状态 | 证据 | 备注 |\n"
        "|---|---|---|---|\n"
        "| scope 需求与范围 | passed | 见开发切片 | 无 |\n"
        "\n"
        "| 层 | 必检 | 核验结果与证据 | 状态 |\n"
        "|---|---|---|---|\n"
        "| code 代码/服务 | 是 | 16项测试通过 | passed |\n"
        "| data 数据/数据库 | 是 | 校验内审状态过滤 | passed |\n",
        encoding="utf-8",
    )

    backfill_acceptance_matrix(db, item, project, "完成")
    db.commit()

    rows = {row["id"]: row for row in json.loads(item.acceptance_matrix)}
    assert rows["scope"] == {**rows["scope"], "status": "passed", "evidence": "见开发切片"}
    assert rows["code"] == {**rows["code"], "status": "passed", "evidence": "16项测试通过"}
    assert rows["data"]["status"] == "passed"
    assert rows["data"]["evidence"] == "校验内审状态过滤"


def test_backfill_acceptance_matrix_warns_when_file_unparseable(tmp_path):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Matrix Warn", repo_path=str(tmp_path)))
    item = create_work_item(db, WorkItemCreate(project_id=project.id, title="平台配置", mode="change"))
    package = ensure_work_package(db, item, project)
    (package / "验收矩阵.md").write_text("全部通过，详见完成报告。\n", encoding="utf-8")

    backfill_acceptance_matrix(db, item, project, "完成")
    db.commit()

    assert db.query(TaskEvent).filter_by(work_item_id=item.id, kind="warning").count() == 1


def test_acceptance_matrix_marks_platform_required_for_button_trigger_task(tmp_path):
    from services.workbench_service import build_acceptance_matrix

    item = WorkItem(id="item-trigger", project_id=1, title="进口制单-表头保存时回填", description="生成草单按钮触发")

    rows = {row["id"]: row for row in build_acceptance_matrix(item)}

    assert rows["platform"]["required"] is True


def test_item_dict_marks_legacy_report_without_structured_fuyun_changes(tmp_path):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Legacy Report", repo_path=str(tmp_path)))
    item = WorkItem(id="item-legacy", project_id=project.id, title="旧任务", result_summary="只修改了后端代码")
    db.add(item)
    db.commit()

    data = item_dict(db, item, project)

    assert data["fuyun_change_summary"] == "历史任务未记录结构化的浮云平台变更。"


def test_workbench_prompt_keeps_pi_reviewer_after_codex_escalation(tmp_path):
    from services.workbench_service import build_task_prompt

    project = Project(name="Scout Demo", repo_path=str(tmp_path))
    item = WorkItem(id="item-scout", project_id=1, title="定位接口")

    prompt = build_task_prompt(item, project, "涉及 src/api.py")

    assert "【只读协助诊断：待核对线索】" in prompt


def test_completed_items_sort_by_completion_time_not_priority(tmp_path):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Done Demo", repo_path=str(tmp_path)))
    completed_at = datetime.now(timezone.utc)
    older = WorkItem(
        id="done-older",
        project_id=project.id,
        title="较早完成",
        status="done",
        priority=100,
        completed_at=completed_at - timedelta(minutes=5),
    )
    newer = WorkItem(
        id="done-newer",
        project_id=project.id,
        title="较晚完成",
        status="done",
        priority=1,
        completed_at=completed_at,
    )
    db.add_all([older, newer])
    db.commit()

    completed = [item for item in snapshot(db)["items"] if item["status"] == "done"]

    assert [item["id"] for item in completed] == ["done-newer", "done-older"]


def test_module_lock_only_conflicts_with_same_project_and_module():
    from services.workbench_scheduler import _has_module_conflict

    active = WorkItem(id="active", project_id=1, title="表单任务", status="review", module_key="出口制单")
    other_module = WorkItem(id="other", project_id=1, title="列表任务", status="queued", module_key="出口复运")
    same_module = WorkItem(id="same", project_id=1, title="表单任务二", status="queued", module_key="出口制单")
    unspecified = WorkItem(id="unspecified", project_id=1, title="未知模块", status="queued")
    other_project = WorkItem(id="project-2", project_id=2, title="其他项目", status="queued", module_key="出口制单")

    assert _has_module_conflict(other_module, [active]) is False
    assert _has_module_conflict(same_module, [active]) is True
    assert _has_module_conflict(unspecified, [active]) is True
    assert _has_module_conflict(other_project, [active]) is False


def test_module_key_can_be_updated_to_project_lock(tmp_path):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Demo", repo_path=str(tmp_path)))
    item = create_work_item(db, WorkItemCreate(project_id=project.id, title="修复校验", module_key="出口复运"))

    update_module_key(db, item, None)

    assert item.module_key is None


def test_redmine_work_item_uses_issue_snapshot(tmp_path, monkeypatch):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Redmine Demo", repo_path=str(tmp_path)))
    monkeypatch.setattr(
        "services.redmine_service.fetch_issue",
        lambda issue_id: {
            "id": issue_id,
            "subject": "工单标题",
            "description": "工单描述",
            "project_id": "demo",
            "attachments": [
                {"id": 99, "filename": "screenshot.png", "content_type": "image/png", "filesize": 1024}
            ],
            "raw": {"id": issue_id},
        },
    )

    item = create_work_item(db, WorkItemCreate(project_id=project.id, redmine_issue_id=123))

    assert item.source_type == "redmine"
    assert item.external_id == 123
    assert item.mode == "delivery"
    assert item.title == "工单标题"
    assert snapshot(db)["items"][0]["attachments"] == [
        {"id": 99, "filename": "screenshot.png", "content_type": "image/png", "filesize": 1024}
    ]


def test_redmine_work_item_keeps_user_supplement_in_prompt(tmp_path, monkeypatch):
    from services.workbench_service import build_task_prompt

    db = make_db()
    project = create_project(db, ProjectCreate(name="Redmine Supplement", repo_path=str(tmp_path)))
    monkeypatch.setattr(
        "services.redmine_service.fetch_issue",
        lambda issue_id: {"id": issue_id, "subject": "工单标题", "description": "工单原始描述"},
    )

    item = create_work_item(
        db,
        WorkItemCreate(project_id=project.id, redmine_issue_id=123, description="注意进出口按钮名称不同"),
    )
    ensure_work_package(db, item, project)
    prompt = build_task_prompt(item, project)

    assert item.description == "工单原始描述"
    assert item.prompt == "注意进出口按钮名称不同"
    assert "【原始需求】\n工单原始描述" in prompt
    assert "【用户补充】\n注意进出口按钮名称不同" in prompt
    assert item_dict(db, item, project)["supplemental_description"] == "注意进出口按钮名称不同"


def test_review_rejects_back_to_queue_then_local_approval_finishes(tmp_path):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Review Demo", repo_path=str(tmp_path)))
    item = create_work_item(db, WorkItemCreate(project_id=project.id, title="待复核任务"))
    run = ExecutionRun(id="run-1", work_item_id=item.id, session_id="session-1", prompt="do it", status="success")
    review = Review(id="review-1", work_item_id=item.id, run_id=run.id, summary="已完成")
    db.add_all([run, review])
    item.status = "review"
    db.commit()

    reject_review(db, item, ReviewReject(feedback="补充边界测试"))
    assert item.status == "queued"
    assert item.next_prompt == "补充边界测试"

    item.status = "review"
    review.status = "pending"
    db.commit()
    approve_review(db, item, ReviewApprove(resolution_notes="验证通过"))
    assert item.status == "done"
    assert review.status == "approved"


def test_first_review_rejection_queues_pi_and_starts_parallel_diagnosis(tmp_path, monkeypatch):
    from types import SimpleNamespace

    db = make_db()
    project = create_project(db, ProjectCreate(name="Escalation Demo", repo_path=str(tmp_path)))
    item = create_work_item(db, WorkItemCreate(project_id=project.id, title="连续失败任务"))
    review = Review(id="review-1", work_item_id=item.id, run_id="run-1", status="pending", summary="第一次")
    db.add(review)
    item.status = "review"
    db.commit()
    monkeypatch.setattr(
        "services.workbench_service.get_settings",
        lambda: SimpleNamespace(workbench=SimpleNamespace(codex_escalation_enabled=True, codex_escalation_rejection_threshold=1)),
    )

    needs_codex = reject_review(db, item, ReviewReject(feedback="仍未通过"))

    assert needs_codex is True
    assert item.status == "queued"
    assert item.next_prompt == "仍未通过"
    assert item.error is None
    assert db.query(TaskEvent).filter_by(work_item_id=item.id, kind="codex_escalation_started").count() == 1


def test_review_rejection_saves_pasted_image_for_pi(tmp_path, monkeypatch):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Image Review", repo_path=str(tmp_path)))
    item = create_work_item(db, WorkItemCreate(project_id=project.id, title="带图复核任务"))
    run = ExecutionRun(id="run-image", work_item_id=item.id, session_id="session-image", prompt="do it", status="success")
    review = Review(id="review-image", work_item_id=item.id, run_id=run.id, summary="已完成")
    db.add_all([run, review])
    item.status = "review"
    db.commit()
    monkeypatch.setattr("services.workbench_service.REVIEW_IMAGE_DIR", tmp_path / "review-images")

    reject_review(
        db,
        item,
        ReviewReject(
            feedback="截图中的字段仍然没有显示",
            images=[ReviewImage(data_url="data:image/png;base64,aW1hZ2U=")],
        ),
    )

    image_path = next((tmp_path / "review-images" / item.id).iterdir())
    assert image_path.read_bytes() == b"image"
    assert str(image_path) in item.next_prompt
    assert str(image_path) in review.feedback
    artifact = db.query(ReviewImageArtifact).one()
    assert artifact.sha256
    assert artifact.size_bytes == 5


def test_review_image_cleanup_marks_expired_artifact(tmp_path, monkeypatch):
    db = make_db()
    monkeypatch.setattr("services.workbench_service.REVIEW_IMAGE_DIR", tmp_path / "review-images")
    image_path = tmp_path / "expired.png"
    image_path.write_bytes(b"expired")
    artifact = ReviewImageArtifact(
        id="image-1",
        review_id="review-1",
        path=str(image_path),
        sha256="x" * 64,
        size_bytes=7,
        created_at=datetime.now(timezone.utc) - timedelta(days=31),
    )
    db.add(artifact)
    db.commit()

    deleted = cleanup_review_images(db, datetime.now(timezone.utc))

    assert deleted == 1
    assert image_path.exists() is False
    assert artifact.deleted_at is not None


def _make_package_with_evidence(base: Path, name: str) -> Path:
    package = base / "work" / name
    (package / "evidence").mkdir(parents=True)
    (package / "evidence" / "snapshot.json").write_text("{}", encoding="utf-8")
    (package / "完成报告.md").write_text("done", encoding="utf-8")
    return package


def test_archive_stale_work_packages_compresses_evidence(tmp_path):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Archive Demo", repo_path=str(tmp_path)))
    item = create_work_item(db, WorkItemCreate(project_id=project.id, title="旧任务"))
    package = _make_package_with_evidence(tmp_path, "WB-old")
    item.work_package_path = str(package)
    item.status = "done"
    item.completed_at = datetime.now().astimezone() - timedelta(days=8)
    db.commit()

    archived = archive_stale_work_packages(db, datetime.now().astimezone())

    assert archived == 1
    assert not (package / "evidence").exists()
    with tarfile.open(package / "evidence.tar.gz") as tar:
        assert "evidence/snapshot.json" in tar.getnames()
    assert (package / "完成报告.md").read_text(encoding="utf-8") == "done"
    assert archive_stale_work_packages(db, datetime.now().astimezone()) == 0


def test_archive_stale_work_packages_skips_recent_completion(tmp_path):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Archive Demo", repo_path=str(tmp_path)))
    item = create_work_item(db, WorkItemCreate(project_id=project.id, title="新任务"))
    package = _make_package_with_evidence(tmp_path, "WB-recent")
    item.work_package_path = str(package)
    item.status = "done"
    item.completed_at = datetime.now().astimezone() - timedelta(days=1)
    db.commit()

    assert archive_stale_work_packages(db, datetime.now().astimezone()) == 0
    assert (package / "evidence").is_dir()


def test_archive_stale_work_packages_skips_package_with_active_sibling(tmp_path):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Archive Demo", repo_path=str(tmp_path)))
    package = _make_package_with_evidence(tmp_path, "WB-reopened")
    stale = create_work_item(db, WorkItemCreate(project_id=project.id, title="旧任务"))
    stale.work_package_path = str(package)
    stale.status = "done"
    stale.completed_at = datetime.now().astimezone() - timedelta(days=8)
    reopened = create_work_item(db, WorkItemCreate(project_id=project.id, title="重开任务"))
    reopened.work_package_path = str(package)
    db.commit()

    assert archive_stale_work_packages(db, datetime.now().astimezone()) == 0
    assert (package / "evidence").is_dir()


def test_normalize_redmine_issue():
    issue = normalize_issue(
        42,
        {
            "id": 42,
            "subject": "导入失败",
            "project": {"identifier": "gw3", "name": "关务3.0"},
            "status": {"name": "处理中"},
            "priority": {"name": "高"},
        },
    )

    assert issue["subject"] == "导入失败"
    assert issue["project_id"] == "gw3"
    assert issue["status"] == "处理中"


def test_blocker_response_recovers_without_live_pi(tmp_path, monkeypatch):
    factory = make_session_factory()
    db = factory()
    project = Project(name="Blocked Demo", repo_path=str(tmp_path))
    db.add(project)
    db.commit()
    item = WorkItem(id="item-1", project_id=project.id, title="等待权限", status="blocked", session_id="old-session")
    run = ExecutionRun(id="run-2", work_item_id=item.id, session_id="old-session", prompt="do it")
    blocker = Blocker(
        id="blocker-1",
        work_item_id=item.id,
        run_id=run.id,
        request_id="rpc-1",
        method="confirm",
        title="需要权限",
    )
    db.add_all([item, run, blocker])
    db.commit()
    db.close()
    monkeypatch.setattr("services.pi_workbench_service.SessionLocal", factory)

    from services.pi_workbench_service import respond_to_blocker

    respond_to_blocker("blocker-1", True, None)

    db = factory()
    recovered = db.get(WorkItem, "item-1")
    assert recovered.status == "queued"
    assert recovered.session_id != "old-session"
    assert "用户已允许" in recovered.next_prompt


def test_reload_pi_resources_uses_live_runtime(tmp_path, monkeypatch):
    item_id = "item-reload"
    factory = make_session_factory()
    db = factory()
    project = Project(name="Reload Demo", repo_path=str(tmp_path))
    db.add(project)
    db.commit()
    item = WorkItem(id=item_id, project_id=project.id, title="重新加载", status="running", session_id="session-reload")
    db.add(item)
    db.commit()
    db.close()

    class Runtime:
        called = False

        def reload_resources(self):
            self.called = True

    runtime = Runtime()
    monkeypatch.setattr("services.pi_workbench_service.SessionLocal", factory)
    from services import pi_workbench_service

    with pi_workbench_service._runtime_lock:
        pi_workbench_service._runtimes[item_id] = runtime
    try:
        pi_workbench_service.reload_pi_resources(item_id)
    finally:
        pi_workbench_service._remove_runtime(item_id)

    db = factory()
    assert runtime.called is True
    event = db.query(TaskEvent).filter_by(work_item_id=item_id).one()
    assert event.kind == "pi_reloaded"


@pytest.mark.parametrize("with_diagnosis", [False, True])
def test_restart_pi_runtime_reuses_session(tmp_path, monkeypatch, with_diagnosis):
    item_id = "item-restart"
    factory = make_session_factory()
    db = factory()
    project = Project(name="Restart Demo", repo_path=str(tmp_path))
    db.add(project)
    db.commit()
    item = WorkItem(id=item_id, project_id=project.id, title="安全重启", status="running", session_id="same-session")
    old_run = ExecutionRun(id="run-old", work_item_id=item_id, session_id="same-session", prompt="do it")
    db.add_all([item, old_run])
    if with_diagnosis:
        add_event(db, item_id, "codex_escalation_ready", "诊断完成", {"summary": "重启后核对旧响应"})
    db.commit()
    db.close()

    class OldRuntime:
        run_id = "run-old"
        session_id = "same-session"
        stopped = False

        def stop_for_restart(self):
            self.stopped = True

    class NewRuntime:
        instances = []

        def __init__(self, item_id, run_id, project, session_id, prompt):
            self.item_id = item_id
            self.run_id = run_id
            self.session_id = session_id
            self.prompt = prompt
            self.started = False
            self.instances.append(self)

        def start(self):
            self.started = True

    old_runtime = OldRuntime()
    monkeypatch.setattr("services.pi_workbench_service.SessionLocal", factory)
    from services import pi_workbench_service

    monkeypatch.setattr(pi_workbench_service, "PiRuntime", NewRuntime)
    with pi_workbench_service._runtime_lock:
        pi_workbench_service._runtimes[item_id] = old_runtime
    try:
        pi_workbench_service.restart_pi_runtime(item_id)
        current_runtime = pi_workbench_service._runtimes[item_id]
    finally:
        pi_workbench_service._remove_runtime(item_id)

    db = factory()
    recovered = db.get(WorkItem, item_id)
    interrupted = db.get(ExecutionRun, "run-old")
    new_run = db.query(ExecutionRun).filter(ExecutionRun.id != "run-old").one()
    assert old_runtime.stopped is True
    assert interrupted.status == "interrupted"
    assert recovered.status == "running"
    assert recovered.session_id == "same-session"
    assert new_run.session_id == "same-session"
    assert current_runtime.started is True
    assert "安全重启" in current_runtime.prompt
    assert "继续当前任务" in current_runtime.prompt
    assert "执行要求：" not in current_runtime.prompt
    assert (current_runtime.pending_diagnosis_event_id is not None) == with_diagnosis
    assert ("重启后核对旧响应" in current_runtime.prompt) == with_diagnosis
    assert db.query(TaskEvent).filter_by(work_item_id=item_id, kind="codex_escalation_delivered").count() == 0


def test_gateway_failure_enters_review_with_reason(tmp_path, monkeypatch):
    from services import pi_workbench_service

    factory = make_session_factory()
    db = factory()
    project = Project(name="Gateway Demo", repo_path=str(tmp_path))
    item = WorkItem(id="item-gateway", project_id=1, title="网关任务", status="running", session_id="gateway-session")
    run = ExecutionRun(id="run-gateway", work_item_id=item.id, session_id=item.session_id, prompt="do it")
    db.add_all([project, item, run])
    db.commit()
    item_id = item.id
    run_id = run.id
    session_id = item.session_id
    db.close()
    runtime = pi_workbench_service.PiRuntime(item_id, run_id, project, session_id, "do it")
    monkeypatch.setattr(pi_workbench_service, "SessionLocal", factory)
    monkeypatch.setattr(pi_workbench_service, "_notify", lambda *args, **kwargs: None)
    with pi_workbench_service._runtime_lock:
        pi_workbench_service._runtimes[item_id] = runtime
    try:
        runtime._fail("Connection error.")
    finally:
        pi_workbench_service._remove_runtime(item_id)

    db = factory()
    recovered = db.get(WorkItem, item_id)
    review = db.query(Review).filter_by(work_item_id=item_id).one()
    assert recovered.status == "review"
    assert "网关连接失败" in recovered.result_summary
    assert review.status == "pending"
    assert review.run_id == run.id
    assert db.query(TaskEvent).filter_by(work_item_id=item_id, kind="gateway_failed").count() == 1


def test_message_end_records_provider_gateway_error(tmp_path, monkeypatch):
    from services import pi_workbench_service

    factory = make_session_factory()
    db = factory()
    project = Project(name="Gateway Event Demo", repo_path=str(tmp_path))
    item = WorkItem(id="item-gateway-event", project_id=1, title="网关事件", status="running")
    run = ExecutionRun(id="run-gateway-event", work_item_id=item.id, session_id="gateway-event-session", prompt="do it")
    db.add_all([project, item, run])
    db.commit()
    item_id = item.id
    run_id = run.id
    session_id = run.session_id
    db.close()
    runtime = pi_workbench_service.PiRuntime(item_id, run_id, project, session_id, "do it")
    monkeypatch.setattr(pi_workbench_service, "SessionLocal", factory)
    with pi_workbench_service._runtime_lock:
        pi_workbench_service._runtimes[item_id] = runtime
    try:
        runtime._handle_event({
            "type": "message_end",
            "message": {"role": "assistant", "stopReason": "error", "errorMessage": "Connection error."},
        })
    finally:
        pi_workbench_service._remove_runtime(item_id)

    db = factory()
    event = db.query(TaskEvent).filter_by(work_item_id=item_id, kind="gateway_error").one()
    assert "Connection error." in event.message
    assert runtime.gateway_failures == ["Connection error."]


def _settle_after_events(tmp_path, monkeypatch, suffix, events):
    from services import pi_workbench_service

    factory = make_session_factory()
    db = factory()
    project = Project(name="Gateway Settle Demo", repo_path=str(tmp_path))
    item = WorkItem(id=f"item-{suffix}", project_id=1, title="网关收口", status="running", session_id=f"{suffix}-session")
    run = ExecutionRun(id=f"run-{suffix}", work_item_id=item.id, session_id=item.session_id, prompt="do it")
    db.add_all([project, item, run])
    db.commit()
    item_id, run_id, session_id = item.id, run.id, item.session_id
    db.refresh(project)
    db.close()
    runtime = pi_workbench_service.PiRuntime(item_id, run_id, project, session_id, "do it")
    monkeypatch.setattr(pi_workbench_service, "SessionLocal", factory)
    monkeypatch.setattr(pi_workbench_service, "_notify", lambda *args, **kwargs: None)
    monkeypatch.setattr(pi_workbench_service, "_work_package_strays", lambda *args, **kwargs: [])
    monkeypatch.setattr(pi_workbench_service, "collect_review", lambda *args, **kwargs: ("", "", ""))
    monkeypatch.setattr(pi_workbench_service, "backfill_acceptance_matrix", lambda *args, **kwargs: None)
    with pi_workbench_service._runtime_lock:
        pi_workbench_service._runtimes[item_id] = runtime
    try:
        for event in events:
            runtime._handle_event(event)
    finally:
        pi_workbench_service._remove_runtime(item_id)
    return factory(), item_id, run_id


_OVERLOADED = "OpenAI upstream is currently overloaded, please retry shortly."


def test_settled_after_exhausted_gateway_retries_enters_review_as_gateway_failed(tmp_path, monkeypatch):
    error_message = {"role": "assistant", "stopReason": "error", "errorMessage": _OVERLOADED}
    db, item_id, run_id = _settle_after_events(tmp_path, monkeypatch, "gw-exhausted", [
        {"type": "message_end", "message": error_message},
        {"type": "message_end", "message": error_message},
        {"type": "agent_settled"},
    ])

    item = db.get(WorkItem, item_id)
    assert item.status == "review"
    assert "网关连接失败" in item.result_summary
    assert db.get(ExecutionRun, run_id).status == "failed"
    assert db.query(TaskEvent).filter_by(work_item_id=item_id, kind="gateway_failed").count() == 1


def test_settled_after_gateway_retry_succeeded_completes_normally(tmp_path, monkeypatch):
    db, item_id, run_id = _settle_after_events(tmp_path, monkeypatch, "gw-recovered", [
        {"type": "message_end", "message": {"role": "assistant", "stopReason": "error", "errorMessage": _OVERLOADED}},
        {"type": "message_end", "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "已完成"}]}},
        {"type": "agent_settled"},
    ])

    assert db.get(WorkItem, item_id).status == "review"
    assert db.get(ExecutionRun, run_id).status == "success"
    assert db.query(TaskEvent).filter_by(work_item_id=item_id, kind="gateway_failed").count() == 0


def test_restart_pi_in_new_session_queues_fresh_context(tmp_path, monkeypatch):
    from services import pi_workbench_service

    factory = make_session_factory()
    db = factory()
    project = Project(name="Fresh Session Demo", repo_path=str(tmp_path))
    item = WorkItem(id="item-fresh-session", project_id=1, title="新会话", status="review", session_id="old-session", next_prompt="保留此前的字段选择要求")
    run = ExecutionRun(id="run-fresh-session", work_item_id=item.id, session_id=item.session_id, prompt="do it")
    review = Review(id="review-fresh-session", work_item_id=item.id, run_id=run.id, status="pending", summary="连接失败")
    db.add_all([project, item, run, review])
    db.commit()
    item_id = item.id
    review_id = review.id
    db.close()
    monkeypatch.setattr(pi_workbench_service, "SessionLocal", factory)

    pi_workbench_service.restart_pi_in_new_session(item_id)

    db = factory()
    recovered = db.get(WorkItem, item_id)
    updated_review = db.get(Review, review_id)
    assert recovered.status == "queued"
    assert recovered.session_id != "old-session"
    assert updated_review.status == "superseded"
    assert "全新 session" in recovered.next_prompt
    assert "保留此前的字段选择要求" in recovered.next_prompt
    assert "网关连接失败或上下文污染" not in recovered.next_prompt


def test_work_item_starts_pi_without_codex_before_escalation(tmp_path, monkeypatch):
    from services import pi_workbench_service

    factory = make_session_factory()
    db = factory()
    project = Project(name="Scout Handoff", repo_path=str(tmp_path))
    db.add(project)
    db.commit()
    item = WorkItem(id="item-scout", project_id=project.id, title="定位接口", status="queued")
    db.add(item)
    db.commit()
    db.close()

    class Runtime:
        instances = []

        def __init__(self, item_id, run_id, project, session_id, prompt):
            self.item_id = item_id
            self.run_id = run_id
            self.prompt = prompt
            self.instances.append(self)

        def start(self):
            pass

    monkeypatch.setattr(pi_workbench_service, "SessionLocal", factory)
    monkeypatch.setattr(pi_workbench_service, "PiRuntime", Runtime)
    try:
        pi_workbench_service.start_work_item("item-scout")
    finally:
        pi_workbench_service._remove_runtime("item-scout")

    db = factory()
    assert Runtime.instances and "Codex 协助诊断结论" not in Runtime.instances[0].prompt
    assert "【任务上下文】" in Runtime.instances[0].prompt
    assert "knowledge_adopt" not in Runtime.instances[0].prompt
    assert db.query(TaskEvent).filter_by(work_item_id="item-scout", kind="acceptance_matrix_ready").count() == 1
    assert db.query(TaskEvent).filter_by(work_item_id="item-scout", kind="knowledge_recall").count() == 0


@pytest.mark.parametrize("previous_session", ["same-session", "old-session", None])
def test_review_continuation_prompt_reuses_only_current_session(tmp_path, monkeypatch, previous_session):
    from services import pi_workbench_service

    factory = make_session_factory()
    db = factory()
    project = Project(name="Review Continuation", repo_path=str(tmp_path))
    item = WorkItem(
        id="item-continuation", project_id=1, title="继续修复", status="queued",
        session_id="same-session", description="原始需求全文", mode="delivery",
        next_prompt="补齐平台触发入口\n\n只读诊断：复用参数视图",
    )
    db.add_all([project, item])
    db.flush()
    if previous_session:
        db.add(ExecutionRun(
            id="previous-run", work_item_id=item.id, session_id=previous_session,
            prompt="初始任务", status="success",
        ))
    db.commit()
    db.close()
    started = []
    monkeypatch.setattr(pi_workbench_service, "SessionLocal", factory)
    monkeypatch.setattr(pi_workbench_service.PiRuntime, "start", lambda runtime: started.append(runtime))
    try:
        pi_workbench_service.start_work_item("item-continuation")
    finally:
        pi_workbench_service._remove_runtime("item-continuation")

    runtime = started[0]
    assert runtime.session_id == "same-session"
    assert "补齐平台触发入口" in runtime.prompt
    assert "只读诊断：复用参数视图" in runtime.prompt
    if previous_session == "same-session":
        assert "新会话交接" not in runtime.prompt
        assert "继续当前任务" in runtime.prompt
        assert "原始需求全文" not in runtime.prompt
        assert "跨层验收矩阵（启动前已生成" not in runtime.prompt
        assert "执行要求：" not in runtime.prompt
        assert "本会话工作台规则已更新" in runtime.prompt
    else:
        assert "原始需求全文" in runtime.prompt
        assert "【原始需求】" in runtime.prompt
        assert ("新会话交接" in runtime.prompt) is (previous_session == "old-session")
    db = factory()
    run = db.get(ExecutionRun, runtime.run_id)
    assert run.prompt == runtime.prompt
    assert db.get(WorkItem, "item-continuation").session_id == "same-session"
    db.close()


def test_fresh_session_handoff_is_bounded_without_truncating_original_requirements(tmp_path):
    from services.pi_workbench_service import _execution_prompt, _fresh_session_handoff
    from services.task_result_service import TaskResult

    db = make_db()
    project = create_project(db, ProjectCreate(name="Bounded Handoff", repo_path=str(tmp_path)))
    original = "原始需求不能截断" * 1000
    item = WorkItem(id="bounded-handoff", project_id=project.id, title="继承经验", description=original, session_id="fresh", next_prompt="最新反馈不能丢失")
    db.add_all([item, ExecutionRun(id="old-run", work_item_id=item.id, session_id="old", prompt="old dialogue", status="interrupted", error="连接中断，写入结果尚未确认")])
    result = TaskResult(
        work_item_id=item.id,
        requirements=[{"id": "R1", "requirement": original}],
        failure_evidence=[{"symptom": f"第{i}次失败", "observed": "实测现象" * 500, "source": f"evidence/failure-{i}.json", "hypothesis": "未证实猜测" * 500, "decision": "不重复此前失败方案" * 500} for i in range(20)],
        report={"change": "已做改动" * 1000, "verification": "局部验证" * 1000, "todo": "待完成" * 1000},
    ).model_dump()
    add_event(db, item.id, "task_result", "已有记录", {**result, "run_id": "old-run"})
    db.commit()

    handoff = _fresh_session_handoff(db, item, project)
    prompt, _ = _execution_prompt(db, item, project, None)

    assert len(handoff) <= 4800
    assert original in prompt
    assert "最新反馈不能丢失" in prompt
    assert "failure-19.json" in handoff
    assert "failure-0.json" not in handoff
    assert "连接中断，写入结果尚未确认" in handoff
    assert "/api/workbench/items/bounded-handoff/review/context" in handoff
    assert "不代表本轮已完成或验证通过" in handoff


def test_requeued_review_does_not_reuse_static_knowledge_recall(tmp_path, monkeypatch):
    from services import pi_workbench_service

    factory = make_session_factory()
    db = factory()
    project = Project(name="Recall Reuse", repo_path=str(tmp_path))
    item = WorkItem(id="item-recall-reuse", project_id=1, title="继续修复", status="queued", session_id="same-session", next_prompt="保持原方案")
    db.add_all([project, item])
    db.flush()
    db.commit()
    db.close()

    class Runtime:
        def __init__(self, item_id, run_id, project, session_id, prompt):
            self.prompt = prompt

        def start(self):
            pass

    monkeypatch.setattr(pi_workbench_service, "SessionLocal", factory)
    monkeypatch.setattr(pi_workbench_service, "PiRuntime", Runtime)
    try:
        pi_workbench_service.start_work_item("item-recall-reuse")
    finally:
        pi_workbench_service._remove_runtime("item-recall-reuse")

    db = factory()
    assert db.query(TaskEvent).filter_by(work_item_id="item-recall-reuse", kind="knowledge_recall").count() == 0



def test_investigation_completion_skips_manual_review(tmp_path, monkeypatch):
    from services import pi_workbench_service

    factory = make_session_factory()
    db = factory()
    project = Project(name="Investigate Complete", repo_path=str(tmp_path))
    db.add(project)
    db.commit()
    item = WorkItem(id="item-investigate", project_id=project.id, title="定位接口", status="running", mode="investigate")
    run = ExecutionRun(id="run-investigate", work_item_id=item.id, session_id="session-investigate", prompt="inspect")
    db.add_all([item, run])
    db.commit()
    item_id = item.id
    run_id = run.id
    session_id = run.session_id
    runtime_project = Project(id=project.id, name="Investigate Complete", repo_path=str(tmp_path))
    db.close()

    runtime = pi_workbench_service.PiRuntime(item_id, run_id, runtime_project, session_id, "inspect", "investigate")
    runtime.final_text = "已定位到接口链路"
    monkeypatch.setattr(pi_workbench_service, "SessionLocal", factory)
    monkeypatch.setattr(pi_workbench_service, "_notify", lambda *args, **kwargs: None)
    with pi_workbench_service._runtime_lock:
        pi_workbench_service._runtimes[item_id] = runtime
    try:
        runtime._complete()
    finally:
        pi_workbench_service._remove_runtime(item_id)

    refreshed = factory().get(WorkItem, item_id)
    assert refreshed.status == "done"
    assert refreshed.result_summary == "已定位到接口链路"
    assert factory().query(Review).filter_by(work_item_id=item_id).count() == 0
    assert factory().query(TaskEvent).filter_by(work_item_id=item_id, kind="acceptance_matrix_backfilled").count() == 1



def test_investigation_upgrade_creates_change_package_and_baseline(tmp_path, monkeypatch):
    from services import pi_workbench_service

    factory = make_session_factory()
    db = factory()
    project = Project(name="Upgrade Mode", repo_path=str(tmp_path))
    db.add(project)
    db.commit()
    item = WorkItem(id="item-upgrade", project_id=project.id, title="调整字段", status="running", mode="investigate")
    db.add(item)
    db.commit()
    item_id = item.id
    runtime_project = Project(id=project.id, name="Upgrade Mode", repo_path=str(tmp_path))
    db.close()

    runtime = pi_workbench_service.PiRuntime(item_id, "run-upgrade", runtime_project, "session-upgrade", "inspect", "investigate")
    monkeypatch.setattr(pi_workbench_service, "SessionLocal", factory)
    runtime._upgrade_to_change_mode()

    refreshed = factory().get(WorkItem, item_id)
    package = Path(refreshed.work_package_path)
    assert refreshed.mode == "change"
    assert runtime.work_mode == "change"
    assert package.is_dir() and (package / "evidence").is_dir()
    assert factory().query(TaskEvent).filter_by(work_item_id=item_id, kind="review_baseline").count() == 1


def test_pi_completion_waits_for_work_package_strays_to_be_cleaned(tmp_path, monkeypatch, isolated_workbench_notifications):
    from services import pi_workbench_service

    factory = make_session_factory()
    db = factory()
    project = Project(name="Package Gate", repo_path=str(tmp_path))
    db.add(project)
    db.commit()
    item = WorkItem(id="item-package-gate", project_id=project.id, title="整理工作包", external_id=217342, status="running", mode="delivery")
    run = ExecutionRun(id="run-package-gate", work_item_id=item.id, session_id="session-package-gate", prompt="do it")
    db.add_all([item, run])
    db.commit()
    item_id = item.id
    run_id = run.id
    session_id = item.session_id
    db.close()
    work = tmp_path / "work"
    work.mkdir()
    stray = work / "217342-precheck.json"
    stray.write_text("{}", encoding="utf-8")
    runtime_project = Project(id=1, name="Package Gate", repo_path=str(tmp_path))
    runtime = pi_workbench_service.PiRuntime(item_id, run_id, runtime_project, session_id, "do it")
    sent = []
    runtime.send = lambda payload: sent.append(payload)
    monkeypatch.setattr(pi_workbench_service, "SessionLocal", factory)
    with pi_workbench_service._runtime_lock:
        pi_workbench_service._runtimes[item_id] = runtime
    try:
        runtime._complete()
        first = factory()
        assert first.get(WorkItem, item_id).status == "running"
        assert first.query(Review).filter_by(work_item_id=item_id).count() == 0
        assert "217342-precheck.json" in sent[0]["message"]
        assert runtime.settled is False

        stray.unlink()
        runtime.final_text = "整理完成"
        runtime._complete()
        second = factory()
        assert second.get(WorkItem, item_id).status == "review"
        assert second.query(Review).filter_by(work_item_id=item_id).count() == 1
        assert second.query(TaskEvent).filter_by(work_item_id=item_id, kind="acceptance_matrix_backfilled").count() == 1
        assert runtime.settled is True
        isolated_workbench_notifications.assert_called_once_with("任务《整理工作包》已完成执行，等待复核", telegram=True)
    finally:
        pi_workbench_service._remove_runtime(item_id)


@pytest.mark.parametrize("send_fails", [False, True])
def test_parallel_diagnosis_is_delivered_to_running_pi(tmp_path, monkeypatch, send_fails):
    from services.codex_scout_service import CodexEscalationResult
    from services import pi_workbench_service

    factory = make_session_factory()
    db = factory()
    project = Project(name="Escalation Handoff", repo_path=str(tmp_path))
    item = WorkItem(id="item-escalation", project_id=1, title="诊断任务", status="running", session_id="diagnosis-session", next_prompt="首次复核反馈")
    db.add_all([project, item])
    db.commit()
    item_id = item.id
    db.close()
    runtime = pi_workbench_service.PiRuntime(item_id, "diagnosis-run", project, item.session_id, "原任务")
    runtime.process = Mock()
    runtime.process.poll.return_value = 1 if send_fails else None
    runtime.process.stdin = io.StringIO()

    monkeypatch.setattr(pi_workbench_service, "SessionLocal", factory)
    monkeypatch.setattr(pi_workbench_service, "_runtimes", {item_id: runtime})
    monkeypatch.setattr(pi_workbench_service.threading, "Timer", Mock())
    monkeypatch.setattr(
        pi_workbench_service,
        "run_codex_escalation_diagnosis",
        lambda item, project, context: CodexEscalationResult(summary="建议先复现接口返回值", artifact_path=tmp_path / "diagnosis.md"),
    )

    pi_workbench_service._run_codex_escalation(item_id)

    db = factory()
    recovered = db.get(WorkItem, item_id)
    assert recovered.status == "running"
    sent = [json.loads(line) for line in runtime.process.stdin.getvalue().splitlines()]
    if not send_fails:
        assert "建议先复现接口返回值" in sent[0]["message"]
        assert sent[0]["streamingBehavior"] == "steer"
    assert db.query(TaskEvent).filter_by(work_item_id=item_id, kind="codex_escalation_ready").count() == 1
    assert db.query(TaskEvent).filter_by(work_item_id=item_id, kind="codex_escalation_delivered").count() == 0
    if not send_fails:
        runtime._handle_event({"type": "response", "id": sent[0]["id"], "success": True, "data": {"disposition": "queued"}})
        assert db.query(TaskEvent).filter_by(work_item_id=item_id, kind="codex_escalation_accepted").count() == 1
        assert db.query(TaskEvent).filter_by(work_item_id=item_id, kind="codex_escalation_delivered").count() == 0
        runtime._handle_event({"type": "message_start", "message": {"role": "user", "content": [{"type": "text", "text": sent[0]["message"]}]}})
        assert db.query(TaskEvent).filter_by(work_item_id=item_id, kind="codex_escalation_delivered").count() == 1
    project = db.get(Project, recovered.project_id)
    prompt, pending = pi_workbench_service._execution_prompt(db, recovered, project, None)
    assert ("建议先复现接口返回值" in prompt) == send_fails
    assert (pending is not None) == send_fails
    recovered.session_id = "new-diagnosis-session"
    prompt, pending = pi_workbench_service._execution_prompt(db, recovered, project, None)
    assert "建议先复现接口返回值" in prompt
    assert pending is not None


@pytest.mark.parametrize("start_fails", [False, True])
def test_queued_diagnosis_marked_only_after_runtime_start(tmp_path, monkeypatch, start_fails):
    from services import pi_workbench_service
    from services.workbench_service import pending_review_diagnosis

    factory = make_session_factory()
    db = factory()
    project = Project(name="Queued Diagnosis", repo_path=str(tmp_path))
    item = WorkItem(id="queued-diagnosis", project_id=1, title="继续修复", status="queued", session_id="queued-session", next_prompt="修复入口")
    db.add_all([project, item])
    db.flush()
    db.add(ExecutionRun(id="prior-diagnosis-run", work_item_id=item.id, session_id=item.session_id, prompt="原任务", status="success"))
    add_event(db, item.id, "codex_escalation_ready", "诊断完成", {"summary": "参数视图结论"})
    db.commit()
    monkeypatch.setattr(pi_workbench_service, "SessionLocal", factory)
    started = []
    monkeypatch.setattr(pi_workbench_service.threading, "Timer", Mock())

    def start(runtime):
        if start_fails:
            raise RuntimeError("启动失败")
        runtime.process = Mock()
        runtime.process.poll.return_value = None
        runtime.process.stdin = io.StringIO()
        runtime.send({"id": "task-prompt", "type": "prompt", "message": runtime.prompt})
        started.append(runtime)

    monkeypatch.setattr(pi_workbench_service.PiRuntime, "start", start)
    try:
        pi_workbench_service.start_work_item(item.id)
    finally:
        pi_workbench_service._remove_runtime(item.id)
    db.expire_all()
    assert pending_review_diagnosis(db, item) is not None
    if not start_fails:
        runtime = started[0]
        assert runtime.prompt.count("参数视图结论") == 1
        runtime._handle_event({"type": "response", "id": "task-prompt", "success": True, "data": {"disposition": "started"}})
        assert pending_review_diagnosis(db, item) is not None
        runtime._handle_event({"type": "message_start", "message": {"role": "user", "content": runtime.prompt}})
        assert pending_review_diagnosis(db, item) is None
        item.status = "review"
        latest_run = db.query(ExecutionRun).filter(ExecutionRun.id != "prior-diagnosis-run").one()
        db.add(Review(id="queued-diagnosis-review", work_item_id=item.id, run_id=latest_run.id, status="pending"))
        db.commit()
        reject_review(db, item, ReviewReject(feedback="再次修复"))
        prompt, pending = pi_workbench_service._execution_prompt(db, item, project, None)
        assert "再次修复" in prompt
        assert item.session_id == runtime.session_id
        assert "参数视图结论" not in prompt
        assert pending is None


def test_failed_retry_preserves_session_and_only_latest_failure(tmp_path, monkeypatch):
    from services import pi_workbench_service

    factory = make_session_factory()
    db = factory()
    project = Project(name="Retry", repo_path=str(tmp_path))
    item = WorkItem(id="failed-retry", project_id=1, title="修复", description="需求全文", status="failed", session_id="retry-session", error="第一次失败")
    db.add_all([project, item])
    db.flush()
    db.add(ExecutionRun(id="failed-run", work_item_id=item.id, session_id=item.session_id, prompt="初始任务", status="failed"))
    db.commit()
    monkeypatch.setattr(pi_workbench_service, "SessionLocal", factory)
    pi_workbench_service.retry_failed_item(item.id)
    db.expire_all()
    assert item.session_id == "retry-session"
    prompt, _ = pi_workbench_service._execution_prompt(db, item, project, None)
    assert "第一次失败" in prompt
    assert "需求全文" not in prompt
    item.status = "failed"
    item.error = "第二次失败"
    db.commit()
    pi_workbench_service.retry_failed_item(item.id)
    db.expire_all()
    prompt, _ = pi_workbench_service._execution_prompt(db, item, project, None)
    assert "第一次失败" not in prompt
    assert "第二次失败" in prompt


def test_stored_diagnosis_is_added_after_next_review_rejection(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from services.codex_scout_service import CodexEscalationResult
    from services import pi_workbench_service

    factory = make_session_factory()
    db = factory()
    project = Project(name="Stored Diagnosis", repo_path=str(tmp_path))
    item = WorkItem(id="item-stored-diagnosis", project_id=1, title="诊断备用", status="review")
    review = Review(id="review-stored", work_item_id=item.id, run_id="run-stored", status="pending", summary="Pi 已完成")
    db.add_all([project, item, review])
    add_event(db, item.id, "codex_escalation_started", "首次驳回已启动诊断")
    db.commit()
    item_id = item.id
    db.close()
    monkeypatch.setattr(pi_workbench_service, "SessionLocal", factory)
    monkeypatch.setattr(
        pi_workbench_service,
        "run_codex_escalation_diagnosis",
        lambda item, project, context: CodexEscalationResult(summary="先核对字段映射", artifact_path=tmp_path / "diagnosis.md"),
    )

    pi_workbench_service._run_codex_escalation(item_id)

    db = factory()
    stored = db.get(WorkItem, item_id)
    assert stored.status == "review"
    assert db.query(TaskEvent).filter_by(work_item_id=item_id, kind="codex_escalation_stored").count() == 1
    monkeypatch.setattr(
        "services.workbench_service.get_settings",
        lambda: SimpleNamespace(workbench=SimpleNamespace(codex_escalation_enabled=True, codex_escalation_rejection_threshold=1)),
    )

    needs_codex = reject_review(db, stored, ReviewReject(feedback="仍未通过"))

    assert needs_codex is False
    assert stored.status == "queued"
    assert "仍未通过" in stored.next_prompt
    assert "先核对字段映射" not in stored.next_prompt
    prompt, diagnosis = pi_workbench_service._execution_prompt(db, stored, db.get(Project, stored.project_id), None)
    assert "先核对字段映射" in prompt
    assert diagnosis is not None


def test_redmine_review_approval_resolves_issue(tmp_path, monkeypatch):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Resolve Demo", repo_path=str(tmp_path)))
    item = WorkItem(
        id="item-redmine",
        project_id=project.id,
        title="Redmine 任务",
        source_type="redmine",
        external_id=456,
        status="review",
        result_summary="修复完成",
    )
    run = ExecutionRun(id="run-redmine", work_item_id=item.id, session_id="session-redmine", prompt="do it", status="success")
    review = Review(id="review-redmine", work_item_id=item.id, run_id=run.id, summary="修复完成")
    db.add_all([item, run, review])
    db.commit()
    called = {}
    monkeypatch.setattr(
        "services.workbench_service.resolve_issue",
        lambda issue_id, notes, hours: called.update(issue_id=issue_id, notes=notes, hours=hours),
    )

    approve_review(db, item, ReviewApprove(resolution_notes="已补充校验并验证", hours=1.5))

    assert item.status == "done"
    assert called == {"issue_id": 456, "notes": "已补充校验并验证", "hours": 1.5}


def test_review_approval_does_not_block_pending_business_verification(tmp_path):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Soft Runtime", repo_path=str(tmp_path)))
    item = WorkItem(id="item-soft-runtime", project_id=project.id, title="开发环境验证", status="review", mode="change", description="修复开发环境入口")
    run = ExecutionRun(id="run-soft-runtime", work_item_id=item.id, session_id="session-soft-runtime", prompt="do it", status="success")
    review = Review(id="review-soft-runtime", work_item_id=item.id, run_id=run.id, status="pending", summary="实现完成，待业务验证")
    db.add_all([item, run, review])
    db.flush()
    ensure_work_package(db, item, project)
    add_event(db, item.id, "reviewer_completed", "独立复核已完成", {
        "standards_status": "pass",
        "spec_status": "pass",
        "runtime_status": "pending",
        "blockers": "none",
    })
    db.commit()

    approve_review(db, item, ReviewApprove(resolution_notes="实现完成，开发环境业务验证待执行"))

    assert item.status == "done"
    event = db.query(TaskEvent).filter_by(work_item_id=item.id, kind="completed").one()
    payload = json.loads(event.payload)
    assert payload["business_verification"] == "pending"
    assert payload["business_verification_soft"] is True
    assert payload["completion_status"] == "completed"
    assert payload["reviewer"] == {
        "execution_status": "completed",
        "approval_status": "approved",
        "standards_status": "pass",
        "spec_status": "pass",
        "runtime_status": "pending",
        "blockers": "none",
    }
    assert payload["business_verification_detail"] == {"status": "pending", "method": "none", "evidence": ""}
    assert payload["task_result_issues"] == ["R1 缺少需求入口、实际对象或改动结论"]
    assert payload["soft_warnings"]


def test_redmine_review_approval_allows_omitting_hours(tmp_path, monkeypatch):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Resolve Demo", repo_path=str(tmp_path)))
    item = WorkItem(id="item-no-hours", project_id=project.id, title="Redmine 任务", external_id=456, status="review")
    run = ExecutionRun(id="run-no-hours", work_item_id=item.id, session_id="session-no-hours", prompt="do it", status="success")
    review = Review(id="review-no-hours", work_item_id=item.id, run_id=run.id, summary="修复完成")
    db.add_all([item, run, review])
    db.commit()
    called = {}
    monkeypatch.setattr(
        "services.workbench_service.resolve_issue",
        lambda issue_id, notes, hours: called.update(issue_id=issue_id, hours=hours),
    )

    approve_review(db, item, ReviewApprove(resolution_notes="验证通过"))

    assert item.status == "done"
    assert called == {"issue_id": 456, "hours": None}


def test_redmine_review_approval_uses_concise_default_notes(tmp_path, monkeypatch):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Concise Notes", repo_path=str(tmp_path)))
    item = WorkItem(
        id="item-concise",
        project_id=project.id,
        title="修复表单校验",
        external_id=456,
        status="review",
        result_summary="这是一段很长的 Agent 完成报告，不应该默认回填到 Redmine。",
    )
    run = ExecutionRun(id="run-concise", work_item_id=item.id, session_id="session-concise", prompt="do it", status="success")
    review = Review(id="review-concise", work_item_id=item.id, run_id=run.id, summary=item.result_summary)
    db.add_all([item, run, review])
    db.commit()
    called = {}
    monkeypatch.setattr(
        "services.workbench_service.resolve_issue",
        lambda issue_id, notes, hours: called.update(issue_id=issue_id, notes=notes, hours=hours),
    )

    approve_review(db, item, ReviewApprove())

    assert called["notes"] == "已完成并验证：修复表单校验"
    assert "Agent 完成报告" not in called["notes"]


def test_redmine_review_approval_can_leave_issue_open(tmp_path, monkeypatch):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Framework Handoff", repo_path=str(tmp_path)))
    item = WorkItem(id="item-handoff", project_id=project.id, title="等待框架组处理", external_id=456, status="review")
    run = ExecutionRun(id="run-handoff", work_item_id=item.id, session_id="session-handoff", prompt="do it", status="success")
    review = Review(id="review-handoff", work_item_id=item.id, run_id=run.id, summary="当前任务已完成")
    db.add_all([item, run, review])
    db.commit()
    calls = []
    monkeypatch.setattr("services.workbench_service.resolve_issue", lambda *args: calls.append(args))

    approve_review(
        db,
        item,
        ReviewApprove(resolution_notes="当前处理已完成，后续由框架组跟进", hours=1.0, resolve_redmine=False),
    )

    assert item.status == "done"
    assert review.status == "approved"
    assert review.hours is None
    assert calls == []
    event = db.query(TaskEvent).filter_by(work_item_id=item.id, kind="completed").one()
    assert "Redmine 保持原状态" in event.message


def test_review_approval_delegates_git_and_preserves_unrelated_staging(tmp_path, monkeypatch):
    from services import pi_workbench_service
    from services.workbench_service import finish_git_delivery

    repo = tmp_path / "repo"
    remote = tmp_path / "remote.git"
    repo.mkdir()
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Workbench Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "workbench@example.test"], cwd=repo, check=True)
    subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=repo, check=True)
    (repo / "README.md").write_text("before\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=repo, check=True, capture_output=True)

    factory = make_session_factory()
    db = factory()
    project = create_project(db, ProjectCreate(name="Git Push", repo_path=str(repo)))
    item = WorkItem(id="item-git", project_id=project.id, title="修复制单按钮", external_id=217342, status="review")
    run = ExecutionRun(id="run-git", work_item_id=item.id, session_id="session-git", prompt="do it", status="success")
    review = Review(id="review-git", work_item_id=item.id, run_id=run.id, summary="修复完成")
    db.add_all([item, run, review])
    db.flush()
    add_event(db, item.id, "review_baseline", "已记录基线", {"repositories": [{"path": ".", "status": ""}]})
    db.commit()
    (repo / "README.md").write_text("after\n", encoding="utf-8")
    (repo / "unrelated.txt").write_text("existing staged content\n", encoding="utf-8")
    subprocess.run(["git", "add", "unrelated.txt"], cwd=repo, check=True)
    original_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
    resolved = []
    monkeypatch.setattr("services.workbench_service.resolve_issue", lambda *args: resolved.append(args))

    approve_review(
        db,
        item,
        ReviewApprove(resolve_redmine=True, commit_and_push=True, hours=1.5),
    )
    assert item.status == "queued"
    assert review.status == "publishing"
    assert resolved == []
    assert subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip() == original_head
    assert "#217342 修复制单按钮" in item.next_prompt
    assert "git commit --only" in item.next_prompt
    assert "测试文件默认不提交" in item.next_prompt
    assert "不提交、不推送、不合并" not in item.next_prompt

    started = []
    monkeypatch.setattr(pi_workbench_service, "SessionLocal", factory)
    monkeypatch.setattr(pi_workbench_service.PiRuntime, "start", lambda runtime: started.append(runtime))
    monkeypatch.setattr(pi_workbench_service, "_notify", lambda *args, **kwargs: None)
    monkeypatch.setattr(pi_workbench_service, "capture_knowledge", lambda *args: None)
    pi_workbench_service.start_work_item(item.id)
    runtime = started[0]
    assert runtime.prompt == item.next_prompt
    assert runtime.review_baseline is None
    assert db.query(TaskEvent).filter_by(work_item_id=item.id, kind="review_baseline").count() == 1
    subprocess.run(["git", "commit", "--only", "-m", "#217342 修复制单按钮", "--", "README.md"], cwd=repo, check=True, capture_output=True)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
    report = 'GIT_DELIVERY_RESULT=' + json.dumps({"repositories": [{"path": ".", "commit": head}]})
    db.expire_all()
    try:
        finish_git_delivery(db, item, project, report)
        assert False, "must not finish before push"
    except ValueError as exc:
        assert "远端尚未包含" in str(exc)
    assert resolved == []
    subprocess.run(["git", "push"], cwd=repo, check=True, capture_output=True)
    runtime.final_text = report
    try:
        runtime._complete()
    finally:
        pi_workbench_service._remove_runtime(item.id, runtime)
    db.expire_all()
    assert resolved == [(217342, "已完成并验证：修复制单按钮", 1.5)]
    assert review.status == "approved"
    assert db.query(Review).filter_by(work_item_id=item.id).count() == 1
    assert subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip() == "unrelated.txt"
    assert subprocess.run(["git", "show", "--pretty=", "--name-only", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip() == "README.md"

    message = subprocess.run(
        ["git", "log", "-1", "--pretty=%s"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    local_head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    remote_head = subprocess.run(
        ["git", "rev-parse", "refs/heads/main"], cwd=remote, check=True, capture_output=True, text=True
    ).stdout.strip()
    assert message == "#217342 修复制单按钮"
    assert local_head == remote_head
    assert item.status == "done"
    assert db.query(TaskEvent).filter_by(work_item_id=item.id, kind="git_push_completed").count() == 1


@pytest.mark.parametrize("path", [
    "tests/test_service.py",
    "src/__tests__/button.spec.ts",
    "src/OrderTest.java",
])
def test_git_delivery_rejects_test_files_in_agent_commit(tmp_path, path):
    from services.workbench_service import _is_test_file_path

    assert _is_test_file_path(path) is True
    assert _is_test_file_path("src/OrderService.java") is False


def test_review_approval_queues_agent_when_baseline_was_dirty(tmp_path):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Dirty Baseline", repo_path=str(tmp_path)))
    item = WorkItem(id="item-dirty", project_id=project.id, title="修复任务", status="review")
    run = ExecutionRun(id="run-dirty", work_item_id=item.id, session_id="session-dirty", prompt="do it", status="success")
    review = Review(id="review-dirty", work_item_id=item.id, run_id=run.id, summary="修复完成")
    db.add_all([item, run, review])
    db.flush()
    add_event(db, item.id, "review_baseline", "已记录基线", {"repositories": [{"path": ".", "status": " M existing.py"}]})
    db.commit()

    approve_review(db, item, ReviewApprove(resolve_redmine=False, commit_and_push=True))

    assert item.status == "queued"
    assert review.status == "publishing"
    assert " M existing.py" in item.next_prompt
    assert "保留无关文件的工作区和暂存状态" in item.next_prompt


def test_git_delivery_failure_and_new_session_keep_authorized_prompt(tmp_path, monkeypatch):
    from services import pi_workbench_service

    factory = make_session_factory()
    db = factory()
    project = create_project(db, ProjectCreate(name="Git Retry", repo_path=str(tmp_path)))
    item = WorkItem(id="item-git-retry", project_id=project.id, title="提交重试", status="review", mode="change", session_id="session-git-retry", result_summary="原开发报告全文")
    run = ExecutionRun(id="run-git-retry", work_item_id=item.id, session_id="session-git-retry", prompt="develop", status="success")
    review = Review(id="review-git-retry", work_item_id=item.id, run_id=run.id, summary="原开发报告")
    db.add_all([item, run, review])
    db.flush()
    add_event(db, item.id, "review_baseline", "已有暂存文件", {"repositories": [{"path": ".", "status": "A  existing.py"}]})
    db.commit()
    approve_review(db, item, ReviewApprove(resolve_redmine=False, commit_and_push=True))
    authorized_prompt = item.next_prompt
    started = []
    monkeypatch.setattr(pi_workbench_service, "SessionLocal", factory)
    monkeypatch.setattr(pi_workbench_service.PiRuntime, "start", lambda runtime: started.append(runtime))
    monkeypatch.setattr(pi_workbench_service, "_notify", lambda *args, **kwargs: None)
    pi_workbench_service.start_work_item(item.id)
    runtime = started[-1]
    assert "原开发报告全文" not in runtime.prompt
    assert "不提交、不推送”限制在本轮被用户授权覆盖" in runtime.prompt
    runtime.final_text = "推送失败，未完成"
    try:
        runtime._complete()
    finally:
        pi_workbench_service._remove_runtime(item.id, runtime)
    db.expire_all()
    assert item.status == "failed"
    assert review.status == "publishing"
    assert db.query(TaskEvent).filter_by(work_item_id=item.id, kind="completed").count() == 0
    assert db.query(Review).filter_by(work_item_id=item.id).count() == 1

    pi_workbench_service.retry_failed_item(item.id)
    pi_workbench_service.start_work_item(item.id)
    runtime = started[-1]
    try:
        assert "原开发报告全文" not in runtime.prompt
        assert "上轮失败原因：" in runtime.prompt
        assert "避免重复提交" in runtime.prompt
        assert "A  existing.py" in runtime.prompt
        assert "GIT_DELIVERY_RESULT=" in runtime.prompt
        runtime._fail("gateway connection error")
    finally:
        pi_workbench_service._remove_runtime(item.id, runtime)
    db.expire_all()
    assert item.status == "failed"
    assert review.status == "publishing"
    assert db.query(Review).filter_by(work_item_id=item.id).count() == 1

    pi_workbench_service.restart_pi_in_new_session(item.id)
    pi_workbench_service.start_work_item(item.id)
    runtime = started[-1]
    try:
        assert runtime.prompt.startswith(authorized_prompt)
        assert runtime.review_baseline is None
    finally:
        pi_workbench_service._remove_runtime(item.id, runtime)


def test_review_approval_refuses_auto_commit_when_other_project_task_overlapped(tmp_path):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Overlapping Runs", repo_path=str(tmp_path)))
    started = datetime.now(timezone.utc) - timedelta(minutes=5)
    item = WorkItem(id="item-current", project_id=project.id, title="当前任务", status="review")
    other = WorkItem(id="item-other", project_id=project.id, title="其他任务", status="done")
    current_run = ExecutionRun(id="run-current", work_item_id=item.id, session_id="current", prompt="do it", status="success", started_at=started, ended_at=started + timedelta(minutes=2))
    other_run = ExecutionRun(id="run-other", work_item_id=other.id, session_id="other", prompt="do it", status="success", started_at=started + timedelta(minutes=1), ended_at=started + timedelta(minutes=3))
    review = Review(id="review-current", work_item_id=item.id, run_id=current_run.id, summary="修复完成")
    db.add_all([item, other, current_run, other_run, review])
    db.flush()
    add_event(db, item.id, "review_baseline", "已记录基线", {"repositories": [{"path": ".", "status": ""}]})
    db.commit()

    try:
        approve_review(db, item, ReviewApprove(resolve_redmine=False, commit_and_push=True))
        assert False, "expected overlapping run rejection"
    except ValueError as exc:
        assert "同项目还有其他任务运行" in str(exc)


def test_running_work_item_supplement_is_sent_to_online_pi(tmp_path, monkeypatch):
    from services import pi_workbench_service

    factory = make_session_factory()
    db = factory()
    project = Project(name="Supplement Online", repo_path=str(tmp_path))
    item = WorkItem(id="item-supplement-online", project_id=1, title="在线任务", status="running")
    db.add_all([project, item])
    db.commit()
    sent = []

    class Runtime:
        def send(self, payload):
            sent.append(payload)

    monkeypatch.setattr(pi_workbench_service, "SessionLocal", factory)
    monkeypatch.setattr(pi_workbench_service, "_runtimes", {item.id: Runtime()})

    pi_workbench_service.send_work_item_supplement(item.id, "补充进口场景")

    assert "补充进口场景" in sent[0]["message"]
    assert db.query(TaskEvent).filter_by(work_item_id=item.id, kind="supplement_sent").count() == 1


def test_running_work_item_supplement_is_queued_when_pi_offline(tmp_path, monkeypatch):
    from services import pi_workbench_service

    factory = make_session_factory()
    db = factory()
    project = Project(name="Supplement Offline", repo_path=str(tmp_path))
    item = WorkItem(id="item-supplement-offline", project_id=1, title="离线任务", status="running", next_prompt="之前的要求")
    db.add_all([project, item])
    db.commit()
    monkeypatch.setattr(pi_workbench_service, "SessionLocal", factory)
    monkeypatch.setattr(pi_workbench_service, "_runtimes", {})

    pi_workbench_service.send_work_item_supplement(item.id, "补充边界场景")

    refreshed = factory().get(WorkItem, item.id)
    assert "之前的要求" in refreshed.next_prompt
    assert "补充边界场景" in refreshed.next_prompt
    assert db.query(TaskEvent).filter_by(work_item_id=item.id, kind="supplement_queued").count() == 1


def test_retry_redmine_sync_does_not_requeue_pi(tmp_path, monkeypatch):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Sync Demo", repo_path=str(tmp_path)))
    item = WorkItem(id="item-sync", project_id=project.id, title="同步任务", external_id=456, status="sync_failed", result_summary="开发已完成")
    run = ExecutionRun(id="run-sync", work_item_id=item.id, session_id="session-sync", prompt="do it", status="success")
    review = Review(
        id="review-sync",
        work_item_id=item.id,
        run_id=run.id,
        status="pending",
        resolution_notes="修复说明",
        hours=1.0,
    )
    db.add_all([item, run, review])
    db.commit()
    calls = []
    monkeypatch.setattr("services.workbench_service.resolve_issue", lambda issue_id, notes, hours: calls.append((issue_id, notes, hours)))

    retry_redmine_sync(db, item)

    assert calls == [(456, "修复说明", 1.0)]
    assert item.status == "done"
    assert review.status == "approved"


def test_start_work_item_reuses_existing_running_run(tmp_path, monkeypatch):
    from services import pi_workbench_service

    factory = make_session_factory()
    db = factory()
    project = Project(name="Idempotent Start", repo_path=str(tmp_path))
    db.add(project)
    db.commit()
    item = WorkItem(id="item-idempotent", project_id=project.id, title="幂等领取", status="queued")
    item_id = item.id
    run = ExecutionRun(id="run-existing", work_item_id=item.id, session_id="session-existing", prompt="do it")
    db.add_all([item, run])
    db.commit()
    db.close()

    class UnexpectedRuntime:
        def __init__(self, *args, **kwargs):
            raise AssertionError("不应为已有运行创建新的 Pi runtime")

    monkeypatch.setattr(pi_workbench_service, "SessionLocal", factory)
    monkeypatch.setattr(pi_workbench_service, "PiRuntime", UnexpectedRuntime)
    pi_workbench_service.start_work_item(item_id)

    db = factory()
    recovered = db.get(WorkItem, item_id)
    assert recovered.status == "running"
    assert recovered.session_id == "session-existing"
    assert db.query(ExecutionRun).filter_by(work_item_id=item_id).count() == 1


def test_start_work_item_replaces_stale_runtime_after_retry(tmp_path, monkeypatch):
    from services import pi_workbench_service

    factory = make_session_factory()
    db = factory()
    project = Project(name="Stale Runtime", repo_path=str(tmp_path))
    item = WorkItem(id="item-stale-runtime", project_id=1, title="清理旧 runtime", status="queued", session_id="same-session")
    old_run = ExecutionRun(
        id="run-stale-runtime",
        work_item_id=item.id,
        session_id=item.session_id,
        prompt="旧执行",
        status="interrupted",
        error="Runner 租约已过期",
    )
    db.add_all([project, item, old_run])
    db.commit()
    item_id = item.id
    old_run_id = old_run.id
    db.close()

    class StaleRuntime:
        run_id = old_run_id

        def __init__(self):
            self.stopped = False

        def stop_for_restart(self):
            self.stopped = True

    stale = StaleRuntime()
    started = []

    class NewRuntime:
        def __init__(self, *args, **kwargs):
            self.run_id = args[1]

        def start(self):
            started.append(self)

    monkeypatch.setattr(pi_workbench_service, "SessionLocal", factory)
    monkeypatch.setattr(pi_workbench_service, "_runtimes", {item_id: stale})
    monkeypatch.setattr(pi_workbench_service, "PiRuntime", NewRuntime)

    pi_workbench_service.start_work_item(item_id)

    with factory() as db:
        refreshed = db.get(WorkItem, item_id)
        runs = db.query(ExecutionRun).filter_by(work_item_id=item_id).all()
    assert stale.stopped is True
    assert refreshed.status == "running"
    assert len(runs) == 2
    assert runs[-1].status == "running"
    assert started and started[-1].run_id == runs[-1].id


def test_pi_heartbeat_retries_sqlite_lock_without_dying(monkeypatch):
    from types import SimpleNamespace
    from sqlalchemy.exc import OperationalError
    from services import pi_workbench_service

    item = SimpleNamespace(status="running", heartbeat_at=None, lease_expires_at=None, lease_owner=None)
    run = SimpleNamespace(status="running", heartbeat_at=None, lease_expires_at=None)
    attempts = {"commit": 0, "sleep": 0}

    class LockedSession:
        def get(self, model, _key):
            return item if model is WorkItem else run

        def commit(self):
            attempts["commit"] += 1
            if attempts["commit"] < 3:
                raise OperationalError("UPDATE", {}, RuntimeError("database is locked"))

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(pi_workbench_service, "SessionLocal", LockedSession)
    monkeypatch.setattr(pi_workbench_service.time, "sleep", lambda _seconds: attempts.__setitem__("sleep", attempts["sleep"] + 1))
    runtime = pi_workbench_service.PiRuntime("item", "run", Project(repo_path="/tmp"), "session", "prompt")
    runtime.process = SimpleNamespace(poll=lambda: None)

    assert runtime._heartbeat() is True
    assert attempts == {"commit": 3, "sleep": 2}


def test_stale_runtime_failure_preserves_requeued_state(tmp_path, monkeypatch):
    from services import pi_workbench_service

    factory = make_session_factory()
    db = factory()
    project = Project(name="Stale Failure", repo_path=str(tmp_path))
    item = WorkItem(id="item-stale-failure", project_id=1, title="旧 runtime 退出", status="queued", next_prompt="继续执行")
    run = ExecutionRun(
        id="run-stale-failure",
        work_item_id=item.id,
        session_id="stale-session",
        prompt="旧执行",
        status="interrupted",
        error="Runner 租约已过期",
    )
    db.add_all([project, item, run])
    db.commit()
    item_id = item.id
    run_id = run.id
    session_id = run.session_id
    db.close()

    monkeypatch.setattr(pi_workbench_service, "SessionLocal", factory)
    runtime = pi_workbench_service.PiRuntime(item_id, run_id, project, session_id, "旧执行")
    monkeypatch.setattr(pi_workbench_service, "_runtimes", {item_id: runtime})

    runtime._fail("Pi 进程退出")

    with factory() as db:
        refreshed = db.get(WorkItem, item_id)
        stale_run = db.get(ExecutionRun, run_id)
    assert refreshed.status == "queued"
    assert refreshed.next_prompt == "继续执行"
    assert stale_run.status == "interrupted"


def test_recover_pauses_repeated_service_restart_recovery(tmp_path, monkeypatch):
    from services.workbench_scheduler import WorkbenchScheduler

    factory = make_session_factory()
    db = factory()
    project = Project(name="Recovery Guard", repo_path=str(tmp_path))
    db.add(project)
    db.commit()
    item = WorkItem(id="item-recovery-guard", project_id=project.id, title="恢复保护", status="running")
    item_id = item.id
    old_runs = [
        ExecutionRun(id=f"run-old-{index}", work_item_id=item.id, session_id=f"session-{index}", prompt="do it", status="interrupted", error="工作台服务重启")
        for index in range(2)
    ]
    current = ExecutionRun(id="run-current", work_item_id=item.id, session_id="session-current", prompt="do it")
    db.add_all([item, *old_runs, current])
    db.commit()
    db.close()

    monkeypatch.setattr("services.workbench_scheduler.SessionLocal", factory)
    WorkbenchScheduler()._recover()

    db = factory()
    recovered = db.get(WorkItem, item_id)
    assert recovered.status == "blocked"
    assert "连续恢复失败" in recovered.error
    assert db.query(TaskEvent).filter_by(work_item_id=item_id, kind="recovery_blocked").count() == 1


def test_scheduler_preserves_live_pi_lease_across_api_restart(tmp_path, monkeypatch):
    from models.workbench import now
    from services import workbench_scheduler

    factory = make_session_factory()
    monkeypatch.setattr(workbench_scheduler, "SessionLocal", factory)
    timestamp = now()
    with factory.begin() as db:
        project = Project(name="Lease Recovery", repo_path=str(tmp_path))
        db.add(project)
        db.flush()
        db.add(WorkItem(id="pi-item", project_id=project.id, title="Pi 任务", status="running",
                        lease_owner="independent-runner", lease_expires_at=timestamp + timedelta(minutes=1)))
        db.add(WorkItem(id="codex-item", project_id=project.id, title="Codex 任务", status="running",
                        executor="codex", mode="conversation"))
        db.flush()
        db.add(ExecutionRun(id="pi-run", work_item_id="pi-item", session_id="pi-session", prompt="test",
                            runner_id="independent-runner", lease_expires_at=timestamp + timedelta(minutes=1)))
        db.add(ExecutionRun(id="codex-run", work_item_id="codex-item", session_id="codex-session", prompt="test"))

    scheduler = workbench_scheduler.WorkbenchScheduler()
    scheduler._recover_expired_leases()
    with factory() as db:
        assert db.get(ExecutionRun, "codex-run").status == "running"
    scheduler._recover()
    with factory.begin() as db:
        assert db.get(WorkItem, "pi-item").status == "running"
        run = db.get(ExecutionRun, "pi-run")
        assert run.status == "running"
        run.lease_expires_at = timestamp - timedelta(seconds=1)

    scheduler._recover_expired_leases()
    with factory() as db:
        assert db.get(ExecutionRun, "pi-run").status == "interrupted"
        assert db.get(WorkItem, "pi-item").status == "failed"


def test_item_events_fold_repeated_service_recovery_runs(tmp_path):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Fold Recovery", repo_path=str(tmp_path)))
    item = WorkItem(id="item-fold-recovery", project_id=project.id, title="折叠重复记录")
    repeated_run = ExecutionRun(
        id="run-repeated",
        work_item_id=item.id,
        session_id="session-repeated",
        prompt="do it",
        status="interrupted",
        error="工作台服务重启",
    )
    normal_run = ExecutionRun(id="run-normal", work_item_id=item.id, session_id="session-normal", prompt="do it", status="success")
    db.add_all([item, repeated_run, normal_run])
    db.flush()
    add_event(db, item.id, "review_baseline", "重复运行基线", {"repositories": []})
    add_event(db, item.id, "started", "重复运行开始", {"run_id": repeated_run.id})
    add_event(db, item.id, "review_baseline", "正常运行基线", {"repositories": []})
    add_event(db, item.id, "started", "正常运行开始", {"run_id": normal_run.id})
    db.commit()

    events = item_events(db, item.id)

    assert [event["message"] for event in events if event["kind"] == "started"] == ["正常运行开始"]
    assert [event["message"] for event in events if event["kind"] == "review_baseline"] == ["正常运行基线"]
    folded = next(event for event in events if event["kind"] == "service_recovery_repeated")
    assert "1 次重复启动记录已折叠" in folded["message"]


def test_knowledge_capture_resumes_completed_pi_session(tmp_path, monkeypatch):
    factory = make_session_factory()
    db = factory()
    project = Project(name="Knowledge Demo", repo_path=str(tmp_path))
    item = WorkItem(
        id="item-knowledge",
        project_id=1,
        title="沉淀测试任务",
        description="验证任务完成后触发沉淀",
        status="done",
        session_id="session-knowledge",
        result_summary="已完成改动并通过验证",
        changed_files="src/demo.py",
    )
    review = Review(
        id="review-knowledge",
        work_item_id=item.id,
        run_id="run-knowledge",
        status="approved",
        summary="已完成",
        resolution_notes="用户验证通过",
    )
    db.add_all([project, item, review])
    db.commit()
    item_id = item.id
    db.close()
    calls = []

    class Result:
        returncode = 0
        stdout = 'KNOWLEDGE_CAPTURE_RESULT={"status":"skipped","paths":[],"reason":"无长期价值"}'
        stderr = ""

    monkeypatch.setattr("services.pi_workbench_service.SessionLocal", factory)
    monkeypatch.setattr("services.pi_workbench_service._pi_executable", lambda: "pi")
    settings = get_settings().model_copy(deep=True)
    settings.workbench.knowledge_base_path = str(tmp_path / "vault")
    monkeypatch.setattr("services.pi_workbench_service.get_settings", lambda: settings)
    monkeypatch.setattr(
        "services.pi_workbench_service.subprocess.run",
        lambda command, **kwargs: calls.append((command, kwargs)) or Result(),
    )
    from services.pi_workbench_service import capture_knowledge

    capture_knowledge(item_id)

    assert calls[0][0][:5] == ["pi", "--print", "--session-id", "session-knowledge", "--approve"]
    assert calls[0][0][-1].startswith("/沉淀")
    assert "未验证边界" in calls[0][0][-1]
    assert "关键日志" in calls[0][0][-1]
    db = factory()
    kinds = [event.kind for event in db.query(TaskEvent).filter_by(work_item_id=item_id).all()]
    assert kinds == ["knowledge_capture_started", "knowledge_capture_skipped"]


def _knowledge_capture_fixture(factory, tmp_path, suffix):
    db = factory()
    project = Project(name=f"Knowledge Exit {suffix}", repo_path=str(tmp_path))
    item = WorkItem(
        id=f"item-knowledge-{suffix}",
        project_id=1,
        title="沉淀退出码任务",
        status="done",
        session_id=f"session-knowledge-{suffix}",
        result_summary="已完成改动",
    )
    db.add_all([project, item])
    db.commit()
    item_id = item.id
    db.close()
    return item_id


def test_knowledge_capture_nonzero_exit_with_verified_material_counts_as_done(tmp_path, monkeypatch):
    factory = make_session_factory()
    item_id = _knowledge_capture_fixture(factory, tmp_path, "exit-ok")

    class Result:
        returncode = 1
        stdout = 'KNOWLEDGE_CAPTURE_RESULT={"status":"written","paths":["raw/demo/proof.md"],"reason":"已验证结论"}'
        stderr = ""

    monkeypatch.setattr("services.pi_workbench_service.SessionLocal", factory)
    monkeypatch.setattr("services.pi_workbench_service._pi_executable", lambda: "pi")
    settings = get_settings().model_copy(deep=True)
    root = tmp_path / "vault"
    settings.workbench.knowledge_base_path = str(root)
    monkeypatch.setattr("services.pi_workbench_service.get_settings", lambda: settings)

    def run(command, **kwargs):
        page = root / "raw" / "demo" / "proof.md"
        page.parent.mkdir(parents=True)
        page.write_text(f"# 实证\n来源：工作台任务 {item_id}\n## 证据\n已验证", encoding="utf-8")
        return Result()

    monkeypatch.setattr("services.pi_workbench_service.subprocess.run", run)
    from services.pi_workbench_service import capture_knowledge

    capture_knowledge(item_id)

    db = factory()
    event = db.query(TaskEvent).filter_by(work_item_id=item_id, kind="knowledge_capture_done").one()
    assert "退出码 1" in event.message
    assert "新增 1 篇" in event.message
    assert json.loads(event.payload)["paths"] == ["raw/demo/proof.md"]
    assert db.query(TaskEvent).filter_by(work_item_id=item_id, kind="knowledge_capture_failed").count() == 0


def test_knowledge_capture_nonzero_exit_without_output_is_failed(tmp_path, monkeypatch):
    factory = make_session_factory()
    item_id = _knowledge_capture_fixture(factory, tmp_path, "exit-fail")

    class Result:
        returncode = 2
        stdout = "  \n"
        stderr = "session not found"

    monkeypatch.setattr("services.pi_workbench_service.SessionLocal", factory)
    monkeypatch.setattr("services.pi_workbench_service._pi_executable", lambda: "pi")
    monkeypatch.setattr("services.pi_workbench_service.subprocess.run", lambda command, **kwargs: Result())
    from services.pi_workbench_service import capture_knowledge

    capture_knowledge(item_id)

    db = factory()
    event = db.query(TaskEvent).filter_by(work_item_id=item_id, kind="knowledge_capture_failed").one()
    assert "session not found" in event.message
    assert db.query(TaskEvent).filter_by(work_item_id=item_id, kind="knowledge_capture_done").count() == 0
