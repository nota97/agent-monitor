from __future__ import annotations

from contextlib import contextmanager

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from api.workbench import router
from database.session import Base, get_db
from models.workbench import ExecutionRun, WorkItem
from services import agent_workbench_service, workbench_scheduler
from services.agent_workbench_service import AgentExecutor, ConversationExecutor


class FakeCodex:
    def __init__(self):
        self.resumed_ids = []
        self.prompts = []
        self.failure = None

    @contextmanager
    def connection(self):
        yield self

    def open_thread(self, cwd, session_id, stopped):
        if self.failure == "startup":
            raise ConnectionError("Codex 启动失败")
        self.resumed_ids.append(session_id)
        return session_id or "native-thread"

    def start_turn(self, session_id, run_id, prompt, stopped):
        self.prompts.append(prompt)
        return f"native-{run_id}"

    def set_thread_title(self, session_id, title, stopped):
        pass

    def finish_turn(self, session_id, turn_id, timeout, stopped):
        if self.failure:
            return "interrupted", "", "轮次中断"
        return "completed", "回复", None

    def read_history(self, session_id, cursor):
        return {"turns": [{"id": "externally-sent", "messages": []}], "next_cursor": cursor}


def test_codex_conversation_keeps_thread_and_blocks_duplicate_turns(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'workbench.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, autoflush=False)
    monkeypatch.setattr(agent_workbench_service, "SessionLocal", factory)
    monkeypatch.setattr(workbench_scheduler, "SessionLocal", factory)
    fake = FakeCodex()
    runner = ConversationExecutor(fake.connection, lambda: 2)
    monkeypatch.setitem(workbench_scheduler.EXECUTORS, "codex", AgentExecutor(runner._run_turn, runner.shutdown, runner.read_history))
    app = FastAPI()
    app.include_router(router)

    def session():
        with factory() as db:
            yield db

    app.dependency_overrides[get_db] = session
    client = TestClient(app)
    projects = "/api/workbench/projects"
    items = "/api/workbench/items"
    project = client.post(projects, json={"name": "项目", "repo_path": str(tmp_path)}).json()
    payload = {
        "project_id": project["id"], "executor": "codex", "title": "测试对话",
        "description": "首条消息", "module_key": " Orders ",
    }
    assert client.post(items, json={**payload, "redmine_issue_id": 2}).status_code == 400
    assert client.post(items, json={**payload, "description": " "}).status_code == 400
    response = client.post(items, json=payload)
    assert response.status_code == 200, response.text
    created = response.json()
    item_id = created["id"]
    path = f"{items}/{item_id}"
    conversation = path + "/conversation"
    complete = conversation + "/complete"
    scheduler = workbench_scheduler.WorkbenchScheduler()
    assert created["module_key"] == "orders"
    with factory.begin() as db:
        db.add(WorkItem(
            id="active-pi", project_id=project["id"], title="同模块 Pi",
            executor="pi", mode="change", status="running", module_key="orders",
        ))
        db.add(WorkItem(
            id="other-conversation", project_id=project["id"], title="同项目待复核",
            executor="codex", mode="conversation", status="review",
        ))

    assert client.post(complete, json={"review_updated_at": created["updated_at"]}).status_code == 409
    fake.failure = "startup"
    scheduler._dispatch()
    assert client.get(path).json()["status"] == "queued"
    assert client.patch(path + "/module", json={"module_key": " Invoices "}).status_code == 200
    assert client.get(path).json()["module_key"] == "invoices"
    scheduler._dispatch()
    assert client.get(path).json()["status"] == "failed"
    assert client.get(conversation).json()["turns"] == []

    fake.failure = None
    assert client.post(conversation, json={"message": "重试首条消息"}).status_code == 200
    assert client.post(conversation, json={"message": "重复轮次"}).status_code == 409
    scheduler._dispatch()
    item = client.get(path).json()
    assert item["executor"] == "codex"
    assert item["mode"] == "conversation"
    assert item["status"] == "review"
    assert item["session_id"] == "native-thread"
    assert client.get(conversation, params={"cursor": "page"}).json() == {
        "turns": [{"id": "externally-sent", "messages": []}], "next_cursor": "page",
    }

    assert client.post(conversation, json={"message": "复核后补充"}).status_code == 200
    scheduler._dispatch()
    updated = client.get(path).json()
    assert updated["status"] == "review"
    assert client.post(complete, json={"review_updated_at": item["updated_at"]}).status_code == 409
    approval = {"review_updated_at": updated["updated_at"]}
    assert client.post(complete, json=approval).status_code == 200
    item = client.get(path).json()
    assert item["status"] == "done"
    assert item["session_id"] == "native-thread"
    assert client.post(complete, json=approval).status_code == 409
    with factory() as db:
        assert db.get(WorkItem, item_id).completed_at is not None

    assert client.post(conversation, json={"message": "完成后继续"}).status_code == 200
    scheduler._dispatch()
    assert client.get(path).json()["status"] == "review"

    fake.failure = "turn"
    assert client.post(conversation, json={"message": "第二轮"}).status_code == 200
    scheduler._dispatch()
    assert client.get(path).json()["status"] == "failed"
    assert client.post(path + "/pi/new-session").status_code == 400
    assert fake.resumed_ids == [None, "native-thread", "native-thread", "native-thread"]
    assert fake.prompts == ["重试首条消息", "复核后补充", "完成后继续", "第二轮"]

    with factory.begin() as db:
        item = db.get(WorkItem, item_id)
        item.status = "running"
        db.add(ExecutionRun(id="interrupted-by-restart", work_item_id=item_id, session_id=item.session_id, prompt="第三轮"))
    scheduler._recover()
    assert client.get(path).json()["status"] == "failed"
    with factory() as db:
        assert db.get(ExecutionRun, "interrupted-by-restart").status == "interrupted"
        assert db.get(WorkItem, item_id).session_id == "native-thread"
