from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import requests

from logger import logger
from settings import get_settings
from providers.telegram_text import split_telegram_text


def _redact_error(exc: Exception) -> str:
    text = str(exc)
    token = get_settings().telegram.bot_token or os.getenv("TELEGRAM_BOT_TOKEN") or ""
    if token:
        text = text.replace(token, "<telegram-token>")
    return text


def _ensure_proxy_environment() -> None:
    if any(os.getenv(name) for name in ("https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY")):
        return
    if sys.platform != "darwin":
        return
    try:
        result = subprocess.run(["/usr/sbin/scutil", "--proxy"], capture_output=True, text=True, timeout=5, check=True)
    except (OSError, subprocess.SubprocessError):
        return
    values = dict(re.findall(r"^\s*(HTTPSEnable|HTTPSProxy|HTTPSPort)\s*:\s*(\S+)\s*$", result.stdout, re.MULTILINE))
    if values.get("HTTPSEnable") != "1" or not values.get("HTTPSProxy") or not values.get("HTTPSPort"):
        return
    proxy = f"http://{values['HTTPSProxy']}:{values['HTTPSPort']}"
    os.environ["http_proxy"] = proxy
    os.environ["https_proxy"] = proxy
    os.environ.setdefault("no_proxy", "127.0.0.1,localhost")
    logger.info("Telegram provider using macOS system proxy {}:{}", values["HTTPSProxy"], values["HTTPSPort"])


def _curl_url_config(url: str) -> str:
    return f'url = "{url}"\n'


