from __future__ import annotations

import os
import subprocess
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


class TelegramProvider:
    def __init__(self) -> None:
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
        response = requests.get(
            f"{self.telegram_base}/getUpdates",
            params={"offset": self.offset, "timeout": 30, "allowed_updates": '["message"]'},
            timeout=35,
        )
        response.raise_for_status()
        payload = response.json()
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

        if text == "截图":
            for index, item in enumerate(self._capture_screens(), start=1):
                self._send_document(chat_id, Path(item["path"]), f"屏幕 {index} 原图")
            return

        result = self._call_agent_monitor(chat_id, text)
        if result.get("type") == "image" and result.get("path"):
            if text in {"claude截图", "codex截图", "chrome截图", "cursor截图"}:
                parts = self._split_image_vertical(Path(result["path"]))
                self._send_document(chat_id, parts[-1], text)
            elif text.endswith("截图") and text != "截图":
                self._send_document(chat_id, Path(result["path"]), result.get("content") or "截图原图")
            else:
                self._send_photo(chat_id, result["path"], result.get("content") or "图片")
        else:
            self._send_text(chat_id, result.get("content") or "空响应")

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
            response = requests.post(
                f"{self.telegram_base}/sendMessage",
                json={"chat_id": chat_id, "text": chunk},
                timeout=20,
            )
            response.raise_for_status()

    def _send_photo(self, chat_id: str, path: str, caption: str) -> None:
        file_path = Path(path)
        if not file_path.exists():
            self._send_text(chat_id, f"图片不存在: {path}")
            return

        photo_path = self._make_telegram_preview(file_path)
        try:
            with photo_path.open("rb") as file:
                response = requests.post(
                    f"{self.telegram_base}/sendPhoto",
                    data={"chat_id": chat_id, "caption": caption[:1000]},
                    files={"photo": file},
                    timeout=60,
                )
            response.raise_for_status()
        except requests.HTTPError:
            logger.warning("sendPhoto 失败，改用 sendDocument: {} {}", response.status_code, response.text[:500])
            self._send_document(chat_id, file_path, caption)

    def _split_image_vertical(self, file_path: Path) -> list[Path]:
        try:
            info = subprocess.run(
                ["sips", "-g", "pixelHeight", str(file_path)],
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout
            height = int([line for line in info.splitlines() if "pixelHeight" in line][0].split(":")[-1].strip())
            half = height // 2
            top = file_path.with_name(f"{file_path.stem}-top.png")
            bottom = file_path.with_name(f"{file_path.stem}-bottom.png")
            subprocess.run(["sips", "-c", str(half), "99999", str(file_path), "--out", str(top)], check=True, capture_output=True, timeout=30)
            subprocess.run(["sips", "-c", str(height - half), "99999", "--cropOffset", str(half), "0", str(file_path), "--out", str(bottom)], check=True, capture_output=True, timeout=30)
            if top.exists() and bottom.exists():
                return [top, bottom]
        except Exception as exc:
            logger.warning("拆分截图失败，发送原图: {}", _redact_error(exc))
        return [file_path]

    def _make_telegram_preview(self, file_path: Path) -> Path:
        preview_path = file_path.with_name(f"telegram-{file_path.stem}.jpg")
        try:
            subprocess.run(
                ["sips", "-s", "format", "jpeg", "-s", "formatOptions", "85", "-Z", "4096", str(file_path), "--out", str(preview_path)],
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


if __name__ == "__main__":
    TelegramProvider().run()
