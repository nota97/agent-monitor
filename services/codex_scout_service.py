from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from models.workbench import Project, WorkItem
from settings import BASE_DIR, get_settings

ESCALATION_OUTPUT_DIR = BASE_DIR / "data" / "codex-escalation"
MAX_ESCALATION_OUTPUT_CHARS = 12_000
CODEX_BIN_DIRS = [
    str(Path.home() / ".local" / "bin"),
    "/opt/homebrew/bin",
    "/usr/local/bin",
    "/Applications/ChatGPT.app/Contents/Resources",
]


@dataclass(frozen=True)
class CodexEscalationResult:
    summary: str
    artifact_path: Path | None = None
    error: str | None = None


def _codex_executable() -> str:
    configured = get_settings().workbench.codex_bin
    if Path(configured).expanduser().exists():
        return str(Path(configured).expanduser())
    path = os.pathsep.join([os.environ.get("PATH", ""), *CODEX_BIN_DIRS])
    return shutil.which(configured, path=path) or configured


def _codex_environment() -> dict[str, str]:
    environment = os.environ.copy()
    node_bin = get_settings().workbench.codex_node_bin
    if node_bin:
        environment["PATH"] = os.pathsep.join([node_bin, environment.get("PATH", "")])
    return environment


def review_escalation_executor() -> str:
    configured = getattr(get_settings().workbench, "review_escalation_executor", "codex")
    return configured if configured in {"codex", "rclaude"} else "codex"


def review_escalation_label() -> str:
    return "rClaude" if review_escalation_executor() == "rclaude" else "Codex"


def _escalation_prompt(item: WorkItem, project: Project, failure_context: str) -> str:
    if item.external_id:
        task_context = f"Redmine 工单描述：\n{item.description or '无'}"
        if item.prompt:
            task_context += f"\n\n用户补充说明：\n{item.prompt}"
    else:
        task_context = item.prompt or item.description or item.title
    source = f"Redmine #{item.external_id}" if item.external_id else "本地任务"
    return f"""你是 Agent Workbench 的只读 debug partner。同一任务刚被人工复核驳回，Pi 正在并行修复。你只做只读诊断，不修改文件、配置、数据库、远程系统或 Redmine，也不调用子 Agent。

项目：{project.name}
代码目录：{project.repo_path}
任务来源：{source}
任务标题：{item.title}
任务内容：
{task_context}

当前 Pi 执行与复核证据：
{failure_context}

请基于当前工作区和上述证据进行最小范围诊断，输出：
1. 最可能的根因及证据；
2. Pi 下一轮应执行的具体检查、修改方向和验证命令；
3. 仍不确定的点与应保持的安全边界。

Pi 主 Agent 是唯一写入者，并保留它自己的 reviewer 流程；不要输出泛泛复核意见，不要建议绕过权限门禁。"""


def run_codex_escalation(item: WorkItem, project: Project, failure_context: str) -> CodexEscalationResult | None:
    config = get_settings().workbench
    if not config.codex_escalation_enabled:
        return None

    ESCALATION_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    artifact_path = ESCALATION_OUTPUT_DIR / f"{item.id}.md"
    command = [
        _codex_executable(),
        "exec",
        "--sandbox",
        "read-only",
        "--ephemeral",
        "--skip-git-repo-check",
        "--color",
        "never",
        "--output-last-message",
        str(artifact_path),
        _escalation_prompt(item, project, failure_context),
    ]
    try:
        result = subprocess.run(
            command,
            cwd=project.repo_path,
            env=_codex_environment(),
            capture_output=True,
            text=True,
            timeout=config.codex_escalation_timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return CodexEscalationResult(summary="", error=f"Codex 协助诊断超时（{config.codex_escalation_timeout_seconds} 秒）")
    except OSError as exc:
        return CodexEscalationResult(summary="", error=f"Codex 协助诊断无法启动：{exc}")

    if result.returncode != 0:
        detail = (result.stderr or result.stdout or f"Codex exited with {result.returncode}").strip()
        return CodexEscalationResult(summary="", error=f"Codex 协助诊断失败：{detail[:1000]}")

    try:
        summary = artifact_path.read_text(encoding="utf-8").strip()
    except OSError:
        summary = (result.stdout or "").strip()
    if not summary:
        return CodexEscalationResult(summary="", error="Codex 协助诊断未返回结论")
    return CodexEscalationResult(summary=summary[:MAX_ESCALATION_OUTPUT_CHARS], artifact_path=artifact_path)


def _rclaude_summary(output: str) -> tuple[str, str]:
    summary = ""
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "result":
            result = str(event.get("result") or "").strip()
            if event.get("is_error"):
                return "", result or "rClaude 执行失败"
            if result:
                summary = result
            continue
        message = event.get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        content = message.get("content")
        if isinstance(content, str):
            summary = content.strip() or summary
        elif isinstance(content, list):
            text = "\n".join(str(part.get("text") or "") for part in content if isinstance(part, dict) and part.get("type") == "text").strip()
            summary = text or summary
    return summary, ""


def run_rclaude_escalation(item: WorkItem, project: Project, failure_context: str) -> CodexEscalationResult:
    config = get_settings().workbench
    artifact_path = ESCALATION_OUTPUT_DIR / f"{item.id}.md"
    command = [config.rclaude_bin, "--workbench"]
    try:
        result = subprocess.run(
            command,
            cwd=project.repo_path,
            input=_escalation_prompt(item, project, failure_context),
            capture_output=True,
            text=True,
            timeout=config.codex_escalation_timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return CodexEscalationResult(summary="", error=f"rClaude 协助诊断超时（{config.codex_escalation_timeout_seconds} 秒）")
    except OSError as exc:
        return CodexEscalationResult(summary="", error=f"rClaude 协助诊断无法启动：{exc}")

    if result.returncode != 0:
        detail = (result.stderr or result.stdout or f"rClaude exited with {result.returncode}").strip()
        return CodexEscalationResult(summary="", error=f"rClaude 协助诊断失败：{detail[:1000]}")
    summary, stream_error = _rclaude_summary(result.stdout or "")
    if stream_error:
        return CodexEscalationResult(summary="", error=f"rClaude 协助诊断失败：{stream_error[:1000]}")
    if not summary:
        return CodexEscalationResult(summary="", error="rClaude 协助诊断未返回结论")
    ESCALATION_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    artifact_path.write_text(summary, encoding="utf-8")
    return CodexEscalationResult(summary=summary[:MAX_ESCALATION_OUTPUT_CHARS], artifact_path=artifact_path)


def run_review_escalation(item: WorkItem, project: Project, failure_context: str) -> CodexEscalationResult | None:
    if not get_settings().workbench.codex_escalation_enabled:
        return None
    if review_escalation_executor() == "rclaude":
        return run_rclaude_escalation(item, project, failure_context)
    return run_codex_escalation(item, project, failure_context)
