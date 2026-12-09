from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class AgentStatus(BaseModel):
    running: bool
    pid: int | None = None
    cpu: float = 0.0
    memory: float = 0.0
    started_at: datetime | None = None
    uptime_seconds: int | None = None


class DeliveryPrepareRequest(BaseModel):
    run_id: str | None = None
    check_only: bool = False
    updates: dict = Field(default_factory=dict)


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
    executor: Literal["pi", "codex"] = "pi"
    reviewer_enabled: bool = True
    title: str | None = Field(default=None, max_length=300)
    description: str = Field(default="", max_length=20000)
    priority: int = Field(default=50, ge=0, le=100)
    module_key: str | None = Field(default=None, max_length=160)
    prompt: str | None = Field(default=None, max_length=20000)


class WorkItemImportEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=300)
    description: str = Field(min_length=1, max_length=20000)
    prompt: str = Field(min_length=1, max_length=20000)
    mode: Literal["investigate", "change", "delivery"] = "change"


class WorkItemImport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: int = Field(gt=0)
    batch_key: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    items: list[WorkItemImportEntry] = Field(min_length=1, max_length=100)


class WorkItemModuleUpdate(BaseModel):
    module_key: str | None = Field(default=None, max_length=160)


class BlockerResponse(BaseModel):
    approved: bool
    value: str | None = Field(default=None, max_length=500000)


class ToolingResumeRequest(BaseModel):
    repair_task_id: str | None = Field(default=None, max_length=32)


class WorkItemSupplement(BaseModel):
    message: str = Field(min_length=1, max_length=20000)


class ConversationComplete(BaseModel):
    review_updated_at: datetime


class KnowledgeSearchRequest(BaseModel):
    question: str = Field(min_length=2, max_length=2000)
    domains: list[str] = Field(default_factory=list, max_length=8)
    limit: int = Field(default=5, ge=1, le=10)
    run_id: str | None = Field(default=None, max_length=32)
    actor: Literal["main", "scout"] = "main"


class KnowledgeReadRequest(BaseModel):
    path: str = Field(min_length=8, max_length=1000)
    section: str | None = Field(default=None, max_length=200)
    run_id: str | None = Field(default=None, max_length=32)
    actor: Literal["main", "scout"] = "main"


class KnowledgeAdoptRequest(BaseModel):
    usage: Literal["rule", "clue"] = "rule"
    path: str = Field(min_length=8, max_length=1000)
    reason: str = Field(min_length=2, max_length=2000)
    section: str | None = Field(default=None, min_length=1, max_length=200)
    read_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    run_id: str | None = Field(default=None, max_length=32)


class KnowledgeScoutEvidence(BaseModel):
    path: str = Field(min_length=8, max_length=1000)
    section: str | None = Field(default=None, max_length=200)
    point: str = Field(min_length=1, max_length=500)
    relevance: Literal["direct", "analogy"]


class KnowledgeScoutReport(BaseModel):
    question: str = Field(min_length=2, max_length=2000)
    status: Literal["ok", "timeout", "invalid_output", "invalid_evidence", "spawn_failed"]
    conclusion: str = Field(default="", max_length=2000)
    confidence: Literal["high", "medium", "low"] | None = None
    not_found: bool = False
    evidence: list[KnowledgeScoutEvidence] = Field(default_factory=list, max_length=5)
    searched: list[str] = Field(default_factory=list, max_length=10)
    followup_paths: list[str] = Field(default_factory=list, max_length=5)
    duration_ms: int = Field(default=0, ge=0)
    run_id: str | None = Field(default=None, max_length=32)


class ReviewImage(BaseModel):
    filename: str = Field(default="screenshot.png", max_length=255)
    data_url: str = Field(min_length=24, max_length=6_000_000)


class ReviewReject(BaseModel):
    feedback: str = Field(min_length=1, max_length=20000)
    images: list[ReviewImage] = Field(default_factory=list, max_length=5)
    rejection_kind: Literal["failure", "adjustment", "rollback"] = "failure"
    same_issue: bool = True


class ReviewApprove(BaseModel):
    resolution_notes: str = Field(default="", max_length=20000)
    hours: float | None = Field(default=None, ge=0.1, le=24)
    resolve_redmine: bool = True
    commit_and_push: bool = False
