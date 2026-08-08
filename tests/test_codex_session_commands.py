from fastapi import BackgroundTasks

from services.command_service import handle_wechat_command
from services.state_service import set_agent_session


class DummyDB:
    pass


def test_codex_session_commands():
    user = "filehelper"
    set_agent_session("codex", user, None)
    try:
        result = handle_wechat_command(user, "/codex session", DummyDB(), BackgroundTasks())
        assert "未建立" in result.content

        result = handle_wechat_command(user, "/codex resume abc", DummyDB(), BackgroundTasks())
        assert "abc" in result.content

        result = handle_wechat_command(user, "/codex session", DummyDB(), BackgroundTasks())
        assert "abc" in result.content

        result = handle_wechat_command(user, "/codex new", DummyDB(), BackgroundTasks())
        assert "已重置" in result.content
    finally:
        set_agent_session("codex", user, None)
