from services.state_service import get_work_dir, set_work_dir


def test_work_dir_set_and_reset(tmp_path):
    old = get_work_dir()
    try:
        assert set_work_dir(str(tmp_path)) == tmp_path.resolve()
        assert get_work_dir() == tmp_path.resolve()
        assert set_work_dir("reset") is None
        assert get_work_dir() is None
    finally:
        set_work_dir(str(old) if old else None)

from services.state_service import get_agent_session, set_agent_session


def test_agent_session_set_and_reset():
    old = get_agent_session("codex", "tg:test")
    try:
        assert set_agent_session("codex", "tg:test", "session-1") == "session-1"
        assert get_agent_session("codex", "tg:test") == "session-1"
        assert set_agent_session("codex", "tg:test", None) is None
        assert get_agent_session("codex", "tg:test") is None
    finally:
        set_agent_session("codex", "tg:test", old)
