from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from api.workbench import router
from database.session import Base, get_db
from models.workbench import Project, TaskEvent, WorkItem
from services import workbench_service


IMPORT_URL = "/api/workbench/items/import"


@pytest.fixture
def workbench(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'workbench.db'}")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False)
    with session.begin() as db:
        db.add(Project(id=1, name="目标项目", repo_path=str(tmp_path)))
    app = FastAPI()
    app.include_router(router)

    def test_db():
        with session() as db:
            yield db

    app.dependency_overrides[get_db] = test_db
    with TestClient(app) as client:
        yield client, session
    engine.dispose()


def import_payload():
    return {
        "project_id": 1,
        "batch_key": "reviewed-plan",
        "items": [
            {"title": "列表筛选", "description": "原文第一条", "prompt": "验收空条件和单条件", "mode": "delivery"},
            {"title": "表单校验", "description": "原文第二条", "prompt": "检查保存结果"},
            {"title": "状态排查", "description": "原文第三条", "prompt": "记录检查结果", "mode": "investigate"},
        ],
    }


def test_import_creates_pi_tasks_and_replays_receipt(workbench):
    client, session = workbench
    payload = import_payload()
    assert client.get("/api/workbench").json()["items"] == []
    created = client.post(IMPORT_URL, json=payload)
    assert created.status_code == 200
    receipt = created.json()
    assert [item["title"] for item in receipt["items"]] == [item["title"] for item in payload["items"]]
    assert client.post(IMPORT_URL, json=payload).json() == receipt
    with session() as db:
        assert len(db.scalars(select(WorkItem)).all()) == 3
        assert len(db.scalars(select(TaskEvent).where(TaskEvent.kind == "created")).all()) == 3
        for source, imported in zip(payload["items"], receipt["items"], strict=True):
            item = db.get(WorkItem, imported["id"])
            assert (item.project_id, item.executor, item.status) == (1, "pi", "queued")
            assert (item.description, item.prompt) == (source["description"], source["prompt"])
            assert item.mode == source.get("mode", "change")
    payload["items"][0]["title"] = "其他标题"
    assert client.post(IMPORT_URL, json=payload).status_code == 409


def test_import_rejects_whole_batch_when_task_is_invalid(workbench):
    client, _session = workbench
    payload = import_payload()
    payload["items"][1]["title"] = "  "
    assert client.post(IMPORT_URL, json=payload).status_code == 422
    assert client.get("/api/workbench").json()["items"] == []


def test_import_rolls_back_tasks_and_receipt_on_write_failure(workbench, monkeypatch):
    client, _session = workbench
    add_event = workbench_service.add_event
    calls = 0

    def fail_second_event(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ValueError("写入失败")
        return add_event(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(workbench_service, "add_event", fail_second_event)
        assert client.post(IMPORT_URL, json=import_payload()).status_code == 400
    assert client.get("/api/workbench").json()["items"] == []
    assert len(client.post(IMPORT_URL, json=import_payload()).json()["items"]) == 3


def test_simultaneous_retries_share_receipt(workbench):
    client, session = workbench
    start = Barrier(2, timeout=5)

    def submit():
        start.wait()
        return client.post(IMPORT_URL, json=import_payload())

    with ThreadPoolExecutor(max_workers=2) as executor:
        requests = [executor.submit(submit) for _index in range(2)]
        first, second = [request.result(timeout=10) for request in requests]
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    with session() as db:
        assert len(db.scalars(select(WorkItem)).all()) == 3
