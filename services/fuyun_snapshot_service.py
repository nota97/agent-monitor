import json
import re
from difflib import unified_diff
from itertools import islice
from pathlib import Path
from urllib.parse import urlsplit

from contracts import CONTRACT


SNAPSHOT_PAIR_SUFFIX = CONTRACT["fuyun_snapshot_pair_suffix"]
_EVIDENCE_DIR = CONTRACT["work_package"]["evidence_dir"]
SNAPSHOT_EVENT_KINDS = ("fuyun_write_completed", "fuyun_readback_completed")
_MAX_PAIR_BYTES = 8 * 1024 * 1024
_MAX_DIFF_LINES = 300
_MAX_LINE_LENGTH = 1600
_VOLATILE_FIELDS = {"createTime", "updateTime", "createBy", "updateBy"}
_SECRET_FIELD = re.compile(r"password|passwd|pwd|token|secret|authorization|cookie|api[_-]?key|credential", re.IGNORECASE)


def _normalize(value, *, root=False):
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            value = json.loads(value)
        except ValueError:
            pass
    if isinstance(value, dict):
        return {key: "[已脱敏]" if _SECRET_FIELD.search(key) else _normalize(child)
                for key, child in value.items() if not root or key not in _VOLATILE_FIELDS}
    if isinstance(value, list):
        return [_normalize(child) for child in value]
    if isinstance(value, str) and "\n" in value:
        return {"$text": value.split("\n")}
    return value


def read_snapshot_pair(package: Path, audit_path: str, target: str) -> tuple[Path, dict] | None:
    evidence = package / _EVIDENCE_DIR
    audit = Path(audit_path)
    if audit.parent != evidence or audit.suffix != ".md" or evidence.is_symlink():
        return None
    path = audit.with_suffix(SNAPSHOT_PAIR_SUFFIX)
    try:
        if path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as file:
            data = file.read(_MAX_PAIR_BYTES + 1)
        if len(data) > _MAX_PAIR_BYTES:
            return None
        pair = json.loads(data)
        if not isinstance(pair, dict) or pair.get("version") != 1 or pair.get("target") != target:
            return None
        before, after = pair.get("before"), pair.get("after")
        if not isinstance(before, dict) or not isinstance(after, dict):
            return None
        if not isinstance(pair.get("instance"), str):
            return None
        instance = urlsplit(pair["instance"])
        if instance.scheme not in {"https", "http"} or not instance.hostname or instance.username is not None:
            return None
    except (OSError, ValueError, TypeError, RecursionError):
        return None
    return path.relative_to(package), pair


def snapshot_diff(package: Path, audit_path: str, target: str) -> dict | None:
    capture = read_snapshot_pair(package, audit_path, target)
    if capture is None:
        return None
    _, pair = capture
    instance = urlsplit(pair["instance"]).netloc
    try:
        old_lines, new_lines = [
            json.dumps(_normalize(value, root=True), ensure_ascii=False, sort_keys=True, indent=2).split("\n")
            for value in (pair["before"], pair["after"])
        ]
        diff = unified_diff(old_lines, new_lines, n=2, lineterm="")
        lines = list(islice(diff, 2, _MAX_DIFF_LINES + 3))
    except (OSError, ValueError, TypeError, RecursionError):
        return None

    truncated = len(lines) > _MAX_DIFF_LINES or any(len(line) > _MAX_LINE_LENGTH for line in lines)
    preview = [line if len(line) <= _MAX_LINE_LENGTH else line[:_MAX_LINE_LENGTH] + "…"
               for line in lines[:_MAX_DIFF_LINES]]
    return {"instance": instance, "lines": preview, "truncated": truncated}
