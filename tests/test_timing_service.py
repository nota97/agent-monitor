import json
from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.session import Base
from models.workbench import Blocker, ExecutionRun, Project, Review, TaskEvent, WorkItem
from services.timing_service import item_timing


def test_timing_merges_parallel_tools_and_subtracts_only_human_wait(tmp_path):
    db = sessionmaker(bind=create_engine("sqlite:///:memory:"))()
    Base.metadata.create_all(db.bind)
    start = datetime(2026, 11, 12, 10)
    at = lambda seconds: start + timedelta(seconds=seconds)
    item = WorkItem(id="item", project_id=1, title="计时", status="done")
    db.add_all([Project(id=1, name="test", repo_path=str(tmp_path)), item,
                ExecutionRun(id="run", work_item_id="item", session_id="session", prompt="test",
                             started_at=at(0), ended_at=at(100)),
                Blocker(id="block", work_item_id="item", run_id="run", request_id="ask", method="input",
                        title="confirm", created_at=at(20), resolved_at=at(40)),
                Review(id="review", work_item_id="item", run_id="run", created_at=at(100), decided_at=at(160))])
    for call, tool, begin, end in [("a", "subagent", 10, 70), ("b", "bash", 50, 80)]:
        db.add(TaskEvent(work_item_id="item", kind="tool_finished", message="done", created_at=at(end),
                         payload=json.dumps({"run_id": "run", "tool_call_id": call, "tool": tool,
                                             "roles": ["code-scout"] if call == "a" else [],
                                             "started_at": at(begin).isoformat(), "ended_at": at(end).isoformat()})))
    for kind, seconds in [("knowledge_capture_started", 160), ("knowledge_capture_done", 190)]:
        db.add(TaskEvent(work_item_id="item", kind=kind, message=kind, created_at=at(seconds)))
    db.commit()
    result = item_timing(db, item, sessions_root=tmp_path)
    assert result["execution_seconds"] == 80
    assert result["human_wait_seconds"] == 80
    assert result["tool_seconds"] == 50  # 10..80 合并后减掉 20 秒人工确认
    assert result["code_scout_seconds"] == 40
    assert result["knowledge_capture_seconds"] == 30
    assert not result["missing_runs"]


def test_historical_session_excludes_capture_and_unrelated_turns(tmp_path):
    db = sessionmaker(bind=create_engine("sqlite:///:memory:"))()
    Base.metadata.create_all(db.bind)
    start = datetime.now().astimezone().replace(microsecond=0)
    item = WorkItem(id="old", project_id=1, title="历史", status="done")
    db.add_all([Project(id=1, name="test", repo_path=str(tmp_path)), item,
                ExecutionRun(id="run", work_item_id="old", session_id="session", prompt="test",
                             started_at=start, ended_at=start + timedelta(seconds=20))])
    db.commit()
    folder = tmp_path / "project"
    folder.mkdir()
    rows = [{"type": "message", "timestamp": (start + timedelta(seconds=s)).isoformat(),
             "message": {"role": "assistant", "durationMs": 5000, "content": [
                 {"type": "toolCall", "id": str(s), "name": "write", "arguments": {"path": "work/任务结果.json"}}
             ] if s == 5 else []}} for s in [5, 15, 25]]
    (folder / "date_session.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    result = item_timing(db, item, sessions_root=tmp_path)
    assert result["model_seconds"] == 10
    assert result["model_turns"] == 2
    assert result["delivery_generation_seconds"] == 5
    assert result["source"] == "events+session"


def test_parallel_agent_success_does_not_hide_timeout_or_store_error_text():
    from services.timing_service import tool_outcome

    result = tool_outcome({"details": {"results": [
        {"agent": "reviewer", "exitCode": 0},
        {"agent": "code-scout", "exitCode": 1, "errorMessage": "Subagent timed out after 3 minutes: private detail"},
    ]}}, False, ["reviewer", "code-scout"])
    assert result == {"failed": True, "timed_out_roles": ["code-scout"]}
    assert "private detail" not in json.dumps(result)


def test_fixed_verification_has_its_own_tool_timing(tmp_path):
    db = sessionmaker(bind=create_engine("sqlite:///:memory:"))()
    Base.metadata.create_all(db.bind)
    start = datetime.now().astimezone()
    item = WorkItem(id="verify", project_id=1, title="验证", status="done")
    db.add_all([Project(id=1, name="test", repo_path=str(tmp_path)), item,
                ExecutionRun(id="verify-run", work_item_id=item.id, session_id="session", prompt="test", started_at=start, ended_at=start + timedelta(seconds=10)),
                TaskEvent(work_item_id=item.id, kind="tool_finished", message="verify", payload=json.dumps({"run_id":"verify-run", "tool":"fuyun_verify", "started_at":start.isoformat(), "ended_at":(start+timedelta(seconds=3)).isoformat()}))])
    db.commit()
    timing = item_timing(db, item, sessions_root=tmp_path)
    assert timing["verification_seconds"] == 3
    assert timing["verification_calls"] == 1
