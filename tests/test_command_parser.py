from fastapi import BackgroundTasks

from services.command_service import handle_wechat_command
from services.state_service import get_agent_session, get_work_dir, set_agent_session, set_work_dir


class DummyDB:
    pass


def test_help_command():
    result = handle_wechat_command("filehelper", "帮助", DummyDB(), BackgroundTasks())
    assert result.type == "text"
    assert "状态" in result.content


def test_unknown_command():
    result = handle_wechat_command("filehelper", "不存在", DummyDB(), BackgroundTasks())
    assert "未知命令" in result.content


def test_dir_command_sets_work_dir(tmp_path):
    old = get_work_dir()
    user = "filehelper"
    set_agent_session("claude", user, "old-session")
    set_agent_session("codex", user, "old-session")
    try:
        result = handle_wechat_command(user, f"/dir {tmp_path}", DummyDB(), BackgroundTasks())
        assert result.type == "text"
        assert "已设置" in result.content
        assert get_work_dir() == tmp_path.resolve()
        assert get_agent_session("claude", user) is None
        assert get_agent_session("codex", user) is None
    finally:
        set_work_dir(str(old) if old else None)
        set_agent_session("claude", user, None)
        set_agent_session("codex", user, None)
