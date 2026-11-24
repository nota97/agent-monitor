from types import SimpleNamespace

import pytest

import services.task_service as task_service
from services.task_service import create_task


class DummyDB:
    def add(self, obj):
        self.obj = obj

    def commit(self):
        pass

    def refresh(self, obj):
        pass


def test_create_task_rejects_dangerous_prompt():
    with pytest.raises(ValueError):
        create_task(DummyDB(), "claude", "sudo reboot", "filehelper")


def test_create_task_accepts_claude():
    task = create_task(DummyDB(), "claude", "分析订单模块", "filehelper")
    assert task.agent == "claude"
    assert task.status == "pending"


def test_create_task_accepts_codex():
    task = create_task(DummyDB(), "codex", "审查代码", "filehelper")
    assert task.agent == "codex"
    assert task.status == "pending"


def test_codex_command_uses_configured_binary_without_login_shell_path(monkeypatch, tmp_path):
    binary = tmp_path / "codex"
    binary.write_text("", encoding="utf-8")
    monkeypatch.delenv("CODEX_BIN", raising=False)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(
        task_service,
        "get_settings",
        lambda: SimpleNamespace(workbench=SimpleNamespace(codex_bin=str(binary))),
    )

    cmd = _build_agent_command("codex", "开始", "tg:test-build")

    assert cmd[0] == str(binary)

from services.state_service import get_work_dir, set_agent_session, set_work_dir
from services.task_service import _build_agent_command, _task_cwd


def test_codex_command_uses_resume_when_session_exists():
    requester = "tg:test-build"
    set_agent_session("codex", requester, "abc-session")
    try:
        cmd = _build_agent_command("codex", "继续", requester)
        assert cmd[0].endswith("codex")
        assert cmd[1:5] == ["-a", "never", "exec", "resume"]
        assert "abc-session" in cmd
    finally:
        set_agent_session("codex", requester, None)


def test_codex_command_creates_new_without_session():
    requester = "tg:test-build"
    set_agent_session("codex", requester, None)
    cmd = _build_agent_command("codex", "开始", requester)
    assert cmd[0].endswith("codex")
    assert cmd[1:4] == ["-a", "never", "exec"]
    assert "resume" not in cmd


def test_claude_command_uses_resume_when_session_exists():
    requester = "tg:test-build"
    set_agent_session("claude", requester, "abc-session")
    try:
        cmd = _build_agent_command("claude", "继续", requester)
        assert cmd[0].endswith("claude")
        assert cmd[1:4] == ["-p", "--resume", "abc-session"]
    finally:
        set_agent_session("claude", requester, None)


def test_claude_command_creates_new_without_session():
    requester = "tg:test-build"
    set_agent_session("claude", requester, None)
    cmd = _build_agent_command("claude", "开始", requester)
    assert cmd[0].endswith("claude")
    assert cmd[1:] == ["-p", "开始"]


def test_codex_resume_uses_configured_cwd(tmp_path):
    old = get_work_dir()
    try:
        set_work_dir(str(tmp_path))
        assert _task_cwd("codex") == str(tmp_path.resolve())
        assert _task_cwd("claude") == str(tmp_path.resolve())
    finally:
        set_work_dir(str(old) if old else None)
