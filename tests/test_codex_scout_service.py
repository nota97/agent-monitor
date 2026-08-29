from pathlib import Path
from types import SimpleNamespace
import json

from models.workbench import Project, WorkItem
from services import codex_scout_service


def test_codex_escalation_uses_read_only_ephemeral_command(tmp_path, monkeypatch):
    config = SimpleNamespace(
        codex_escalation_enabled=True,
        codex_bin="/opt/codex",
        codex_node_bin="/opt/node22/bin",
        codex_escalation_timeout_seconds=30,
    )
    monkeypatch.setattr(codex_scout_service, "get_settings", lambda: SimpleNamespace(workbench=config))
    monkeypatch.setattr(codex_scout_service, "ESCALATION_OUTPUT_DIR", tmp_path / "escalations")
    called = {}

    def fake_run(command, **kwargs):
        called["command"] = command
        called["kwargs"] = kwargs
        output_path = Path(command[command.index("--output-last-message") + 1])
        output_path.write_text("只读调查结论", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(codex_scout_service.subprocess, "run", fake_run)
    project = Project(name="Demo", repo_path=str(tmp_path))
    item = WorkItem(id="scout-1", project_id=1, title="排查接口")

    result = codex_scout_service.run_codex_escalation(item, project, "首次复核驳回")

    assert result and result.summary == "只读调查结论"
    assert ["--sandbox", "read-only"] == called["command"][2:4]
    assert "--ephemeral" in called["command"]
    assert "--skip-git-repo-check" in called["command"]
    assert called["kwargs"]["cwd"] == str(tmp_path)
    assert called["kwargs"]["env"]["PATH"].startswith("/opt/node22/bin")


def test_codex_escalation_failure_does_not_raise(tmp_path, monkeypatch):
    config = SimpleNamespace(codex_escalation_enabled=True, codex_bin="codex", codex_node_bin=None, codex_escalation_timeout_seconds=30)
    monkeypatch.setattr(codex_scout_service, "get_settings", lambda: SimpleNamespace(workbench=config))
    monkeypatch.setattr(codex_scout_service.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout="", stderr="not logged in"))
    project = Project(name="Demo", repo_path=str(tmp_path))
    item = WorkItem(id="scout-2", project_id=1, title="排查接口")

    result = codex_scout_service.run_codex_escalation(item, project, "首次复核驳回")

    assert result and result.error == "Codex 协助诊断失败：not logged in"


def test_review_escalation_uses_rclaude_from_global_config(tmp_path, monkeypatch):
    config = SimpleNamespace(
        codex_escalation_enabled=True,
        review_escalation_executor="rclaude",
        rclaude_bin="/opt/rclaude",
        codex_escalation_timeout_seconds=30,
    )
    monkeypatch.setattr(codex_scout_service, "get_settings", lambda: SimpleNamespace(workbench=config))
    monkeypatch.setattr(codex_scout_service, "ESCALATION_OUTPUT_DIR", tmp_path / "escalations")
    called = {}

    def fake_run(command, **kwargs):
        called["command"] = command
        called["kwargs"] = kwargs
        return SimpleNamespace(
            returncode=0,
            stderr="",
            stdout="\n".join(
                [
                    "rclaude: proxy ready",
                    json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "根因在接口参数映射"}]}}),
                    json.dumps({"type": "result", "is_error": False, "result": "根因在接口参数映射\n建议补充空值验证"}),
                ]
            ),
        )

    monkeypatch.setattr(codex_scout_service.subprocess, "run", fake_run)
    project = Project(name="Demo", repo_path=str(tmp_path))
    item = WorkItem(id="scout-rclaude", project_id=1, title="排查接口")

    result = codex_scout_service.run_review_escalation(item, project, "首次复核驳回")

    assert result and result.summary == "根因在接口参数映射\n建议补充空值验证"
    assert called["command"] == ["/opt/rclaude", "--workbench"]
    assert "首次复核驳回" in called["kwargs"]["input"]
    assert result.artifact_path and result.artifact_path.read_text(encoding="utf-8") == result.summary
