from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from pathlib import Path

from models.workbench import Project
from settings import get_settings
from services.knowledge_metadata import parse_knowledge_metadata


_CHINESE_RUN = re.compile(r"[\u4e00-\u9fff]{2,}")
_WORD = re.compile(r"[A-Za-z0-9_]{2,}")
_HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*$", re.MULTILINE)
_GENERIC_TERMS = {
    "任务", "需求", "功能", "开发", "修改", "增加", "页面", "数据", "业务", "验证", "问题",
    "true", "false", "null", "none", "all", "any", "the", "and", "not", "for", "with",
    "this", "that", "from", "where", "when", "error", "warn", "info", "exception",
    "api", "http", "https", "www", "com", "json", "code", "time", "date", "read",
}
_MAX_FILES_PER_ROOT = 400
_MAX_FILE_BYTES = 180_000
_MAX_QUERY_TERMS = 80
_MAX_RESULTS = 10
_MAX_READ_CHARS = 30_000


def search_knowledge(project: Project, question: str, domains: list[str] | None = None, limit: int = 5) -> dict:
    root = Path(get_settings().workbench.knowledge_base_path).expanduser()
    roots = _knowledge_roots(root, project, domains)
    # 项目身份只限定范围，不作为业务内容命中的依据。
    project_names = [Path(project.repo_path).name, getattr(project, "name", "") or ""]
    project_names.extend(path.name for path in roots if not path.name.startswith("_"))
    project_terms = {term for name in project_names for term in _query_terms(name)}
    terms = [term for term in _query_terms(question) if term not in project_terms]
    if not root.is_dir() or not terms:
        return {"question": question, "query_terms": terms, "search_roots": _relative_roots(root, roots), "truncated_roots": [], "sources": [], "review_sources": []}

    documents, truncated_roots = _knowledge_documents(root, roots)
    if not documents:
        return {"question": question, "query_terms": terms, "search_roots": _relative_roots(root, roots), "truncated_roots": truncated_roots, "sources": [], "review_sources": []}

    document_frequency = Counter(
        term
        for term in terms
        for document in documents
        if term in document["content_lower"]
    )
    average_length = sum(len(document["content"]) for document in documents) / len(documents)
    candidates: list[dict] = []
    for document in documents:
        matched = [term for term in terms if term in document["content_lower"]]
        if not _is_meaningful_match(matched):
            continue
        score = _bm25_score(document, matched, document_frequency, len(documents), average_length)
        if document["root"].name not in {"_通用", "_fuyun", "_xdo"}:
            score += 0.5
        candidates.append(
            {
                "path": document["path"],
                "title": _title(document["content"], document["file"].stem),
                "excerpt": _excerpt(document["content"], matched),
                "matched_terms": matched[:8],
                "score": round(score, 3),
                "updated_at": document["updated_at"],
                "generic": _is_generic_page(document["file"].name),
                **document["metadata"],
            }
        )

    def rank(group):
        entities = [candidate for candidate in group if not candidate["generic"]]
        ranked = sorted(entities or group, key=lambda candidate: (-candidate["score"], candidate["path"]))
        results = ranked[: max(1, min(limit, _MAX_RESULTS))]
        for source in results:
            source.pop("generic", None)
            source["match_reason"] = f"命中：{'、'.join(source['matched_terms'])}"
        return results

    return {
        "question": question,
        "query_terms": terms,
        "search_roots": _relative_roots(root, roots),
        "truncated_roots": truncated_roots,
        "sources": rank([candidate for candidate in candidates if candidate["status"] != "review"]),
        "review_sources": rank([candidate for candidate in candidates if candidate["status"] == "review"]),
    }


def read_knowledge(path: str, section: str | None = None) -> dict:
    root = Path(get_settings().workbench.knowledge_base_path).expanduser()
    target = _resolve_wiki_path(root, path)
    try:
        stat = target.stat()
        if stat.st_size > _MAX_FILE_BYTES:
            raise ValueError("知识页超过读取上限")
        raw = target.read_bytes()
        content = raw.decode("utf-8")
    except OSError as exc:
        raise ValueError(f"无法读取知识页：{exc}") from exc

    metadata, body = parse_knowledge_metadata(content)
    selected = _section_content(body, section) if section else content
    truncated = len(selected) > _MAX_READ_CHARS
    return {
        "path": str(target.relative_to(root)),
        "section": section,
        "read_hash": hashlib.sha256(raw).hexdigest(),
        "content": selected[:_MAX_READ_CHARS],
        "truncated": truncated,
        "updated_at": stat.st_mtime_ns,
        **metadata,
    }


def validate_knowledge_path(path: str) -> str:
    root = Path(get_settings().workbench.knowledge_base_path).expanduser()
    return str(_resolve_wiki_path(root, path).relative_to(root))


def _domain_overrides(root: Path) -> dict[str, str]:
    path = root / "scripts" / "domain-overrides.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(key): str(value) for key, value in data.items()} if isinstance(data, dict) else {}


def _knowledge_roots(root: Path, project: Project, domains: list[str] | None) -> list[Path]:
    wiki = root / "wiki"
    if domains:
        names = [name for name in domains if Path(name).name == name and name not in {"", ".", ".."}]
    else:
        project_name = Path(project.repo_path).name
        domain = _domain_overrides(root).get(project_name, project_name)
        names = [domain, "_通用", "_fuyun", "_xdo"]
    roots: list[Path] = []
    for name in names:
        candidate = wiki / name
        if candidate.is_dir() and candidate not in roots:
            roots.append(candidate)
    return roots


