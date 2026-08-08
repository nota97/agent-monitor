from pathlib import Path

from services.log_service import read_tail


def test_read_tail():
    path = Path("logs/claude.log")
    path.parent.mkdir(exist_ok=True)
    path.write_text("1\n2\n3\n", encoding="utf-8")
    assert read_tail("claude", 2) == "2\n3\n"
