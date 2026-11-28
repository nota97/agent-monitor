import json
from unittest.mock import Mock

import pytest

from contracts import CONTRACT
from models.workbench import Project
from services.pi_workbench_service import PiRuntime, _reviewer_contract


def _normalized_result(outcome, fields=None, valid=False):
    spec = CONTRACT["reviewer_result"]
    values = {key: None for key in spec["fields"]}
    values.update(fields or {})
    return spec["marker"] + json.dumps(
        {"version": spec["version"], "outcome": outcome, "fields": values, "valid": valid},
        ensure_ascii=False,
    )


@pytest.mark.parametrize("mutation", ["version", "enum", "valid"])
def test_workbench_rejects_invalid_normalized_reviewer_result(mutation):
    spec = CONTRACT["reviewer_result"]
    normalized = json.loads(_normalized_result("completed", {
        "standards_status": "pass", "spec_status": "pass", "runtime_status": "pending",
        "blockers": "无", "review_status": "completed",
    }, True)[len(spec["marker"]):])
    if mutation == "version":
        normalized["version"] += 1
    elif mutation == "enum":
        normalized["fields"]["standards_status"] = "unknown"
    else:
        normalized["valid"] = False

    marker = spec["marker"] + json.dumps(normalized, ensure_ascii=False)
    assert _reviewer_contract(marker) is None


def test_workbench_does_not_parse_raw_reviewer_output():
    raw = "STANDARDS_STATUS=pass\nSPEC_STATUS=pass\nRUNTIME_STATUS=pending\nBLOCKERS=无\nREVIEW_STATUS=completed"
    assert _reviewer_contract(raw) is None


@pytest.mark.parametrize("text,is_error,status,marker", [
    ("Standards：通过\nSpec：阻断项待修复\nSTANDARDS_STATUS=pass\nSPEC_STATUS=block\nRUNTIME_STATUS=pending\nBLOCKERS=需求入口未覆盖\nREVIEW_STATUS=completed", False, "completed", _normalized_result("completed", {
        "standards_status": "pass", "spec_status": "block", "runtime_status": "pending",
        "blockers": "需求入口未覆盖", "review_status": "completed",
    }, True)),
    ("Standards：已检查\nSpec：检查中", False, "failed", None),
    ("STANDARDS_STATUS=pass\nSPEC_STATUS=pass\nRUNTIME_STATUS=pending\nBLOCKERS=none\nREVIEW_STATUS=completed", False, "failed", None),
    ("timed out after 360 seconds\nStandards：阶段输出", True, "timeout", _normalized_result("timeout")),
    ("connection error", True, "failed", _normalized_result("failed")),
    ("[门禁拦截] 次数限制", True, "blocked", None),
])
def test_reviewer_result_is_projected_from_pi_contract(text, is_error, status, marker):
    runtime = PiRuntime("item", "run", Project(id=1, name="测试", repo_path="/tmp"), "session", "review")
    runtime._event = Mock()
    runtime._handle_event({"type": "tool_execution_start", "toolName": "subagent", "toolCallId": "call", "args": {"agent": "reviewer", "task": "review"}})
    assert runtime._event.call_args.args[0] == "reviewer_started"
    reviewer = None if status == "blocked" else {
        "agent": "reviewer",
        "exitCode": 1 if status in {"timeout", "failed"} else 0,
        "stopReason": "error" if status in {"timeout", "failed"} else "stop",
        "errorMessage": "timed out after 360 seconds" if status == "timeout" else None,
        "messages": [{"role": "assistant", "content": [{"type": "text", "text": text}]}],
    }
    content = [*([{"type": "text", "text": text}] if text else []), *([{"type": "text", "text": marker}] if marker else [])]
    details = {"results": [reviewer]} if reviewer else {}
    runtime._handle_event({"type": "tool_execution_end", "toolName": "subagent", "toolCallId": "call", "isError": is_error, "durationMs": 360000, "result": {"content": content, "details": details}})
    kind, _, payload = runtime._event.call_args.args
    assert kind == f"reviewer_{status}"
    assert payload["run_id"] == "run"
    assert payload["tool_call_id"] == "call"
    assert payload["duration_ms"] == 360000
    assert payload["summary"].endswith(text)
    assert payload["status_source"] == "pi_normalized_result"
    assert payload["valid"] is (status == "completed")
    if status == "completed":
        assert payload["standards_status"] == "pass"
        assert payload["spec_status"] == "block"
        assert payload["runtime_status"] == "pending"
        assert payload["review_status"] == "completed"
        assert payload["blockers"] == "需求入口未覆盖"
    elif marker is None:
        assert payload["standards_status"] is None
    assert not runtime.reviewer_calls


