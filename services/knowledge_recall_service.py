from __future__ import annotations

import hashlib
import re
from pathlib import Path

from models.workbench import Project, WorkItem
from settings import get_settings


_CHINESE_RUN = re.compile(r"[\u4e00-\u9fff]{2,}")
_WORD = re.compile(r"[A-Za-z0-9_]{2,}")
_ATTACHMENT = re.compile(r"!?\[[^\]]*\]\([^)]*\)|\S+\.(?:png|jpe?g|gif|webp|bmp)", re.IGNORECASE)
_IP_PORT = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b")
_REPORT_SECTION = re.compile(r"^##\s*知识召回复盘\s*$([\s\S]*?)(?=^##\s|\Z)", re.MULTILINE)
_GENERIC_TERMS = {
    "任务", "需求", "功能", "开发", "修改", "增加", "页面", "数据", "业务", "验证", "问题",
    "clipboard", "png", "jpg", "jpeg", "gif", "webp", "bmp",
    # 票面里粘贴的日志/SQL 常见词,词面匹配下全是噪音(8-29 复盘:true/all 把数据库运维页顶进召回槽)
    "true", "false", "null", "none", "all", "any", "the", "and", "not", "for", "with",
    "this", "that", "from", "where", "when", "error", "warn", "info", "exception",
    "api", "http", "https", "www", "com", "json", "code", "time", "date",
    "create_time", "update_time",
}
_MAX_FILES_PER_ROOT = 160
_MAX_FILE_BYTES = 180_000
_MAX_HITS = 3


def recall_knowledge(item: WorkItem, project: Project, previous: dict | None = None) -> dict:
    root = Path(get_settings().workbench.knowledge_base_path).expanduser()
    terms = _query_terms(item)
    roots = _knowledge_roots(root, project)
    files, knowledge_version = _knowledge_files(root, roots)
    search_roots = [str(path.relative_to(root)) for path in roots]
    if (
        previous
        and previous.get("query_terms") == terms
        and previous.get("knowledge_version") == knowledge_version
        and isinstance(previous.get("sources"), list)
    ):
        return {
            "query_terms": terms,
            "search_roots": search_roots,
            "sources": previous["sources"],
            "knowledge_version": knowledge_version,
            "reused": True,
        }
    if not root.is_dir() or not terms:
        return {"query_terms": terms, "search_roots": search_roots, "sources": [], "knowledge_version": knowledge_version, "reused": False}

    candidates: list[dict] = []
    for search_root, path in files:
        try:
            content = path.read_text(encoding="utf-8")
        except OSError:
            continue
        matched = [term for term in terms if term.lower() in content.lower()]
        if not _is_meaningful_match(matched):
            continue
        candidates.append(
            {
                "path": str(path.relative_to(root)),
                "matched_terms": matched[:8],
                "score": _score_match(matched, search_root, path),
                "summary": _summary(content),
            }
        )

    entity_candidates = [entry for entry in candidates if not _is_generic_page(Path(entry["path"]).name)]
    ranked = entity_candidates or candidates
    sources = sorted(ranked, key=lambda entry: (-entry["score"], entry["path"]))[:_MAX_HITS]
    for index, source in enumerate(sources, start=1):
        source["id"] = f"K{index}"
    return {
        "query_terms": terms,
        "search_roots": search_roots,
        "sources": sources,
        "knowledge_version": knowledge_version,
        "reused": False,
    }


def recall_report(result_text: str, recall: dict) -> dict:
    source_ids = {source["id"] for source in recall.get("sources", [])}
    section = _REPORT_SECTION.search(result_text or "")
    if section is None:
        return {"status": "unreported", "hit_ids": [], "miss_ids": [], "note": "Pi 完成报告未填写知识召回复盘"}

    body = section.group(1)
    hit_ids = _line_ids(body, "命中", source_ids)
    miss_ids = _line_ids(body, "未命中", source_ids)
    return {
        "status": "reported",
        "hit_ids": hit_ids,
        "miss_ids": miss_ids,
        "note": body.strip()[:1000],
    }


