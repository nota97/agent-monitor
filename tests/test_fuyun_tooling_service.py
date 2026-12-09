import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from models.workbench import Base
from models.workbench import Blocker, Project, TaskEvent, WorkItem
from services.fuyun_tooling_service import create_tooling_repair_task, parse_fuyun_failure, resume_after_tooling_repair


@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def test_parse_structured_fuyun_failure():
    message = '[FUYUN_TOOL_ERROR]{"error_code":"FUYUN_ALLOWLIST_MISSING","endpoint":"/api/eform/test","method":"GET"} 白名单缺失'
    failure = parse_fuyun_failure(message, tool="fuyun_prd")
    assert failure["error_code"] == "FUYUN_ALLOWLIST_MISSING"
    assert failure["endpoint"] == "/api/eform/test"
    assert failure["tool"] == "fuyun_prd"


def test_create_tooling_repair_task_is_idempotent(db, monkeypatch, tmp_path):
    monkeypatch.setattr("services.fuyun_tooling_service.get_settings", lambda: type("Settings", (), {
        "workbench": type("Workbench", (), {
            "fuyun_tooling_enabled": True,
            "fuyun_tooling_project_name": "Fuyun Tooling",
            "fuyun_tooling_repo_path": str(tmp_path),
        })()
    })())
    project = Project(name="业务项目", repo_path=str(tmp_path))
    db.add(project)
    db.flush()
    item = WorkItem(id="source-item", project_id=project.id, title="修复列表", mode="delivery", executor="pi")
    db.add(item)
    db.flush()
    failure = {
        "error_code": "FUYUN_ALLOWLIST_MISSING",
        "tool": "fuyun_prd",
        "endpoint": "/api/eform/test",
        "method": "GET",
        "message": "接口不在白名单",
        "resume_strategy": "readback_only",
        "safe_to_resume": True,
    }

    first = create_tooling_repair_task(db, item, "run-1", failure)
    db.commit()
    second = create_tooling_repair_task(db, item, "run-1", failure)

    assert first is not None
    assert second.id == first.id
    assert first.executor == "pi"
    assert first.mode == "change"
    assert db.query(WorkItem).filter(WorkItem.source_type == "tooling").count() == 1
    blocker = db.query(Blocker).filter(Blocker.work_item_id == item.id).one()
    assert blocker.kind == "tooling_defect"
    assert blocker.repair_task_id == first.id
    assert db.query(TaskEvent).filter(TaskEvent.work_item_id == item.id, TaskEvent.kind == "fuyun_tooling_task_created").count() == 1


def test_resume_requires_completed_repair_task(db, monkeypatch, tmp_path):
    monkeypatch.setattr("services.fuyun_tooling_service.get_settings", lambda: type("Settings", (), {
        "workbench": type("Workbench", (), {
            "fuyun_tooling_enabled": True,
            "fuyun_tooling_project_name": "Fuyun Tooling",
            "fuyun_tooling_repo_path": str(tmp_path),
        })()
    })())
    project = Project(name="业务项目", repo_path=str(tmp_path))
    db.add(project)
    db.flush()
    item = WorkItem(id="source-item", project_id=project.id, title="回读", status="queued", mode="delivery", executor="pi")
    db.add(item)
    db.flush()
    failure = {"error_code": "FUYUN_READBACK_ENDPOINT_MISSING", "tool": "fuyun_verify", "message": "回读接口缺失"}
    repair = create_tooling_repair_task(db, item, "run-1", failure)
    db.commit()
    with pytest.raises(ValueError, match="尚未完成"):
        resume_after_tooling_repair(db, item.id, repair.id)

    repair.status = "done"
    resumed = resume_after_tooling_repair(db, item.id, repair.id)
    assert resumed.status == "queued"
    assert "禁止重复 apply" in resumed.next_prompt
    assert db.query(Blocker).filter(Blocker.work_item_id == item.id).one().status == "approved"
