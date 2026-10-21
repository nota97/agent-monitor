from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path


CAPTURE_RESULT_PREFIX = "KNOWLEDGE_CAPTURE_RESULT="


def raw_material_paths(root: Path) -> set[str]:
    return {str(path.relative_to(root)) for path in (root / "raw").rglob("*.md") if path.is_file()}


def verify_capture_result(stdout: str, returncode: int, root: Path, before: set[str], task_id: str) -> dict:
    reports = [line[len(CAPTURE_RESULT_PREFIX):] for line in stdout.splitlines() if line.startswith(CAPTURE_RESULT_PREFIX)]
    if len(reports) != 1:
        raise ValueError("沉淀缺少唯一结构化结果，未确认成功")
    data = json.loads(reports[0])
    if not isinstance(data, dict) or data.get("status") not in ("written", "skipped"):
        raise ValueError("沉淀结果状态无效")
    paths = data.get("paths")
    reason = data.get("reason", "")
    if not isinstance(paths, list) or any(not isinstance(path, str) for path in paths):
        raise ValueError("沉淀结果 paths 必须是素材路径列表")
    if len(paths) != len(set(paths)):
        raise ValueError("沉淀结果 paths 不能重复")
    if not isinstance(reason, str):
        raise ValueError("沉淀结果 reason 必须是文字")
    raw = (root / "raw").resolve()
    marker = re.compile(re.escape(f"来源：工作台任务 {task_id}") + r"(?=$|[\s，,；;（(])")
    hashes = {}
    for name in paths:
        relative = Path(name)
        target = (root / relative).resolve()
        if (relative.is_absolute() or relative.parts[:1] != ("raw",) or ".." in relative.parts
                or target.suffix != ".md" or raw not in target.parents or not target.is_file()):
            raise ValueError("素材路径不存在或不在 raw/ 下")
        canonical = str(target.relative_to(root.resolve()))
        if canonical in before or name in before:
            raise ValueError("沉淀结果引用既有素材，未确认追加写入")
        content = target.read_bytes()
        if not marker.search(content.decode("utf-8")[:2000]):
            raise ValueError("素材缺少当前工作台任务来源标注")
        hashes[name] = hashlib.sha256(content).hexdigest()
    own_new = set()
    for name in raw_material_paths(root) - before:
        target = (root / name).resolve()
        if raw in target.parents and marker.search(target.read_text(encoding="utf-8", errors="replace")[:2000]):
            own_new.add(name)
    if set(paths) != own_new:
        raise ValueError("沉淀结果与本任务新增素材不一致")
    if data["status"] == "skipped":
        if paths or not reason.strip() or returncode != 0:
            raise ValueError("跳过沉淀须正常退出、给出原因且没有新增素材")
    elif not paths:
        raise ValueError("已写入结果必须包含新增素材")
    return {"status": data["status"], "paths": paths, "reason": reason[:2000],
            "hashes": hashes, "exit_code": returncode}