def recall_prompt(recall: dict) -> str:
    sources = recall.get("sources", [])
    if recall.get("reused"):
        source_ids = "、".join(source["id"] for source in sources) or "无匹配资料"
        return f"知识库召回：沿用当前 Pi session 上一轮已注入的结果（{source_ids}），本轮不重复注入；完成报告继续按原召回 ID 复盘。"
    if not sources:
        return "知识库召回：本轮未找到匹配资料；不要把无关素材视为依据。"
    lines = ["知识库召回（仅作预检线索，须以当前实例/代码回读为准）："]
    for source in sources:
        terms = "、".join(source["matched_terms"])
        lines.append(f"- [{source['id']}] {source['path']}（匹配：{terms}）\n  {source['summary']}")
    lines.append("完成报告末尾必须增加：`## 知识召回复盘`，逐项写 `命中：K1...` 或 `未命中：K2...`，说明是否实际采用。")
    return "\n".join(lines)


def _knowledge_roots(root: Path, project: Project) -> list[Path]:
    domain = Path(project.repo_path).name
    preferred = [
        root / "wiki" / domain,
        root / "wiki" / "_通用",
        root / "wiki" / "_fuyun",
        root / "wiki" / "_xdo",
    ]
    return [path for path in preferred if path.is_dir()]


def _knowledge_files(root: Path, roots: list[Path]) -> tuple[list[tuple[Path, Path]], str]:
    files: list[tuple[Path, Path]] = []
    seen: set[Path] = set()
    fingerprint = hashlib.sha256()
    for search_root in roots:
        for path in sorted(search_root.rglob("*.md"))[:_MAX_FILES_PER_ROOT]:
            resolved = path.resolve()
            if resolved in seen:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            if stat.st_size > _MAX_FILE_BYTES:
                continue
            seen.add(resolved)
            files.append((search_root, path))
            fingerprint.update(f"{path.relative_to(root)}:{stat.st_mtime_ns}:{stat.st_size}\n".encode())
    return files, fingerprint.hexdigest()


def _is_generic_page(name: str) -> bool:
    # 索引/首页类页面什么词都能匹配上,会挤占仅有的 3 个槽位;只在没有实体页命中时兜底
    return name == "_index.md" or name.endswith("实例首页.md")


def _keep_word(word: str) -> bool:
    if word in _GENERIC_TERMS:
        return False
    if word.isdigit():
        # 4-5 位业务编号(7000/4600/0615)是有效判别词;IP 段、短数字和时间戳只产生词面噪音
        return 4 <= len(word) <= 5
    return len(word.strip("_")) >= 2


def _query_terms(item: WorkItem) -> list[str]:
    text = " ".join(filter(None, [item.title, item.description, item.prompt, item.module_key, item.next_prompt]))
    text = _ATTACHMENT.sub(" ", text)
    text = _IP_PORT.sub(" ", text)
    terms: set[str] = {word.lower() for word in _WORD.findall(text) if _keep_word(word.lower())}
    for run in _CHINESE_RUN.findall(text):
        compact = run[:16]
        if compact not in _GENERIC_TERMS:
            terms.add(compact)
        for index in range(len(compact) - 2):
            token = compact[index : index + 3]
            if token not in _GENERIC_TERMS:
                terms.add(token)
    return sorted(terms, key=lambda term: (-len(term), term))[:80]


def _is_meaningful_match(matched: list[str]) -> bool:
    return any(len(term) >= 3 for term in matched) or len(matched) >= 2


def _score_match(matched: list[str], root: Path, path: Path) -> int:
    score = sum(min(len(term), 6) for term in matched)
    if root.name not in {"_通用", "_fuyun", "_xdo"}:
        score += 2
    return score


def _summary(content: str) -> str:
    lines = [line.strip().lstrip("#").strip() for line in content.splitlines() if line.strip()]
    return " ".join(lines[:2])[:360]


def _line_ids(body: str, label: str, source_ids: set[str]) -> list[str]:
    lines = re.findall(rf"^\s*[-*]?\s*{label}\s*[：:]\s*(.*)$", body, re.MULTILINE)
    return [
        source_id
        for source_id in sorted(source_ids)
        if any(re.search(rf"(?<![A-Z0-9]){source_id}(?![A-Z0-9])", line) for line in lines)
    ]
