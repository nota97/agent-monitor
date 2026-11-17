from __future__ import annotations

import json
import re
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from sqlalchemy.orm import Session

from contracts import CONTRACT
from models.workbench import Blocker, ExecutionRun, Review, TaskEvent, WorkItem


def delivery_call(name: str, args: dict) -> bool:
    filename = Path(str(args.get("path") or args.get("file_path") or "")).name
    documents = {CONTRACT["work_package"]["report_file"], CONTRACT["work_package"]["result_file"], "验收矩阵.md"}
    return (name == "prepare_delivery" or
            (name in {"write", "edit"} and (filename in documents or re.fullmatch(r"finalize[-_]result\.py", filename) is not None)) or
            (name == "bash" and re.search(r"finalize[-_]result\.py\b", str(args.get("command") or "")) is not None))


def tool_outcome(result: dict, is_error: bool, roles=()) -> dict:
    children = (result.get("details") or {}).get("results", [])
    failed_children = [r for r in children if r.get("exitCode") or r.get("stopReason") in {"error", "aborted"}]
    timeouts = [str(r.get("agent")) for r in failed_children if re.search(r"timed out|timeout after|超时", str(r.get("errorMessage") or ""), re.I)]
    if not children and is_error:
        text = "\n".join(str(p.get("text") or "") for p in result.get("content", []) if p.get("type") == "text")
        if re.search(r"timed out|timeout after|超时", text, re.I):
            timeouts = list(roles)
    return {"failed": bool(is_error or failed_children), "timed_out_roles": timeouts}


def _stamp(value) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value.timestamp()


def _merge(intervals):
    merged = []
    for start, end in sorted((s, e) for s, e in intervals if e > s):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def _seconds(intervals, within=None, exclude=()) -> float:
    spans = _merge(intervals)
    if within is not None:
        spans = _merge((max(s, a), min(e, b)) for s, e in spans for a, b in _merge(within))
    removed = _merge((max(s, a), min(e, b)) for s, e in spans for a, b in _merge(exclude))
    return sum(e - s for s, e in spans) - sum(e - s for s, e in removed)


@lru_cache(maxsize=64)
def _session_metrics(path: str, mtime_ns: int) -> list[dict]:
    """历史补读只提取时间和角色，不返回提示词、命令、工具输出或凭证。"""
    metrics, calls = [], {}
    with Path(path).open(encoding="utf-8") as source:
        for line in source:
            row = json.loads(line)
            message = row.get("message", {})
            if row.get("type") != "message" or not row.get("timestamp"):
                continue
            end = _stamp(row["timestamp"])
            if message.get("role") == "assistant":
                duration = (message.get("durationMs") or 0) / 1000
                parts = [p for p in message.get("content", []) if p.get("type") == "toolCall"]
                phase = "delivery" if any(delivery_call(p.get("name", ""), p.get("arguments") or {}) for p in parts) else None
                metrics.append({"kind": "model", "start": end - duration, "end": end, "phase": phase})
                for part in message.get("content", []):
                    if part.get("type") == "toolCall":
                        args = part.get("arguments") or {}
                        requests = [args, *args.get("tasks", []), *args.get("chain", [])]
                        calls[part["id"]] = (end, [r["agent"] for r in requests if r.get("agent")],
                                             "delivery" if delivery_call(part.get("name", ""), args) else None)
            elif message.get("role") == "toolResult":
                start, roles, phase = calls.get(message.get("toolCallId"), (end, [], None))
                duration = message.get("durationMs")
                metrics.append({
                    "kind": "tool", "start": start,
                    "end": min(end, start + duration / 1000) if duration is not None else end,
                    "tool": message.get("toolName"), "roles": roles, "phase": phase,
                    **tool_outcome(message, bool(message.get("isError")), roles),
                })
    return metrics


