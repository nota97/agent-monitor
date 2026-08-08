from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.session import Base
from models.workbench import Blocker, ExecutionRun, Project, Review, TaskEvent, WorkItem
from schemas import ProjectCreate, ReviewApprove, ReviewReject, WorkItemCreate
from services.redmine_service import normalize_issue
from services.workbench_service import approve_review, create_project, create_work_item, reject_review, snapshot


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
