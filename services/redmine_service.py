from __future__ import annotations

import json
import selectors
import shlex
import subprocess
from pathlib import Path
from typing import Any

from settings import get_settings


class RedmineError(RuntimeError):
    pass


class RedmineMcpClient:
    def __init__(self, command: str | None = None, timeout: float = 60) -> None:
        self.command = command or get_settings().workbench.redmine_mcp_command
        self.timeout = timeout
        self.process: subprocess.Popen[str] | None = None
        self.next_id = 1

    def __enter__(self) -> RedmineMcpClient:
        command = shlex.split(self.command)
        if not command or not Path(command[0]).expanduser().exists():
            raise RedmineError(f"Redmine MCP 命令不存在: {self.command}")
        self.process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        self._request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "agent-workbench", "version": "1.0.0"},
            },
        )
        self._write({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return self

    def __exit__(self, *_: object) -> None:
        if self.process is None:
            return
        self.process.terminate()
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.kill()
        self.process = None

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = self._request("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError"):
            raise RedmineError(_content_text(result) or f"Redmine MCP 调用失败: {name}")
        return _content_payload(result)

    def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        request_id = self.next_id
        self.next_id += 1
        self._write({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        while True:
            response = self._read()
            if response.get("id") != request_id:
                continue
            if response.get("error"):
                error = response["error"]
                raise RedmineError(str(error.get("message") if isinstance(error, dict) else error))
            result = response.get("result")
            return result if isinstance(result, dict) else {}

    def _write(self, payload: dict[str, Any]) -> None:
        if self.process is None or self.process.stdin is None:
            raise RedmineError("Redmine MCP 未启动")
        self.process.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.process.stdin.flush()

    def _read(self) -> dict[str, Any]:
        if self.process is None or self.process.stdout is None:
            raise RedmineError("Redmine MCP 未启动")
        selector = selectors.DefaultSelector()
        selector.register(self.process.stdout, selectors.EVENT_READ)
        try:
            while True:
                if not selector.select(self.timeout):
                    raise RedmineError("Redmine MCP 请求超时")
                line = self.process.stdout.readline()
                if not line:
                    raise RedmineError("Redmine MCP 进程已退出")
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(payload, dict):
                    return payload
        finally:
            selector.close()


def _content_text(result: dict[str, Any]) -> str:
    content = result.get("content")
    if not isinstance(content, list):
        return ""
    return "\n".join(
        str(part.get("text", ""))
        for part in content
        if isinstance(part, dict) and part.get("type") == "text"
    )


def _content_payload(result: dict[str, Any]) -> dict[str, Any]:
    text = _content_text(result)
    if not text:
        return result
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return {"text": text}
    return payload if isinstance(payload, dict) else {"data": payload}


def fetch_issue(issue_id: int) -> dict[str, Any]:
    with RedmineMcpClient() as client:
        payload = client.call_tool("get_redmine_issue", {"issue_id": issue_id})
    issue = payload.get("issue") if isinstance(payload.get("issue"), dict) else payload
    return normalize_issue(issue_id, issue)


def fetch_attachment(attachment_id: int) -> Path:
    with RedmineMcpClient() as client:
        payload = client.call_tool("get_redmine_attachment", {"attachment_id": attachment_id})
    local_path = payload.get("local_path")
    path = Path(str(local_path)).expanduser() if local_path else None
    if path is None or not path.is_file():
        raise RedmineError("Redmine 附件下载后未返回有效文件")
    return path


def normalize_issue(issue_id: int, issue: dict[str, Any]) -> dict[str, Any]:
    project = issue.get("project") if isinstance(issue.get("project"), dict) else {}
    status = issue.get("status") if isinstance(issue.get("status"), dict) else {}
    priority = issue.get("priority") if isinstance(issue.get("priority"), dict) else {}
    attachments = issue.get("attachments") if isinstance(issue.get("attachments"), list) else []
    return {
        "id": int(issue.get("id") or issue_id),
        "subject": str(issue.get("subject") or f"Redmine #{issue_id}"),
        "description": str(issue.get("description") or ""),
        "project_id": str(project.get("identifier") or project.get("id") or ""),
        "project_name": str(project.get("name") or ""),
        "status": str(status.get("name") or issue.get("status_name") or ""),
        "priority": str(priority.get("name") or issue.get("priority_name") or ""),
        "attachments": attachments,
        "raw": issue,
    }


def resolve_issue(issue_id: int, notes: str, hours: float | None) -> dict[str, Any]:
    with RedmineMcpClient() as client:
        preview = client.call_tool("preview_resolve_redmine_issue", {"issue_id": issue_id})
        preview_token = preview.get("preview_token")
        if not isinstance(preview_token, str) or not preview_token:
            raise RedmineError("Redmine 预览未返回有效令牌")
        arguments = {
            "issue_id": issue_id,
            "resolution_notes": notes,
            "preview_token": preview_token,
            "confirmation": f"确认将 #{issue_id} 更新为已解决",
        }
        if hours is not None:
            arguments.update(hours=round(hours, 2), time_comments=notes)
        return client.call_tool(
            "resolve_redmine_issue",
            arguments,
        )
