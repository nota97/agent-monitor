from unittest.mock import Mock

import pytest

from models.workbench import Project
from services.pi_workbench_service import PiRuntime


@pytest.mark.parametrize("text,is_error,status", [
    ("Standards：通过\nSpec：阻断项待修复\nSTANDARDS_STATUS=pass\nSPEC_STATUS=block\nRUNTIME_STATUS=pending\nBLOCKERS=需求入口未覆盖\nREVIEW_STATUS=completed", False, "completed"),
    ("Standards：已检查\nSpec：检查中", False, "failed"),
    ("REVIEW_STATUS=completed", False, "failed"),
    ("timed out after 360 seconds\nStandards：阶段输出", True, "timeout"),
    ("connection error", True, "failed"),
    ("[门禁拦截] 次数限制", True, "blocked"),
])
def test_reviewer_execution_outcome_is_separate_from_task_completion(text, is_error, status):
    runtime = PiRuntime("item", "run", Project(id=1, name="测试", repo_path="/tmp"), "session", "review")
    runtime._event = Mock()
    runtime._handle_event({"type": "tool_execution_start", "toolName": "subagent", "toolCallId": "call", "args": {"agent": "reviewer", "task": "review"}})
    assert runtime._event.call_args.args[0] == "reviewer_started"
    runtime._handle_event({"type": "tool_execution_end", "toolName": "subagent", "toolCallId": "call", "isError": is_error, "durationMs": 360000, "result": {"content": [{"type": "text", "text": text}]}})
    kind, _, payload = runtime._event.call_args.args
    assert kind == f"reviewer_{status}"
    assert payload == {
        "run_id": "run",
        "tool_call_id": "call",
        "duration_ms": 360000,
        "summary": text,
        "status_source": "pi_tool_result_projection",
        "standards_status": "pass" if "STANDARDS_STATUS=pass" in text else None,
        "spec_status": "block" if "SPEC_STATUS=block" in text else None,
        "runtime_status": "pending" if "RUNTIME_STATUS=pending" in text else None,
        "review_status": "completed" if "REVIEW_STATUS=completed" in text else None,
        "blockers": "需求入口未覆盖" if "BLOCKERS=需求入口未覆盖" in text else None,
        "valid": status == "completed",
    }
    assert not runtime.reviewer_calls


@pytest.mark.parametrize(("message", "kind", "target", "audit_path"), [
    ("[Fuyun 写入完成] table:123；审计：/tmp/audit.md", "fuyun_write_completed", "table:123", "/tmp/audit.md"),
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


def test_other_agent_success_cannot_mask_reviewer_timeout():
    runtime = PiRuntime("item", "run", Project(id=1, name="测试", repo_path="/tmp"), "session", "review")
    runtime._event = Mock()
    runtime._handle_event({"type": "tool_execution_start", "toolName": "subagent", "toolCallId": "call", "args": {"tasks": [{"agent": "reviewer", "task": "review"}, {"agent": "scout", "task": "investigate"}]}})
    runtime._handle_event({"type": "tool_execution_end", "toolCallId": "call", "isError": False, "result": {
        "content": [{"type": "text", "text": "Standards：完成\nSpec：完成\nREVIEW_STATUS=completed"}],
        "details": {"results": [{"agent": "reviewer", "exitCode": 1, "errorMessage": "timed out after 360 seconds", "messages": []}]},
    }})
    assert runtime._event.call_args.args[0] == "reviewer_timeout"
