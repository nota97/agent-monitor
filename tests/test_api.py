import os

from fastapi.testclient import TestClient

os.environ["AGENT_MONITOR_TESTING"] = "1"

from app import app
from models.workbench import Project


def test_health():
    with TestClient(app) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_workbench_page_and_snapshot():
    with TestClient(app) as client:
        page = client.get("/workbench")
        snapshot = client.get("/api/workbench")
        static = client.get("/static/workbench.css")
        script = client.get("/static/workbench.js")
    assert page.status_code == 200
    assert "Agent Workbench" in page.text
    assert snapshot.status_code == 200
    assert set(snapshot.json()) == {"projects", "items", "counts"}
    assert static.status_code == 200
    assert script.status_code == 200
    assert page.text.count('class="form-error"') == 2
    assert "workbench.js?v=20261113-reviewer-option" in page.text
    assert "workbench.css?v=20261113-report-refresh-footer" in page.text
    assert "让任务自己向前走" not in page.text
    assert 'id="selectedProjectName"' in page.text
    assert 'id="createFromTemplate"' in page.text
    assert 'name="directory_name"' in page.text
    assert 'name="project_type"' in page.text
    assert 'name="module_key"' in page.text
    assert 'name="mode"' in page.text
    assert 'name="executor"' in page.text
    assert "rClaude（远端只读排查）" in page.text
    assert "填写 Redmine 编号时作为补充说明" in page.text
    assert "用户补充说明" in script.text
    assert "event.currentTarget.reset" not in script.text
    assert "window.prompt" not in script.text
    assert 'id="reviewFeedback"' in script.text
    assert 'id="reviewImageInput"' in script.text
    assert "请填写本次实际工时" not in script.text
    assert 'id="resolutionHours" type="number" min="0.1" max="24" step="0.1"' in script.text
    assert 'id="resolutionNotes" rows="2"' in script.text
    assert "可选补充一句 Redmine 说明" in script.text
    assert 'id="resolveRedmine"' in script.text
    assert "resolve_redmine: resolveRedmine" in script.text
    assert 'id="commitAndPush"' in script.text
    assert "commit_and_push: commitAndPush" in script.text
    assert "workItemSupplement" in script.text
    assert "/supplement" in script.text
    assert "完成任务，保留 Redmine 状态" in script.text
    assert 'data-pi-action="reload"' in script.text
    assert 'data-pi-action="restart"' in script.text
    assert 'data-pi-action="new-session"' in script.text
    assert 'data-report-refresh="${item.id}"' in script.text
    assert "/review/refresh" in script.text
    assert 'target.dataset.piAction === "new-session"' in script.text
    assert "data-redmine-retry" in script.text
    assert "pi --session" in script.text
    assert "function renderSelectedProject()" in script.text
    assert "projectOrderStorageKey" in script.text
    assert "/api/workbench/projects/template" in script.text
    assert "function updateProjectFormMode()" in script.text
    assert "function updateTaskModeDefault()" in script.text
    assert "function updateTaskExecutor()" in script.text
    assert "function formatRequestError(detail)" in script.text
    assert 'maxlength="500000"' in script.text
    assert 'draggable="true"' in script.text
    assert "项目排序已保存" in script.text
    assert "function moduleHtml(item)" in script.text
    assert "data-column-toggle" in script.text
    assert "function renderDescription(item)" in script.text
    assert "signature === state.boardSignature" in script.text
    assert script.text.index("${actionHtml(item)}") < script.text.index("Agent 完成报告")
    assert script.text.index("Agent 完成报告") < script.text.index("任务说明")
    assert script.text.index("执行记录") < script.text.index("${sessionHtml(item)}")
    assert script.text.index("${sessionHtml(item)}") < script.text.index("${moduleHtml(item)}")


def test_workbench_rejects_non_local_client():
    with TestClient(app, client=("192.168.1.20", 50000)) as client:
        response = client.get("/api/workbench")
    assert response.status_code == 403


def test_template_project_creation_endpoint(monkeypatch):
    calls = []
    project = Project(id=1, name="Demo", repo_path="/tmp/Demo", color="#0a84ff", active=True)

    def create_from_template(_db, payload):
        calls.append(payload)
        return project

    monkeypatch.setattr("api.workbench.create_project_from_template", create_from_template)
    with TestClient(app) as client:
        response = client.post("/api/workbench/projects/template", json={"name": "中文项目", "directory_name": "demo", "project_type": "fuyun"})

    assert response.status_code == 200
    assert response.json()["repo_path"] == "/tmp/Demo"
    assert calls[0].directory_name == "demo"
    assert calls[0].project_type == "fuyun"


def test_legacy_agent_task_api_is_not_exposed():
    with TestClient(app) as client:
        response = client.post("/api/tasks", json={"agent": "codex", "prompt": "test"})
    assert response.status_code == 404


def test_pi_runtime_actions(monkeypatch):
    calls = []
    monkeypatch.setattr("api.workbench.reload_pi_resources", lambda item_id: calls.append(("reload", item_id)))
    monkeypatch.setattr("api.workbench.restart_pi_runtime", lambda item_id: calls.append(("restart", item_id)))
    monkeypatch.setattr("api.workbench.restart_pi_in_new_session", lambda item_id: calls.append(("new-session", item_id)))

    with TestClient(app) as client:
        reload_response = client.post("/api/workbench/items/item-1/pi/reload", json={})
        restart_response = client.post("/api/workbench/items/item-1/pi/restart", json={})
        new_session_response = client.post("/api/workbench/items/item-1/pi/new-session", json={})

    assert reload_response.status_code == 200
    assert restart_response.status_code == 200
    assert new_session_response.status_code == 200
    assert calls == [("reload", "item-1"), ("restart", "item-1"), ("new-session", "item-1")]


def test_refresh_review_report_endpoint(monkeypatch):
    calls = []
    monkeypatch.setattr("api.workbench.refresh_review_report", lambda item_id: calls.append(item_id) or True)

    with TestClient(app) as client:
        response = client.post("/api/workbench/items/item-1/review/refresh", json={})

    assert response.status_code == 200
    assert response.json() == {"success": True, "updated": True}
    assert calls == ["item-1"]


def test_wechat_help_command():
    with TestClient(app) as client:
        response = client.post("/api/wechat/command", json={"user_id": "filehelper", "command": "帮助"})
    assert response.status_code == 200
    data = response.json()
    assert data["type"] == "text"
    assert "状态" in data["content"]


def test_wechat_rejects_unlisted_user():
    with TestClient(app) as client:
        response = client.post("/api/wechat/command", json={"user_id": "unknown", "command": "帮助"})
    assert response.status_code == 200
    assert "无权限" in response.json()["content"]
