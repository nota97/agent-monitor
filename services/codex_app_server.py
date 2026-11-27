from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import time
from collections import deque

from services.codex_scout_service import _codex_environment, _codex_executable


class CodexAppServer:
    """One stdio connection to the current user's local Codex store."""

    def __init__(self) -> None:
        self.process = None
        self.buffer = bytearray()
        self.notifications = deque()
        self.request_id = 0

    def __enter__(self):
        try:
            self.process = subprocess.Popen(
                [_codex_executable(), "app-server", "--listen", "stdio://"],
                env=_codex_environment(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self.request("initialize", {
                "clientInfo": {"name": "agent_monitor_workbench", "version": "0.1.0"},
            })
            self._send({"method": "initialized"})
        except Exception:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_exc) -> None:
        process = self.process
        if process is None:
            return
        process.stdin.close()
        try:
            process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=0.5)
            except ProcessLookupError:
                process.wait()
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
        finally:
            process.stdout.close()

    def _send(self, message: dict) -> None:
        self.process.stdin.write(json.dumps(message).encode() + b"\n")
        self.process.stdin.flush()

    def _receive(self, deadline: float, stopped=None) -> dict:
        while True:
            if stopped is not None and stopped.is_set():
                raise InterruptedError("工作台服务停止")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Codex App Server 响应超时")
            newline = self.buffer.find(b"\n")
            if newline >= 0:
                line = self.buffer[:newline]
                del self.buffer[:newline + 1]
                return json.loads(line)
            readable, _, _ = select.select([self.process.stdout], [], [], min(1, remaining))
            if readable:
                chunk = os.read(self.process.stdout.fileno(), 65536)
                if not chunk:
                    raise ConnectionError("Codex App Server 已断开")
                self.buffer.extend(chunk)

    def request(self, method: str, params: dict, stopped=None) -> dict:
        self.request_id += 1
        request_id = self.request_id
        self._send({"id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + 10
        while True:
            message = self._receive(deadline, stopped)
            if "method" in message:
                self._handle_message(message)
            elif message.get("id") == request_id:
                if "error" in message:
                    raise RuntimeError(message["error"].get("message") or f"Codex {method} 失败")
                return message["result"]

    def _handle_message(self, message: dict) -> None:
        if "id" in message:
            self._send({"id": message["id"], "error": {"code": -32601, "message": "此客户端仅支持非交互轮次"}})
        else:
            self.notifications.append(message)

    def open_thread(self, cwd: str, session_id: str | None, stopped) -> str:
        options = {"cwd": cwd, "sandbox": "workspace-write", "approvalPolicy": "never"}
        if session_id:
            result = self.request("thread/resume", {
                **options, "threadId": session_id, "excludeTurns": True,
            }, stopped)
        else:
            result = self.request("thread/start", {**options, "ephemeral": False}, stopped)
        return result["thread"]["id"]

    def start_turn(self, session_id: str, run_id: str, prompt: str, stopped) -> str:
        return self.request("turn/start", {
            "threadId": session_id,
            "clientUserMessageId": run_id,
            "input": [{"type": "text", "text": prompt, "text_elements": []}],
        }, stopped)["turn"]["id"]

    def set_thread_title(self, session_id: str, title: str, stopped) -> None:
        self.request("thread/name/set", {"threadId": session_id, "name": title}, stopped)

    def finish_turn(self, session_id: str, turn_id: str, timeout: float, stopped) -> tuple[str, str, str | None]:
        deadline = time.monotonic() + timeout
        final_text = ""
        while True:
            if not self.notifications:
                message = self._receive(deadline, stopped)
                if "method" in message:
                    self._handle_message(message)
                continue
            message = self.notifications.popleft()
            params = message.get("params", {})
            if params.get("threadId") != session_id:
                continue
            if message["method"] == "item/completed" and params.get("turnId") == turn_id:
                item = params["item"]
                if item["type"] == "agentMessage":
                    final_text = item.get("text", final_text)
            if message["method"] == "turn/completed" and params["turn"]["id"] == turn_id:
                turn = params["turn"]
                if not final_text:
                    replies = [item["text"] for item in turn["items"] if item["type"] == "agentMessage"]
                    final_text = replies[-1] if replies else ""
                return turn["status"], final_text, (turn.get("error") or {}).get("message")

    def read_history(self, session_id: str, cursor: str | None) -> dict:
        result = self.request("thread/turns/list", {
            "threadId": session_id, "limit": 12, "cursor": cursor, "itemsView": "full",
        })
        turns = []
        for turn in result["data"]:
            messages = []
            for item in turn["items"]:
                if item["type"] == "userMessage":
                    message = "\n".join(part["text"] for part in item["content"] if part["type"] == "text")
                    role = "user"
                elif item["type"] == "agentMessage":
                    message = item["text"]
                    role = "assistant"
                else:
                    continue
                if message:
                    messages.append({"id": item["id"], "role": role, "text": message})
            turns.append({"id": turn["id"], "status": turn["status"], "messages": messages})
        return {"turns": turns, "next_cursor": result.get("nextCursor")}
