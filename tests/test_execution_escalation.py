import io
import json
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.workbench import router
from database.session import Base, get_db
from models.workbench import ExecutionRun, Project, Review, TaskEvent, WorkItem
from schemas import ReviewReject
from services import pi_workbench_service as pi, workbench_service as workbench
from services.task_result_service import TaskResult
from settings import Settings


@pytest.fixture
def db(tmp_path, monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    config = Settings()
    config.workbench.codex_escalation_enabled = False
    monkeypatch.setattr(workbench, "get_settings", lambda: config)
    with sessionmaker(bind=engine)() as session:
        project = Project(name="upgrade", repo_path=str(tmp_path))
        session.add(project)
        session.flush()
        session.add(WorkItem(id="item", project_id=project.id, title="联系人丢失", mode="change", session_id="original-session"))
        session.commit()
        yield session


def reject(db, **kwargs):
    item = db.get(WorkItem, "item")
    number = db.query(Review).count() + 1
    db.add(Review(id=f"review-{number}", work_item_id=item.id, run_id=f"run-{number}", status="pending"))
    item.status = "review"
    db.commit()
    workbench.reject_review(db, item, ReviewReject(feedback="Ship To仍为空", **kwargs))
    return item


def test_first_failure_increases_thinking_second_switches_main_model_and_survives_reload(db):
    item = reject(db)
    assert workbench.execution_escalation(db, item.id) == {"level": 1, "thinking_level": "xhigh"}
    assert item.status == "queued"
    assert item.session_id == "original-session"
    db.expire_all()
    item = reject(db)
    assert item.session_id == "original-session"
    expected = {"level": 2, "thinking_level": "xhigh", "provider": "dces-gpt", "model": "gpt-6-astra"}
    assert workbench.execution_escalation(db, item.id) == expected
    assert workbench.item_dict(db, item)["execution_profile"] == expected
    assert workbench.snapshot(db)["items"][0]["execution_profile"] == expected
    reject(db)
    assert db.query(TaskEvent).filter_by(kind="execution_escalated").count() == 2


@pytest.mark.parametrize("kind", ["adjustment", "rollback"])
def test_nonfunctional_rejection_does_not_count_or_downgrade(db, kind):
    reject(db, rejection_kind=kind)
    assert workbench.execution_escalation(db, "item") == {}
    assert workbench.snapshot(db)["items"][0]["execution_profile"] == {}
    reject(db)
    reject(db, rejection_kind=kind)
    assert workbench.execution_escalation(db, "item")["level"] == 1
    reject(db)
    assert workbench.execution_escalation(db, "item")["level"] == 2
    reject(db, rejection_kind=kind)
    assert workbench.execution_escalation(db, "item")["level"] == 2


def test_new_issue_resets_failure_count_and_legacy_rejections_do_not_auto_upgrade(db):
    workbench.add_event(db, "item", "review_rejected", "旧记录", {"feedback": "旧失败"})
    db.commit()
    reject(db)
    reject(db, same_issue=False)
    assert workbench.execution_escalation(db, "item")["level"] == 1
    reject(db)
    assert workbench.execution_escalation(db, "item")["level"] == 2


def test_disabled_policy_is_not_upgraded(db, monkeypatch):
    config = Settings()
    config.workbench.execution_escalation_enabled = False
    config.workbench.codex_escalation_enabled = False
    monkeypatch.setattr(workbench, "get_settings", lambda: config)
    reject(db)
    reject(db)
    assert workbench.execution_escalation(db, "item") == {}


def test_reject_api_carries_classification_and_rejects_invalid_kind(db, monkeypatch):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    schedule = Mock()
    monkeypatch.setattr("api.workbench.schedule_codex_escalation", schedule)
    item = db.get(WorkItem, "item")
    db.add(Review(id="api-review", work_item_id=item.id, run_id="api-run", status="pending"))
    item.status = "review"
    db.commit()
    with TestClient(app) as client:
        url = "/api/workbench/items/item/review/reject"
        assert client.post(url, json={"feedback": "修改文案", "rejection_kind": "typo"}).status_code == 422
        response = client.post(url, json={"feedback": "修改文案", "rejection_kind": "adjustment", "same_issue": False})
        assert response.status_code == 200
    assert not schedule.called
    assert workbench.execution_escalation(db, "item") == {}
    event = db.query(TaskEvent).filter_by(kind="review_rejected").one()
    assert json.loads(event.payload)["rejection_kind"] == "adjustment"


def test_manual_new_session_inherits_profile_and_reproduction_instruction(db, monkeypatch):
    item = db.get(WorkItem, "item")
    item.description = "异步加载后联系人仍须保留"
    item.reviewer_enabled = False
    db.add(ExecutionRun(
        id="initial-run", work_item_id=item.id, session_id=item.session_id, status="success",
        prompt="旧会话的冗长对话不复制", final_text="旧报告全文不复制",
    ))
    result = TaskResult(
        work_item_id=item.id, behavior_revision=3,
        requirements=[{"id": "R1", "requirement": item.description, "entry": "联系人表单", "target": "FORM:contact", "change": "等待依赖就绪再加载", "status": "covered"}],
        failure_evidence=[{"symptom": "联系人丢失", "observed": "晚到响应覆盖选择", "source": "evidence/load-order.json", "hypothesis": "疑似重复挂载", "decision": "不再仅替换 store ID"}],
        report={"change": "已调整依赖加载顺序", "verification": "仅配置回读，业务待验", "todo": "检查晚到请求"},
    ).model_dump()
    workbench.add_event(db, item.id, "task_result", "已保存结构化任务结果", {**result, "run_id": "initial-run"})
    db.commit()
    reject(db)
    reject(db)
    item.status = "failed"
    db.commit()
    factory = sessionmaker(bind=db.get_bind())
    monkeypatch.setattr(pi, "SessionLocal", factory)
    monkeypatch.setattr(pi, "_runtimes", {})
    monkeypatch.setattr(pi, "_record_review_baseline", lambda *args: None)
    started = []
    monkeypatch.setattr(pi.PiRuntime, "start", lambda runtime: started.append(runtime))
    pi.restart_pi_in_new_session("item")
    pi.start_work_item("item")
    assert len(started) == 1
    assert started[0].execution_profile["model"] == "gpt-6-astra"
    assert started[0].session_id != "original-session"
    assert started[0].reviewer_enabled is False
    assert "【任务上下文】" in started[0].prompt
    assert "Ship To仍为空" in started[0].prompt
    assert "异步加载后联系人仍须保留" in started[0].prompt
    assert "新会话交接" in started[0].prompt
    assert "initial-run" in started[0].prompt
    assert "已调整依赖加载顺序" in started[0].prompt
    assert "晚到响应覆盖选择" in started[0].prompt
    assert "evidence/load-order.json" in started[0].prompt
    assert "不再仅替换 store ID" in started[0].prompt
    assert "hypothesis 是未证实假设" in started[0].prompt
    assert "仅配置回读，业务待验" in started[0].prompt
    assert "旧会话的冗长对话不复制" not in started[0].prompt
    assert "旧报告全文不复制" not in started[0].prompt


def test_diagnosis_is_not_consumed_until_upgraded_task_is_actually_sent(db, runtime, monkeypatch):
    reject(db)
    workbench.add_event(db, "item", "codex_escalation_ready", "诊断完成", {"summary": "核对原生挂载请求"})
    db.commit()
    factory = sessionmaker(bind=db.get_bind())
    monkeypatch.setattr(pi, "SessionLocal", factory)
    monkeypatch.setattr(pi, "_runtimes", {})
    monkeypatch.setattr(pi, "_record_review_baseline", lambda *args: None)
    original_start = pi.PiRuntime.start
    started = []
    monkeypatch.setattr(pi.PiRuntime, "start", lambda instance: started.append(instance))
    pi.start_work_item("item")
    instance = started[0]
    item = db.get(WorkItem, "item")
    assert workbench.pending_review_diagnosis(db, item) is not None
    instance._event = Mock(wraps=instance._event)
    original_start(instance)
    response(instance, "current", state())
    response(instance, "thinking")
    assert workbench.pending_review_diagnosis(db, item) is not None
    response(instance, "verified", state(thinking="xhigh"))
    db.expire_all()
    assert workbench.pending_review_diagnosis(db, db.get(WorkItem, "item")) is not None
    instance._handle_event({"type": "response", "id": "task-prompt", "success": True, "data": {"disposition": "started"}})
    assert workbench.pending_review_diagnosis(db, item) is not None
    instance._handle_event({"type": "message_start", "message": {"role": "user", "content": instance.prompt}})
    assert workbench.pending_review_diagnosis(db, db.get(WorkItem, "item")) is None


@pytest.fixture
def runtime(monkeypatch):
    process = Mock()
    process.poll.return_value = None
    process.stdin = io.StringIO()
    monkeypatch.setattr(pi.subprocess, "Popen", Mock(return_value=process))
    monkeypatch.setattr(pi.threading.Thread, "start", lambda _: None)
    monkeypatch.setattr(pi.threading, "Timer", Mock())
    instance = pi.PiRuntime("item", "run", Project(repo_path="/tmp"), "session", "修复联系人")
    instance.execution_profile = {"level": 1, "thinking_level": "xhigh"}
    instance._event = Mock()
    instance._fail = Mock()
    return instance


def sent(runtime):
    return [json.loads(line) for line in runtime.process.stdin.getvalue().splitlines()]


def response(runtime, step, data=None, **kwargs):
    runtime._handle_event({"type": "response", "id": f"execution-profile-{step}", "success": True, "data": data, **kwargs})


def state(model="s2a/gpt-6.1-sol", thinking="high"):
    return {"model": {"provider": "dces-gpt", "id": model}, "thinkingLevel": thinking}


def test_first_upgrade_preserves_model_and_sends_no_prompt_until_verified(runtime):
    runtime.start()
    assert sent(runtime) == [{"id": "execution-profile-current", "type": "get_state"}]
    runtime.send({"id": "supplement", "type": "prompt", "message": "补充"})
    response(runtime, "current", state())
    assert sent(runtime)[-1] == {"id": "execution-profile-thinking", "type": "set_thinking_level", "level": "xhigh"}
    response(runtime, "thinking")
    assert all(command["type"] != "prompt" for command in sent(runtime))
    response(runtime, "verified", state(thinking="xhigh"))
    assert [command["message"] for command in sent(runtime) if command["type"] == "prompt"] == ["修复联系人", "补充"]
    assert all(command["type"] != "set_model" for command in sent(runtime))
    assert runtime._event.call_args.args[0] == "execution_profile_verified"
    assert runtime._event.call_args.args[2]["model"] == "s2a/gpt-6.1-sol"


def test_repeated_failure_switches_model_before_thinking_and_confirms_actual_state(runtime):
    runtime.execution_profile.update(level=2, provider="dces-gpt", model="gpt-6-astra")
    runtime.start()
    response(runtime, "current", state())
    assert sent(runtime)[-1] == {"id": "execution-profile-model", "type": "set_model", "provider": "dces-gpt", "modelId": "gpt-6-astra"}
    response(runtime, "model")
    response(runtime, "thinking")
    response(runtime, "verified", state(model="gpt-6-astra", thinking="xhigh"))
    assert runtime.profile_verified
    assert sent(runtime)[-1]["id"] == "task-prompt"
    assert runtime._event.call_args.args[2]["run_id"] == "run"


@pytest.mark.parametrize("actual", [state(thinking="high"), state(model="wrong", thinking="xhigh"), {"thinkingLevel": "xhigh"}])
def test_clamping_or_wrong_model_stops_execution_instead_of_silently_falling_back(runtime, actual):
    runtime.start()
    response(runtime, "current", state())
    response(runtime, "thinking")
    response(runtime, "verified", actual)
    assert runtime._fail.called
    assert not runtime.profile_verified
    assert all(command["type"] != "prompt" for command in sent(runtime))
    assert runtime.process.terminate.called


@pytest.mark.parametrize("step", ["current", "model", "thinking"])
def test_configuration_command_failure_never_submits_task(runtime, step):
    runtime.execution_profile.update(level=2, provider="dces-gpt", model="gpt-6-astra")
    runtime.start()
    if step != "current":
        response(runtime, "current", state())
    if step == "thinking":
        response(runtime, "model")
    response(runtime, step, success=False, error="Model not found")
    assert "Model not found" in runtime._fail.call_args.args[0]
    assert not runtime.pending_profile_prompts
    assert all(command["type"] != "prompt" for command in sent(runtime))


def test_first_upgrade_does_not_lower_an_existing_higher_thinking_level(runtime):
    runtime.start()
    response(runtime, "current", state(thinking="max"))
    assert sent(runtime)[-1]["level"] == "max"
    response(runtime, "thinking")
    response(runtime, "verified", state(thinking="max"))
    assert runtime.profile_verified


def test_restarted_astra_task_preserves_higher_thinking_without_switching_again(runtime):
    runtime.execution_profile.update(level=2, provider="dces-gpt", model="gpt-6-astra")
    runtime.start()
    response(runtime, "current", state(model="gpt-6-astra", thinking="max"))
    assert sent(runtime)[-1]["level"] == "max"
    assert all(command["type"] != "set_model" for command in sent(runtime))
    response(runtime, "thinking")
    response(runtime, "verified", state(model="gpt-6-astra", thinking="max"))
    assert runtime.profile_verified


def test_startup_timeout_blocks_submission(runtime):
    runtime.start()
    runtime._profile_failed("模型配置回读超时")
    assert runtime._fail.called
    assert all(command["type"] != "prompt" for command in sent(runtime))


def test_normal_task_keeps_original_startup(runtime):
    runtime.execution_profile = {}
    runtime.start()
    assert [command["type"] for command in sent(runtime)] == ["prompt"]


@pytest.fixture
def diagnosis_runtime(db, runtime, monkeypatch):
    workbench.add_event(db, "item", "codex_escalation_ready", "诊断完成", {"summary": "核对旧联动响应"})
    db.commit()
    monkeypatch.setattr(pi, "SessionLocal", sessionmaker(bind=db.get_bind()))
    runtime._event = Mock(wraps=pi.PiRuntime._event.__get__(runtime))
    runtime.execution_profile = {}
    runtime.session_id = db.get(WorkItem, "item").session_id
    runtime.start()
    return runtime


def send_diagnosis(db, runtime):
    diagnosis = workbench.pending_review_diagnosis(db, db.get(WorkItem, "item"))
    runtime.send_diagnosis(diagnosis.id, "核对旧联动响应")
    return sent(runtime)[-1]


@pytest.mark.parametrize("error", ["Agent is already processing", "Cannot submit a prompt while compaction is in progress"])
def test_rejected_diagnosis_stays_pending_for_next_execution(db, diagnosis_runtime, error):
    runtime = diagnosis_runtime
    request = send_diagnosis(db, runtime)
    runtime._handle_event({"type": "response", "id": request["id"], "success": False, "error": error})
    assert workbench.pending_review_diagnosis(db, db.get(WorkItem, "item")) is not None
    queued = db.query(TaskEvent).filter_by(kind="codex_escalation_queued").one()
    assert json.loads(queued.payload)["error"] == error
    prompt, pending = pi._execution_prompt(db, db.get(WorkItem, "item"), db.get(Project, 1), None)
    assert pending is not None
    assert "核对旧联动响应" in prompt
    assert db.query(TaskEvent).filter_by(kind="codex_escalation_delivered").count() == 0


def test_handled_prompt_is_not_mistaken_for_model_consumption(db, diagnosis_runtime):
    request = send_diagnosis(db, diagnosis_runtime)
    diagnosis_runtime._handle_event({"type": "response", "id": request["id"], "success": True, "data": {"disposition": "handled"}})
    assert workbench.pending_review_diagnosis(db, db.get(WorkItem, "item")) is not None
    assert db.query(TaskEvent).filter_by(kind="codex_escalation_accepted").count() == 0
    assert db.query(TaskEvent).filter_by(kind="codex_escalation_delivered").count() == 0


@pytest.mark.parametrize("consume_first", [False, True])
def test_diagnosis_consumption_requires_matching_user_message_and_is_idempotent(db, diagnosis_runtime, consume_first):
    runtime = diagnosis_runtime
    request = send_diagnosis(db, runtime)
    ack = {"type": "response", "id": request["id"], "success": True, "data": {"disposition": "queued"}}
    user_message = {"type": "message_start", "message": {"role": "user", "content": [{"type": "text", "text": request["message"]}]}}
    runtime._handle_event({"type": "response", "id": "unrelated", "success": True})
    runtime._handle_event({"type": "message_start", "message": {"role": "assistant", "content": request["message"]}})
    runtime._handle_event({"type": "message_start", "message": {"role": "user", "content": "其他补充"}})
    assert workbench.pending_review_diagnosis(db, db.get(WorkItem, "item")) is not None
    if not consume_first:
        runtime._handle_event(ack)
        runtime._handle_event(ack)
        assert db.query(TaskEvent).filter_by(kind="codex_escalation_accepted").count() == 1
        assert workbench.pending_review_diagnosis(db, db.get(WorkItem, "item")) is not None
    runtime._handle_event(user_message)
    runtime._handle_event(ack)
    runtime._handle_event(user_message)
    runtime._diagnosis_timeout(request["id"])
    assert workbench.pending_review_diagnosis(db, db.get(WorkItem, "item")) is None
    delivered = db.query(TaskEvent).filter_by(kind="codex_escalation_delivered").one()
    assert json.loads(delivered.payload)["confirmed_by"] == "message_start"
    assert db.query(TaskEvent).filter_by(kind="codex_escalation_queued").count() == 0


def test_diagnosis_ack_timeout_keeps_pending_and_accepts_late_consumption(db, diagnosis_runtime):
    runtime = diagnosis_runtime
    request = send_diagnosis(db, runtime)
    runtime._diagnosis_timeout(request["id"])
    runtime._diagnosis_timeout(request["id"])
    assert db.query(TaskEvent).filter_by(kind="codex_escalation_queued").count() == 1
    assert workbench.pending_review_diagnosis(db, db.get(WorkItem, "item")) is not None
    runtime._handle_event({"type": "response", "id": request["id"], "success": True, "data": {"disposition": "queued"}})
    assert workbench.pending_review_diagnosis(db, db.get(WorkItem, "item")) is not None
    runtime._handle_event({"type": "message_start", "message": {"role": "user", "content": request["message"]}})
    assert workbench.pending_review_diagnosis(db, db.get(WorkItem, "item")) is None


def test_accepted_but_unconsumed_diagnosis_is_retried_after_restart(db, diagnosis_runtime):
    runtime = diagnosis_runtime
    request = send_diagnosis(db, runtime)
    runtime._handle_event({"type": "response", "id": request["id"], "success": True, "data": {"disposition": "queued"}})
    runtime._diagnosis_timeout(request["id"])
    item = db.get(WorkItem, "item")
    prompt, pending = pi._execution_prompt(db, item, db.get(Project, item.project_id), None)
    assert pending is not None
    restarted = pi.PiRuntime(item.id, "new-run", db.get(Project, item.project_id), item.session_id, prompt)
    restarted.pending_diagnosis_event_id = pending.id
    restarted.start()
    assert workbench.pending_review_diagnosis(db, item) is not None
    restarted._handle_event({"type": "message_start", "message": {"role": "user", "content": prompt}})
    assert workbench.pending_review_diagnosis(db, item) is None


def test_diagnosis_queued_before_profile_verification_is_sent_after_task(db, diagnosis_runtime):
    runtime = diagnosis_runtime
    runtime.execution_profile = {"level": 1, "thinking_level": "xhigh"}
    runtime.profile_verified = False
    runtime.pending_profile_prompts = [{"id": "task-prompt", "type": "prompt", "message": "原任务"}]
    send_diagnosis(db, runtime)
    assert len(sent(runtime)) == 1
    response(runtime, "current", state())
    response(runtime, "thinking")
    response(runtime, "verified", state(thinking="xhigh"))
    assert [request["message"] for request in sent(runtime)[-2:]] == ["原任务", "核对旧联动响应"]
    assert sent(runtime)[-1]["streamingBehavior"] == "steer"
    assert workbench.pending_review_diagnosis(db, db.get(WorkItem, "item")) is not None


def test_broken_pipe_does_not_leave_delivery_timer_or_consume_diagnosis(db, diagnosis_runtime):
    runtime = diagnosis_runtime
    runtime.process.stdin = Mock()
    runtime.process.stdin.write.side_effect = BrokenPipeError("closed")
    with pytest.raises(BrokenPipeError):
        send_diagnosis(db, runtime)
    assert not runtime.diagnosis_requests
    pi.threading.Timer.return_value.cancel.assert_called_once()
    assert workbench.pending_review_diagnosis(db, db.get(WorkItem, "item")) is not None


def test_workbench_pi_uses_ca_wrapper_and_injects_internal_ca(tmp_path, monkeypatch):
    home = tmp_path / "home"
    wrapper = home / ".local" / "bin" / "pi"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text("#!/bin/sh\n")
    ca = home / ".config" / "opencode" / "bifrost-ca.crt"
    ca.parent.mkdir(parents=True)
    ca.write_text("internal-ca")
    monkeypatch.setattr(pi.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(pi, "get_settings", lambda: Settings())
    monkeypatch.delenv("NODE_EXTRA_CA_CERTS", raising=False)

    assert pi._pi_executable() == str(wrapper)
    assert pi._pi_environment()["NODE_EXTRA_CA_CERTS"] == str(ca)