@pytest.mark.parametrize(("message", "kind", "target", "audit_path"), [
    ("[Fuyun 写入完成] table:123；审计：/tmp/my work/audit.md", "fuyun_write_completed", "table:123", "/tmp/my work/audit.md"),
    ("[Fuyun 创建待回读] form:456；审计：/tmp/create.md", "fuyun_create_pending", "form:456", "/tmp/create.md"),
    ("[Fuyun 回读通过] table:789", "fuyun_readback_completed", "table:789", None),
])
def test_fuyun_notifications_are_structured_per_run(message, kind, target, audit_path):
    runtime = PiRuntime("item", "run", Project(id=1, name="测试", repo_path="/tmp"), "session", "write")
    runtime._event = Mock()

    runtime._handle_event({"type": "extension_ui_request", "method": "notify", "message": message})

    event_kind, event_message, payload = runtime._event.call_args.args
    assert event_kind == kind
    assert event_message == message
    assert payload == {"run_id": "run", "target": target, "audit_path": audit_path, "source": "pi_notification"}


def test_non_reviewer_tool_result_records_only_timing():
    runtime = PiRuntime("item", "run", Project(id=1, name="测试", repo_path="/tmp"), "session", "review")
    runtime._event = Mock()
    runtime._handle_event({"type": "tool_execution_start", "toolName": "subagent", "toolCallId": "call", "args": {"agent": "scout", "task": "investigate"}})
    runtime._event.reset_mock()
    runtime._handle_event({"type": "tool_execution_end", "toolCallId": "call", "isError": False, "result": {"content": []}})
    kind, _, payload = runtime._event.call_args.args
    assert kind == "tool_finished"
    assert payload["tool"] == "subagent"
    assert payload["roles"] == ["scout"]
    assert not runtime.tool_timings


def test_indirect_script_write_records_delivery_phase_without_command_or_contents(tmp_path):
    package = tmp_path / "package"
    package.mkdir()
    result_file = package / CONTRACT["work_package"]["result_file"]
    result_file.write_text('{}')
    runtime = PiRuntime("item", "run", Project(id=1, name="test", repo_path=str(tmp_path)), "session", "finish", "delivery", str(package))
    runtime._event = Mock()
    runtime._handle_event({"type": "tool_execution_start", "toolName": "bash", "toolCallId": "call", "args": {"command": "python /tmp/custom-close.py --private secret"}})
    runtime._handle_event({"type": "message_end", "message": {"role": "assistant", "durationMs": 2000, "content": [
        {"type": "toolCall", "id": "call", "name": "bash", "arguments": {"command": "python /tmp/custom-close.py --private secret"}}]}})
    assert runtime._event.call_args.args[2]["tool_call_ids"] == ["call"]
    result_file.write_text('{"private":"secret"}')
    runtime._handle_event({"type": "tool_execution_end", "toolCallId": "call", "result": {"content": []}})
    kind, _, payload = runtime._event.call_args.args
    assert kind == "tool_finished" and payload["phase"] == "delivery"
    assert payload["timing_version"] == 2
    assert "secret" not in json.dumps([call.args for call in runtime._event.call_args_list])
    assert not runtime.delivery_states


def test_other_agent_success_cannot_mask_reviewer_timeout():
    runtime = PiRuntime("item", "run", Project(id=1, name="测试", repo_path="/tmp"), "session", "review")
    runtime._event = Mock()
    runtime._handle_event({"type": "tool_execution_start", "toolName": "subagent", "toolCallId": "call", "args": {"tasks": [{"agent": "reviewer", "task": "review"}, {"agent": "scout", "task": "investigate"}]}})
    runtime._handle_event({"type": "tool_execution_end", "toolCallId": "call", "isError": False, "result": {
        "content": [{"type": "text", "text": _normalized_result("timeout")}],
        "details": {"results": [{"agent": "reviewer", "exitCode": 1, "errorMessage": "timed out after 360 seconds", "messages": []}]},
    }})
    assert runtime._event.call_args.args[0] == "reviewer_timeout"
