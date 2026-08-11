from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from datetime import datetime, timedelta, timezone

from database.session import Base
from models.workbench import Blocker, ExecutionRun, Project, Review, ReviewImageArtifact, TaskEvent, WorkItem
from schemas import ProjectCreate, ReviewApprove, ReviewImage, ReviewReject, WorkItemCreate
from services.redmine_service import normalize_issue
from services.workbench_service import approve_review, cleanup_review_images, create_project, create_work_item, extract_fuyun_change_summary, item_dict, reject_review, retry_redmine_sync, snapshot, update_module_key


def make_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def make_session_factory():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def test_local_work_item_enters_queue(tmp_path):
    db = make_db()
    project = create_project(db, ProjectCreate(name="Demo", repo_path=str(tmp_path)))
    item = create_work_item(db, WorkItemCreate(project_id=project.id, title="修复校验", description="补充空值校验"))

    data = snapshot(db)

    assert item.status == "queued"
    assert data["counts"]["queued"] == 1
    assert data["items"][0]["title"] == "修复校验"
    assert data["items"][0]["session_id"] is None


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


def test_workbench_prompt_delegates_fuyun_gates_to_pi(tmp_path):
    from services.workbench_service import build_task_prompt

    project = Project(name="Fuyun Demo", repo_path=str(tmp_path))
    item = WorkItem(id="item-fuyun", project_id=1, title="调整表单字段")

    prompt = build_task_prompt(item, project)

    assert "`fuyun_*` 工具并遵守其门禁" in prompt
    assert "工作台不重复定义具体写入协议" in prompt
    assert "payload_path" not in prompt


def test_workbench_prompt_requires_structured_fuyun_changes(tmp_path):
    from services.workbench_service import build_task_prompt

    project = Project(name="Fuyun Report", repo_path=str(tmp_path))
    item = WorkItem(id="item-report", project_id=1, title="调整表单")

    prompt = build_task_prompt(item, project)

    assert "## 浮云平台变更" in prompt
    assert "Git 代码、测试和 work/ 文件不得写入该段落" in prompt
    assert "- 无（仅代码改动或只读排查）" in prompt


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

    assert "Codex 协助诊断结论" in prompt
    assert "不替代也不重复 Pi 自身的 reviewer 流程" in prompt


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
    from services.pi_workbench_service import _has_module_conflict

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
    assert item.title == "工单标题"
    assert snapshot(db)["items"][0]["attachments"] == [
        {"id": 99, "filename": "screenshot.png", "content_type": "image/png", "filesize": 1024}
    ]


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


def test_third_review_rejection_starts_codex_escalation(tmp_path, monkeypatch):
    from types import SimpleNamespace

    db = make_db()
    project = create_project(db, ProjectCreate(name="Escalation Demo", repo_path=str(tmp_path)))
    item = create_work_item(db, WorkItemCreate(project_id=project.id, title="连续失败任务"))
    reviews = [
        Review(id="review-1", work_item_id=item.id, run_id="run-1", status="rejected", summary="第一次"),
        Review(id="review-2", work_item_id=item.id, run_id="run-2", status="rejected", summary="第二次"),
        Review(id="review-3", work_item_id=item.id, run_id="run-3", status="pending", summary="第三次"),
    ]
    db.add_all(reviews)
    item.status = "review"
    db.commit()
    monkeypatch.setattr(
        "services.workbench_service.get_settings",
        lambda: SimpleNamespace(workbench=SimpleNamespace(codex_escalation_enabled=True, codex_escalation_rejection_threshold=3)),
    )

    needs_codex = reject_review(db, item, ReviewReject(feedback="仍未通过"))

    assert needs_codex is True
    assert item.status == "running"
    assert "Codex 正在分析" in item.error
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


def test_restart_pi_runtime_reuses_session(tmp_path, monkeypatch):
    item_id = "item-restart"
    factory = make_session_factory()
    db = factory()
    project = Project(name="Restart Demo", repo_path=str(tmp_path))
    db.add(project)
    db.commit()
    item = WorkItem(id=item_id, project_id=project.id, title="安全重启", status="running", session_id="same-session")
    old_run = ExecutionRun(id="run-old", work_item_id=item_id, session_id="same-session", prompt="do it")
    db.add_all([item, old_run])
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


def test_codex_escalation_hands_diagnosis_to_next_pi_run(tmp_path, monkeypatch):
    from services.codex_scout_service import CodexEscalationResult
    from services import pi_workbench_service

    factory = make_session_factory()
    db = factory()
    project = Project(name="Escalation Handoff", repo_path=str(tmp_path))
    item = WorkItem(id="item-escalation", project_id=1, title="诊断任务", status="running", next_prompt="第三次复核反馈")
    reviews = [
        Review(id=f"review-{index}", work_item_id=item.id, run_id=f"run-{index}", status="rejected", summary=f"第{index}次")
        for index in range(1, 4)
    ]
    db.add_all([project, item, *reviews])
    db.commit()
    item_id = item.id
    db.close()
    monkeypatch.setattr(pi_workbench_service, "SessionLocal", factory)
    monkeypatch.setattr(
        pi_workbench_service,
        "run_codex_escalation_diagnosis",
        lambda item, project, context: CodexEscalationResult(summary="建议先复现接口返回值", artifact_path=tmp_path / "diagnosis.md"),
    )

    pi_workbench_service._run_codex_escalation(item_id)

    db = factory()
    recovered = db.get(WorkItem, item_id)
    assert recovered.status == "queued"
    assert "建议先复现接口返回值" in recovered.next_prompt
    assert db.query(TaskEvent).filter_by(work_item_id=item_id, kind="codex_escalation_ready").count() == 1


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
        stdout = "本次无值得沉淀的内容"
        stderr = ""

    monkeypatch.setattr("services.pi_workbench_service.SessionLocal", factory)
    monkeypatch.setattr("services.pi_workbench_service._pi_executable", lambda: "pi")
    monkeypatch.setattr(
        "services.pi_workbench_service.subprocess.run",
        lambda command, **kwargs: calls.append((command, kwargs)) or Result(),
    )
    from services.pi_workbench_service import capture_knowledge

    capture_knowledge(item_id)

    assert calls[0][0][:5] == ["pi", "--print", "--session-id", "session-knowledge", "--approve"]
    assert calls[0][0][-1].startswith("/沉淀")
    db = factory()
    kinds = [event.kind for event in db.query(TaskEvent).filter_by(work_item_id=item_id).all()]
    assert kinds == ["knowledge_capture_started", "knowledge_capture_done"]