class TelegramProvider:
    def __init__(self) -> None:
        _ensure_proxy_environment()
        settings = get_settings()
        self.token = os.getenv("TELEGRAM_BOT_TOKEN") or settings.telegram.bot_token
        if not self.token:
            raise RuntimeError("请先配置 TELEGRAM_BOT_TOKEN 或 config.yaml telegram.bot_token")

        self.api_base = os.getenv("AGENT_MONITOR_API") or f"http://127.0.0.1:{settings.app.port}"
        self.allowed_chat_ids = {str(item) for item in settings.telegram.allowed_chat_ids}
        self.telegram_base = f"https://api.telegram.org/bot{self.token}"
        self.offset = 0

    def run(self) -> None:
        logger.info("Telegram provider started")
        while True:
            try:
                for update in self._get_updates():
                    self._handle_update(update)
            except Exception as exc:
                logger.warning("Telegram provider error: {}", _redact_error(exc))
                time.sleep(3)

    def _get_updates(self) -> list[dict[str, Any]]:
        result = subprocess.run(
            [
                "curl",
                "--retry", "2",
                "--retry-all-errors",
                "--retry-delay", "1",
                "--retry-max-time", "45",
                "--connect-timeout", "10",
                "--max-time", "40",
                "--fail-with-body",
                "--silent",
                "--show-error",
                "--get",
                "--data-urlencode", f"offset={self.offset}",
                "--data-urlencode", "timeout=30",
                "--data-urlencode", 'allowed_updates=["message"]',
                "--config", "-",
            ],
            input=_curl_url_config(f"{self.telegram_base}/getUpdates"),
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode != 0:
            raise RuntimeError(_redact_error(RuntimeError(result.stderr.strip())))
        payload = json.loads(result.stdout)
        if not payload.get("ok"):
            raise RuntimeError(payload)
        return payload.get("result", [])

    def _handle_update(self, update: dict[str, Any]) -> None:
        self.offset = max(self.offset, int(update["update_id"]) + 1)
        message = update.get("message") or {}
        chat = message.get("chat") or {}
        chat_id = str(chat.get("id"))
        text = (message.get("text") or "").strip()
        if not chat_id or not text:
            return

        logger.info("Telegram message chat_id={} text={}", chat_id, text)
        if text == "/id":
            self._send_text(chat_id, f"chat_id: {chat_id}")
            return

        if self.allowed_chat_ids and chat_id not in self.allowed_chat_ids:
            self._send_text(chat_id, f"无权限\nchat_id: {chat_id}\n请加入 config.yaml telegram.allowed_chat_ids")
            return

        if not self.allowed_chat_ids:
            self._send_text(chat_id, f"请先配置白名单\nchat_id: {chat_id}\n将它加入 config.yaml telegram.allowed_chat_ids")
            return

        if self._handle_block_command(chat_id, text):
            return

        if self._handle_review_command(chat_id, text):
            return

        if text == "截图":
            for index, item in enumerate(self._capture_screens(), start=1):
                self._send_document(chat_id, Path(item["path"]), f"屏幕 {index} 原图")
            return

        result = self._call_agent_monitor(chat_id, text)
        if result.get("type") == "image" and result.get("path"):
            if text in {"claude截图", "codex截图", "chrome截图", "cursor截图"}:
                self._send_photo(chat_id, result["path"], text)
            elif text.endswith("截图") and text != "截图":
                self._send_document(chat_id, Path(result["path"]), result.get("content") or "截图原图")
            else:
                self._send_photo(chat_id, result["path"], result.get("content") or "图片")
        else:
            self._send_text(chat_id, result.get("content") or "空响应")

    def _handle_block_command(self, chat_id: str, text: str) -> bool:
        if text == "/blocks":
            try:
                response = requests.get(f"{self.api_base}/api/workbench", timeout=20)
                response.raise_for_status()
                items = response.json().get("items", [])
            except requests.RequestException as exc:
                self._send_text(chat_id, f"读取阻塞任务失败：{_redact_error(exc)}")
                return True
            blocked = [item for item in items if item.get("blocker")]
            if not blocked:
                self._send_text(chat_id, "当前没有待处理的阻塞任务")
                return True
            lines = ["⏸ 待处理阻塞任务"]
            for item in blocked:
                blocker = item["blocker"]
                lines.extend(
                    [
                        "",
                        f"任务：{item.get('title', '未命名任务')}",
                        f"原因：{blocker.get('title', '需要确认')}",
                    ]
                )
                if blocker.get("message"):
                    lines.append(f"具体内容：{blocker['message']}")
                lines.extend(
                    [
                        f"允许：/block {blocker['id']} allow",
                        f"拒绝：/block {blocker['id']} reject <原因>",
                    ]
                )
            self._send_text(chat_id, "\n".join(lines))
            return True
        if not text.startswith("/block "):
            return False
        parts = text.split(maxsplit=3)
        if len(parts) < 3:
            self._send_text(chat_id, "用法：/block <阻塞ID> allow [处理说明] 或 /block <阻塞ID> reject <原因>")
            return True
        blocker_id, action = parts[1], parts[2].lower()
        value = parts[3].strip() if len(parts) == 4 else None
        if action in {"allow", "approve", "允许"}:
            approved = True
        elif action in {"reject", "拒绝"}:
            approved = False
        else:
            self._send_text(chat_id, "操作只能是 allow 或 reject")
            return True
        try:
            response = requests.post(
                f"{self.api_base}/api/workbench/blockers/{blocker_id}/respond",
                json={"approved": approved, "value": value},
                timeout=20,
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            detail = ""
            if exc.response is not None:
                detail = exc.response.json().get("detail", "")
            self._send_text(chat_id, f"阻塞处理失败：{detail or _redact_error(exc)}")
            return True
        result = "已允许，Pi 将继续执行" if approved else "已拒绝，Pi 将停止当前操作"
        self._send_text(chat_id, f"✅ 阻塞已处理\n{result}")
        return True

    def _handle_review_command(self, chat_id: str, text: str) -> bool:
        if text == "/reviews":
            try:
                response = requests.get(f"{self.api_base}/api/workbench", timeout=20)
                response.raise_for_status()
                items = response.json().get("items", [])
            except requests.RequestException as exc:
                self._send_text(chat_id, f"读取待复核任务失败：{_redact_error(exc)}")
                return True
            reviews = [item for item in items if item.get("status") in {"review", "sync_failed"}]
            if not reviews:
                self._send_text(chat_id, "当前没有待复核任务")
                return True
            lines = ["📝 待复核任务"]
            for item in reviews:
                summary = item.get("result_summary") or item.get("review", {}).get("summary") or "暂无完成摘要"
                lines.extend(
                    [
                        "",
                        f"任务：{item.get('title', '未命名任务')}",
                        f"ID：{item['id']}",
                        f"摘要：{_truncate(summary, 700)}",
                        *( [f"失败原因：{_truncate(item['error'], 400)}"] if item.get("error") else [] ),
                        f"详情：/review {item['id']}",
                    ]
                )
            self._send_text(chat_id, "\n".join(lines))
            return True

        if not text.startswith("/review "):
            return False
        item_id = text.removeprefix("/review ").strip()
        if not item_id:
            self._send_text(chat_id, "用法：/review <任务ID>")
            return True
        try:
            response = requests.get(f"{self.api_base}/api/workbench/items/{item_id}", timeout=20)
            response.raise_for_status()
            item = response.json()
        except requests.RequestException as exc:
            detail = ""
            if exc.response is not None:
                try:
                    detail = str(exc.response.json().get("detail", ""))
                except ValueError:
                    detail = exc.response.text[:300]
            self._send_text(chat_id, f"读取复核详情失败：{detail or _redact_error(exc)}")
            return True
        if item.get("status") not in {"review", "sync_failed"}:
            self._send_text(chat_id, f"任务当前状态为 {item.get('status', '未知')}，不在待复核列表")
            return True
        files = item.get("changed_files") or []
        lines = [
            f"📝 待复核：{item.get('title', '未命名任务')}",
            f"任务ID：{item['id']}",
            "",
            "完成报告：",
            _truncate(item.get("result_summary") or "暂无完成摘要", 3500),
        ]
        if item.get("error"):
            lines.extend(["", "失败原因：", _truncate(item["error"], 1200)])
        if item.get("diff_summary"):
            lines.extend(_diff_summary_lines(item["diff_summary"]))
        if files:
            lines.extend(["", f"改动文件（{len(files)} 个）：", _truncate("\n".join(files), 1200)])
        self._send_text(chat_id, "\n".join(lines))
        return True

    def _capture_screens(self) -> list[dict[str, Any]]:
        response = requests.post(f"{self.api_base}/api/screenshot/screens", timeout=120)
        response.raise_for_status()
        return response.json()

    def _call_agent_monitor(self, chat_id: str, command: str) -> dict[str, Any]:
        response = requests.post(
            f"{self.api_base}/api/wechat/command",
            json={"user_id": f"tg:{chat_id}", "command": command},
            timeout=60,
        )
        response.raise_for_status()
        return response.json()

    def _send_text(self, chat_id: str, text: str) -> None:
        for chunk in split_telegram_text(text):
            result = subprocess.run(
                [
                    "curl",
                    "--retry", "3",
                    "--retry-all-errors",
                    "--retry-delay", "1",
                    "--retry-max-time", "45",
                    "--connect-timeout", "10",
                    "--max-time", "30",
                    "--fail-with-body",
                    "--silent",
                    "--show-error",
                    "--data-urlencode", f"chat_id={chat_id}",
                    "--data-urlencode", f"text={chunk}",
                    "--config", "-",
                ],
                input=_curl_url_config(f"{self.telegram_base}/sendMessage"),
                capture_output=True,
                text=True,
                timeout=60,
            )
            if result.returncode != 0:
                raise RuntimeError(_redact_error(RuntimeError(result.stderr.strip())))

    def _send_photo(self, chat_id: str, path: str, caption: str) -> None:
        file_path = Path(path)
        if not file_path.exists():
            self._send_text(chat_id, f"图片不存在: {path}")
            return

        photo_path = self._make_telegram_preview(file_path)
        result = subprocess.run(
            [
                "curl",
                "--retry", "3",
                "--retry-all-errors",
                "--retry-delay", "1",
                "--retry-max-time", "45",
                "--connect-timeout", "10",
                "--max-time", "30",
                "--fail-with-body",
                "--silent",
                "--show-error",
                "--form", f"chat_id={chat_id}",
                "--form", f"caption={caption[:1000]}",
                "--form", f"photo=@{photo_path};type=image/jpeg",
                "--config", "-",
            ],
            input=_curl_url_config(f"{self.telegram_base}/sendPhoto"),
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode != 0:
            logger.warning("sendPhoto 失败: {}", _redact_error(RuntimeError(result.stderr.strip())))
            self._send_text(chat_id, "截图生成成功，但图片发送失败，请重试截图命令")

    def _make_telegram_preview(self, file_path: Path) -> Path:
        preview_path = file_path.with_name(f"telegram-{file_path.stem}.jpg")
        try:
            info = subprocess.run(
                ["sips", "-g", "pixelWidth", "-g", "pixelHeight", str(file_path)],
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout
            dimensions = [int(line.split(":")[-1].strip()) for line in info.splitlines() if "pixel" in line]
            resize = ["-Z", "1600"] if dimensions and max(dimensions) > 1600 else []
            subprocess.run(
                ["sips", "-s", "format", "jpeg", "-s", "formatOptions", "65", *resize, str(file_path), "--out", str(preview_path)],
                check=True,
                capture_output=True,
                timeout=30,
            )
            if preview_path.exists() and preview_path.stat().st_size > 0:
                return preview_path
        except Exception as exc:
            logger.warning("生成 Telegram 预览图失败，发送原图: {}", _redact_error(exc))
        return file_path

    def _send_document(self, chat_id: str, file_path: Path, caption: str) -> None:
        with file_path.open("rb") as file:
            response = requests.post(
                f"{self.telegram_base}/sendDocument",
                data={"chat_id": chat_id, "caption": caption[:1000]},
                files={"document": file},
                timeout=60,
            )
        response.raise_for_status()


def _truncate(value: object, limit: int) -> str:
    text = str(value).strip()
    return text if len(text) <= limit else f"{text[:limit]}…"


_LARGE_CHANGE_LINES = 300


def _diff_change_lines(diff_summary: str) -> int:
    total = 0
    for insertions, deletions in re.findall(r"(\d+) insertions?\(\+\)|(\d+) deletions?\(-\)", diff_summary):
        total += int(insertions or 0) + int(deletions or 0)
    return total


def _diff_summary_lines(diff_summary: object) -> list[str]:
    text = str(diff_summary).strip()
    lines = ["", "代码变更：", _truncate(text, 1200)]
    if len(text) > 1200:
        tail = text.splitlines()[-1].strip()
        if re.search(r"\d+ files? changed", tail):
            lines.append(f"[代码变更摘要已截断；全部改动：{tail}]")
        else:
            lines.append("[代码变更摘要已截断，完整内容见工作台]")
    changed = _diff_change_lines(text)
    if changed > _LARGE_CHANGE_LINES:
        lines.append(f"⚠️ 改动较大（±{changed} 行），建议到工作台网页复核完整 diff")
    return lines


if __name__ == "__main__":
    TelegramProvider().run()
