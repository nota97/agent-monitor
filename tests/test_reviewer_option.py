from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.workbench import router
from contracts import CONTRACT
from database.session import Base, get_db
from models.workbench import Project, WorkItem
from services import pi_workbench_service
from services.workbench_service import build_task_prompt, latest_reviewer_snapshot


@pytest.mark.parametrize("redmine", [False, True])
@pytest.mark.parametrize("enabled", [None, False, True])
def test_creation_persists_reviewer_choice_and_keeps_mode_independent(tmp_path, monkeypatch, redmine, enabled):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        project = Project(name="reviewer-option", repo_path=str(tmp_path))
        db.add(project)
        db.commit()
        monkeypatch.setattr("services.redmine_service.fetch_issue", lambda _: {"subject": "小改动", "description": "改文案"})
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_db] = lambda: db
        client = TestClient(app)

        payload = {"project_id": project.id, "title": "改文案", "mode": "delivery"}
        if redmine:
            payload["redmine_issue_id"] = 123
        if enabled is not None:
            payload["reviewer_enabled"] = enabled
        response = client.post("/api/workbench/items", json=payload)
        assert response.status_code == 200
        created = response.json()
        expected = enabled is not False
        db.expire_all()
        item = db.get(WorkItem, created["id"])
        assert item.reviewer_enabled is expected
        assert created["mode"] == "delivery"
        assert created["reviewer_enabled"] is expected
        assert client.get(f"/api/workbench/items/{item.id}").json()["reviewer_enabled"] is expected
        assert client.get("/api/workbench").json()["items"][0]["reviewer_enabled"] is expected
        for reuse_context in [False, True]:
            prompt = build_task_prompt(item, project, reuse_context=reuse_context)
            if expected:
                assert "本任务启用独立 Reviewer" in prompt
            else:
                assert "不要调用 reviewer" in prompt
                assert "Standards / Spec 双轴自检" in prompt
                assert "完成报告前只调用一次 reviewer" not in prompt
        if not expected:
            snapshot = latest_reviewer_snapshot(db, item.id)
            assert snapshot["execution_status"] == "skipped"
            assert snapshot["standards_status"] is None


@pytest.mark.parametrize("enabled", [False, True])
def test_runtime_injects_reviewer_choice_without_starting_pi(monkeypatch, enabled):
    popen = Mock()
    popen.return_value.poll.return_value = None
    monkeypatch.setattr(pi_workbench_service.subprocess, "Popen", popen)
    monkeypatch.setattr(pi_workbench_service.threading.Thread, "start", lambda _: None)
    runtime = pi_workbench_service.PiRuntime("item", "run", Project(repo_path="/tmp"), "session", "change")
    runtime.reviewer_enabled = enabled
    runtime.start()
    assert popen.call_args.kwargs["env"][CONTRACT["env"]["reviewer_enabled"]] == ("1" if enabled else "0")
