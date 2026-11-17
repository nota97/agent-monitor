from __future__ import annotations

from datetime import date
from pathlib import PurePosixPath
import re

import yaml


FRONTMATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", re.DOTALL)
USAGE = {
    "active": "核对适用范围后采用；验证日期不代表当前环境仍然一致。",
    "legacy": "存量未治理；具体操作结论须核对当前代码、配置或接口。",
    "review": "仅作排查线索，不作为确定规则；先解决矛盾或取得当前证据。",
    "retired": "历史留档，停止沿用；读取 superseded_by 指向的替代来源。",
}


def parse_knowledge_metadata(content: str) -> tuple[dict, str]:
    match = FRONTMATTER.match(content)
    metadata = {"status": "legacy", "verified_on": None, "applies_to": {}, "superseded_by": None,
                "metadata_errors": [], "usage_hint": USAGE["legacy"]}
    if not match and not content.startswith("---\n") and not content.startswith("---\r\n"):
        return metadata, content
    body = content[match.end():] if match else content
    errors = metadata["metadata_errors"]
    try:
        data = yaml.safe_load(match.group(1)) if match else None
        if not isinstance(data, dict):
            raise ValueError("页首元数据须为闭合的 YAML 对象")
    except (yaml.YAMLError, ValueError) as exc:
        errors.append(f"页首元数据无效：{exc}")
        data = {}
    status = data.get("status")
    if not isinstance(status, str) or status not in {"active", "review", "retired"}:
        errors.append("status 须为 active/review/retired")
        status = "review"
    verified = data.get("verified_on")
    if isinstance(verified, date):
        verified = verified.isoformat()
    if verified is not None:
        try:
            if not isinstance(verified, str) or date.fromisoformat(verified).isoformat() != verified:
                raise ValueError()
        except ValueError:
            errors.append("verified_on 须为 YYYY-MM-DD 或 null")
            verified = None
    if status == "active" and not verified:
        errors.append("active 页须有实际验证日期 verified_on")
    scope = data.get("applies_to")
    if not isinstance(scope, dict) or any(
        not isinstance(scope.get(key), str) or not scope[key].strip()
        for key in ("project", "environment", "version")
    ):
        errors.append("applies_to 须包含非空文字 project/environment/version；未知填 unknown")
        scope = {}
    replacement = data.get("superseded_by")
    if replacement is not None:
        if not isinstance(replacement, str) or not valid_replacement(replacement):
            errors.append("superseded_by 须为 wiki/相对路径.md#章节 或 skill:名称/文件.md#章节")
            replacement = None
    metadata.update(status="retired" if status == "retired" else "review" if errors else status,
                    verified_on=verified, applies_to=scope, superseded_by=replacement)
    metadata["usage_hint"] = USAGE[metadata["status"]]
    return metadata, body


def valid_replacement(value: str) -> bool:
    target, _, section = value.partition("#")
    path = PurePosixPath(target.removeprefix("skill:"))
    return bool(target and not path.is_absolute() and ".." not in path.parts and path.suffix == ".md"
                and (target.startswith("wiki/") or target.startswith("skill:") and len(path.parts) >= 2)
                and ("#" not in value or section.strip()))
