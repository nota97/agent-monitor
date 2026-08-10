from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent


class AppConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 18081
    timezone: str = "Asia/Shanghai"
    database_url: str = "sqlite:///./database/sqlite.db"


class WechatConfig(BaseModel):
    enabled: bool = True
    whitelist: list[str] = Field(default_factory=list)
    allow_file_helper: bool = True
    push_url: str | None = "http://127.0.0.1:18080/push"


class TelegramConfig(BaseModel):
    enabled: bool = False
    bot_token: str | None = None
    allowed_chat_ids: list[str] = Field(default_factory=list)


class ScreenshotConfig(BaseModel):
    path: str = "./screenshots"
    retention_days: int = 7
    provider: str = "snipaste"
    snipaste_path: str = "/Applications/Snipaste.app/Contents/MacOS/Snipaste"
    block_seconds: int = 10


class AgentConfig(BaseModel):
    display_name: str
    process_name: str
    window_app_name: str | None = None
    window_bundle_id: str | None = None
    log_path: str | None = None
    stuck_threshold_minutes: int = 5
    crop_ratio: list[float] | None = None


class SecurityConfig(BaseModel):
    forbidden_keywords: list[str] = Field(default_factory=list)


class WorkbenchConfig(BaseModel):
    enabled: bool = True
    pi_bin: str = "pi"
    poll_seconds: float = 2.0
    redmine_mcp_command: str = "/Users/gali/Documents/Codex/2026-07-17/code/outputs/redmine-mcp/run-redmine-mcp.zsh"
    codex_escalation_enabled: bool = True
    codex_escalation_rejection_threshold: int = 3
    codex_bin: str = "codex"
    codex_node_bin: str | None = None
    codex_escalation_timeout_seconds: int = 300
    review_image_retention_days: int = 30


class Settings(BaseModel):
    app: AppConfig = Field(default_factory=AppConfig)
    wechat: WechatConfig = Field(default_factory=WechatConfig)
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    screenshot: ScreenshotConfig = Field(default_factory=ScreenshotConfig)
    agent: dict[str, AgentConfig] = Field(default_factory=dict)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    workbench: WorkbenchConfig = Field(default_factory=WorkbenchConfig)

    def resolve_path(self, path: str) -> Path:
        target = Path(path)
        return target if target.is_absolute() else BASE_DIR / target


def _read_yaml() -> dict[str, Any]:
    path = BASE_DIR / "config.yaml"
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings.model_validate(_read_yaml())