def _knowledge_documents(root: Path, roots: list[Path]) -> tuple[list[dict], list[str]]:
    documents: list[dict] = []
    truncated_roots: list[str] = []
    seen: set[Path] = set()
    for search_root in roots:
        paths = sorted(search_root.rglob("*.md"), key=_recency_key, reverse=True)
        if len(paths) > _MAX_FILES_PER_ROOT:
            truncated_roots.append(str(search_root.relative_to(root)))
        for path in paths[:_MAX_FILES_PER_ROOT]:
            resolved = path.resolve()
            if resolved in seen:
                continue
            try:
                stat = path.stat()
                if stat.st_size > _MAX_FILE_BYTES:
                    continue
                content = path.read_text(encoding="utf-8")
            except OSError:
                continue
            metadata, content = parse_knowledge_metadata(content)
            if metadata["status"] == "retired":
                continue
            if _is_generic_page(path.name):
                # 历史/待复核导航不作为默认全文候选，避免索引兜底再次带回失效结论。
                for section in ("历史留档", "待复核"):
                    try:
                        content = content.replace(_section_content(content, section), "")
                    except ValueError:
                        pass
            if not content.strip():
                continue
            seen.add(resolved)
            documents.append(
                {
                    "root": search_root,
                    "file": path,
                    "path": str(path.relative_to(root)),
                    "content": content,
                    "content_lower": content.lower(),
                    "metadata": metadata,
                    "updated_at": stat.st_mtime_ns,
                }
            )
    return documents, truncated_roots


def _recency_key(path: Path) -> tuple[int, str]:
    # 超出文件上限时优先保留最近修改的页面，避免新沉淀的知识因文件名靠后被静默排除
    try:
        return path.stat().st_mtime_ns, str(path)
    except OSError:
        return 0, str(path)


def _query_terms(question: str) -> list[str]:
    terms: set[str] = set()
    for word in _WORD.findall(question):
        lowered = word.lower()
        if _keep_word(lowered):
            terms.add(lowered)
    for run in _CHINESE_RUN.findall(question):
        compact = run[:16]
        terms.add(compact)
        terms.update(compact[index : index + 3] for index in range(len(compact) - 2))
    return sorted((term for term in terms if term not in _GENERIC_TERMS), key=lambda term: (-len(term), term))[:_MAX_QUERY_TERMS]


def _keep_word(word: str) -> bool:
    if word in _GENERIC_TERMS:
        return False
    if word.isdigit():
        return 4 <= len(word) <= 5
    return len(word.strip("_")) >= 2


def _is_meaningful_match(matched: list[str]) -> bool:
    return any(len(term) >= 3 for term in matched) or len(matched) >= 2


def _bm25_score(document: dict, matched: list[str], frequency: Counter[str], total: int, average_length: float) -> float:
    length = max(len(document["content"]), 1)
    score = 0.0
    for term in matched:
        occurrences = document["content_lower"].count(term)
        inverse_frequency = math.log(1 + (total - frequency[term] + 0.5) / (frequency[term] + 0.5))
        score += inverse_frequency * (occurrences * 2.2) / (occurrences + 1.2 * (1 - 0.75 + 0.75 * length / average_length))
    return score


def _is_generic_page(name: str) -> bool:
    return name == "_index.md" or name.endswith("实例首页.md")


def _title(content: str, fallback: str) -> str:
    heading = _HEADING.search(content)
    return heading.group(1).strip()[:160] if heading else fallback[:160]


def _excerpt(content: str, matched: list[str]) -> str:
    lower = content.lower()
    positions = [lower.find(term) for term in matched if lower.find(term) >= 0]
    start = max(min(positions, default=0) - 160, 0)
    excerpt = re.sub(r"\s+", " ", content[start : start + 600]).strip()
    return excerpt


def _section_content(content: str, section: str) -> str:
    headings = list(_HEADING.finditer(content))
    target = next((heading for heading in headings if heading.group(1).strip() == section.strip()), None)
    if target is None:
        raise ValueError(f"知识页不存在章节：{section}")
    # 章节到下一个同级或更高级标题为止，子章节属于本章节内容
    level = _heading_level(target)
    next_heading = next((heading for heading in headings if heading.start() > target.start() and _heading_level(heading) <= level), None)
    return content[target.start() : next_heading.start() if next_heading else len(content)]


def _heading_level(heading: re.Match) -> int:
    line = heading.group(0)
    return len(line) - len(line.lstrip("#"))


def _resolve_wiki_path(root: Path, path: str) -> Path:
    relative = Path(path)
    if relative.is_absolute() or relative.suffix != ".md" or relative.parts[:1] != ("wiki",):
        raise ValueError("知识路径必须是 wiki/ 下的 Markdown 相对路径")
    wiki = (root / "wiki").resolve()
    target = (root / relative).resolve()
    if wiki not in target.parents or not target.is_file():
        raise ValueError("知识路径不存在或不在 wiki/ 下")
    return target


def _relative_roots(root: Path, roots: list[Path]) -> list[str]:
    return [str(path.relative_to(root)) for path in roots]
