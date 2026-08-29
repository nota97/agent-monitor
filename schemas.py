from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class AgentStatus(BaseModel):
    running: bool
    pid: int | None = None
    cpu: float = 0.0
    memory: float = 0.0
    started_at: datetime | None = None
    uptime_seconds: int | None = None


class SystemStatus(BaseModel):
    cpu_percent: float
    memory_used_gb: float
    memory_total_gb: float
    memory_percent: float
    disk_percent: float
    battery: str | None = None
    network: str
    public_ip: str = "Unavailable"
    agents: dict[str, AgentStatus]


class ScreenshotResult(BaseModel):
    path: str
    filename: str


class LogHealth(BaseModel):
    agent: str
    status: Literal["running", "stuck", "unknown"]
    last_output_at: datetime | None = None
    idle_minutes: int | None = None


class TaskCreate(BaseModel):
    agent: Literal["claude", "codex"] = "claude"
    prompt: str = Field(min_length=1, max_length=4000)
    requester: str = "api"


class TaskOut(BaseModel):
    id: str
    agent: str
    prompt: str
    status: str
    requester: str
    started_at: datetime | None = None
    ended_at: datetime | None = None
    duration_seconds: int | None = None
    result_summary: str | None = None
    error: str | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


class WechatCommandIn(BaseModel):
    user_id: str
    command: str


class WechatCommandOut(BaseModel):
    type: Literal["text", "image"] = "text"
    content: str
    path: str | None = None


class WechatPushIn(BaseModel):
    user_id: str
    content: str
    type: Literal["text", "image"] = "text"
    path: str | None = None


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    repo_path: str = Field(min_length=1, max_length=1000)
    redmine_project_id: str | None = Field(default=None, max_length=100)
    color: str = Field(default="#0a84ff", pattern=r"^#[0-9a-fA-F]{6}$")


class ProjectTemplateCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    directory_name: str = Field(min_length=1, max_length=100)
    project_type: Literal["fuyun", "xdo", "general"] = "general"
    redmine_project_id: str | None = Field(default=None, max_length=100)
    color: str = Field(default="#0a84ff", pattern=r"^#[0-9a-fA-F]{6}$")


class WorkItemCreate(BaseModel):
    project_id: int
    redmine_issue_id: int | None = Field(default=None, ge=1)
    mode: Literal["investigate", "change", "delivery"] | None = None
    executor: Literal["pi", "rclaude"] = "pi"
    title: str | None = Field(default=None, max_length=300)
    description: str = Field(default="", max_length=20000)
    priority: int = Field(default=50, ge=0, le=100)
    module_key: str | None = Field(default=None, max_length=160)
    prompt: str | None = Field(default=None, max_length=20000)


class WorkItemModuleUpdate(BaseModel):
    module_key: str | None = Field(default=None, max_length=160)


class BlockerResponse(BaseModel):
    approved: bool
    value: str | None = Field(default=None, max_length=500000)


class WorkItemSupplement(BaseModel):
    message: str = Field(min_length=1, max_length=20000)


class ReviewImage(BaseModel):
    filename: str = Field(default="screenshot.png", max_length=255)
    data_url: str = Field(min_length=24, max_length=6_000_000)


class ReviewReject(BaseModel):
    feedback: str = Field(min_length=1, max_length=20000)
    images: list[ReviewImage] = Field(default_factory=list, max_length=5)


class ReviewApprove(BaseModel):
    resolution_notes: str = Field(default="", max_length=20000)
    hours: float | None = Field(default=None, ge=0.1, le=24)
    resolve_redmine: bool = True
    commit_and_push: bool = False