def item_timing(db: Session, item: WorkItem, *, at: datetime | None = None, sessions_root: Path | None = None) -> dict:
    current = _stamp(at or datetime.now().astimezone())
    runs = db.query(ExecutionRun).filter_by(work_item_id=item.id).order_by(ExecutionRun.started_at).all()
    spans = [(_stamp(r.started_at), _stamp(r.ended_at) if r.ended_at else current) for r in runs]
    blockers = [(_stamp(b.created_at), _stamp(b.resolved_at) if b.resolved_at else current)
                for b in db.query(Blocker).filter_by(work_item_id=item.id).all()]
    reviews = [(_stamp(r.created_at), _stamp(r.decided_at) if r.decided_at else current)
               for r in db.query(Review).filter_by(work_item_id=item.id).all()]
    events = db.query(TaskEvent).filter_by(work_item_id=item.id).order_by(TaskEvent.id).all()
    metrics, captures, reviewer_spans, delivery_spans = [], [], [], []
    capture_start = None
    for event in events:
        payload = json.loads(event.payload or "{}")
        moment = _stamp(event.created_at)
        if event.kind in {"tool_finished", "model_response"}:
            end = _stamp(payload.get("ended_at", event.created_at))
            start = _stamp(payload.get("started_at", event.created_at))
            metrics.append({"kind": "tool" if event.kind == "tool_finished" else "model",
                            "start": start, "end": end, **payload})
        elif event.kind == "reviewer_completed" or event.kind in {"reviewer_failed", "reviewer_timeout", "reviewer_blocked"}:
            duration = (payload.get("duration_ms") or 0) / 1000
            reviewer_spans.append((moment - duration, moment))
        elif event.kind == "delivery_prepared":
            delivery_spans.append((moment - (payload.get("duration_ms") or 0) / 1000, moment))
        elif event.kind == "knowledge_capture_started":
            if capture_start is not None:
                captures.append((capture_start, moment))
            capture_start = moment
        elif event.kind in {"knowledge_capture_done", "knowledge_capture_skipped", "knowledge_capture_failed"} and capture_start is not None:
            captures.append((capture_start, moment))
            capture_start = None
    if capture_start is not None:
        captures.append((capture_start, current))

    source, missing = "events", []
    # 老任务的完整计时在 Pi 日志中；只在任务结束后补读并缓存，不扫描运行中的会话。
    root = sessions_root or Path.home() / ".pi" / "agent" / "sessions"
    recorded_runs = {m.get("run_id") for m in metrics}
    for run in runs:
        if run.id in recorded_runs:
            continue
        candidates = list(root.glob(f"*/*_{run.session_id}.jsonl")) if run.ended_at else []
        if not candidates:
            missing.append(run.id)
            continue
        path = max(candidates, key=lambda p: p.stat().st_mtime_ns)
        try:
            begin, end = _stamp(run.started_at), _stamp(run.ended_at)
            metrics.extend(m for m in _session_metrics(str(path), path.stat().st_mtime_ns) if begin <= m["end"] <= end)
            source = "events+session"
        except (OSError, ValueError):
            missing.append(run.id)

    def duration(rows):
        return round(_seconds([(m["start"], m["end"]) for m in rows], spans, blockers), 3)

    models = [m for m in metrics if m["kind"] == "model"]
    tools = [m for m in metrics if m["kind"] == "tool" and any(m["end"] >= s and m["start"] <= e for s, e in spans)]
    scouts = [m for m in tools if "code-scout" in m.get("roles", [])]
    verification = [m for m in tools if m.get("tool") == "fuyun_verify"]
    return {
        "execution_seconds": round(_seconds(spans, exclude=blockers), 3),
        "human_wait_seconds": round(_seconds(blockers, spans) + _seconds(reviews, exclude=spans), 3),
        "model_seconds": duration(models), "model_turns": len(models),
        "tool_seconds": duration(tools), "tool_calls": len(tools),
        "tool_failures": sum(bool(m.get("failed")) for m in tools),
        "verification_seconds": duration(verification),
        "verification_calls": len(verification),
        "code_scout_seconds": duration(scouts),
        "code_scout_calls": sum(m.get("roles", []).count("code-scout") for m in scouts),
        "code_scout_timeouts": sum(m.get("timed_out_roles", []).count("code-scout") for m in scouts),
        "reviewer_seconds": round(_seconds(reviewer_spans, spans, blockers), 3),
        "delivery_generation_seconds": round(_seconds(delivery_spans + [(m["start"], m["end"]) for m in metrics if m.get("phase") == "delivery"], spans, blockers), 3),
        "knowledge_capture_seconds": round(_seconds(captures), 3),
        "source": source, "missing_runs": missing,
    }
