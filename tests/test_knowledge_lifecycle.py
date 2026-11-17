from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.session import Base
from models.workbench import Project, WorkItem, TaskEvent
from schemas import KnowledgeAdoptRequest, KnowledgeReadRequest
from services.knowledge_metadata import parse_knowledge_metadata
from services.knowledge_query_service import read_knowledge, search_knowledge


def page(status="active", extra="", body="# 保存规则\n## 保存\nbeforeSave 必须绑定 callback。"):
    return (f"---\nstatus: {status}\nverified_on: 2026-10-20\n"
            "applies_to:\n  project: demo\n  environment: dev\n  version: unknown\n"
            f"{extra}---\n{body}")


@pytest.fixture
def vault(tmp_path, monkeypatch):
    root = tmp_path / "vault"
    (root / "wiki" / "demo").mkdir(parents=True)
    monkeypatch.setattr("services.knowledge_query_service.get_settings", lambda: SimpleNamespace(
        workbench=SimpleNamespace(knowledge_base_path=str(root))))
    return root


def write(root, name, content):
    target = root / "wiki" / "demo" / name
    target.write_text(content, encoding="utf-8")
    return "wiki/demo/" + name


def test_retired_never_returns_even_with_high_keyword_frequency(vault):
    write(vault, "旧.md", page("retired", body="# beforeSave\n" + "beforeSave callback " * 300))
    current = write(vault, "新.md", page())
    result = search_knowledge(Project(repo_path="/projects/demo"), "beforeSave callback")
    assert [row["path"] for row in result["sources"]] == [current]
    assert result["review_sources"] == []


def test_review_is_separate_and_legacy_is_preserved(vault):
    review = write(vault, "待复核.md", page("review"))
    legacy = write(vault, "存量.md", "# 存量\nbeforeSave callback")
    result = search_knowledge(Project(repo_path="/projects/demo"), "beforeSave callback")
    assert [row["path"] for row in result["sources"]] == [legacy]
    assert result["sources"][0]["status"] == "legacy"
    assert [row["path"] for row in result["review_sources"]] == [review]


def test_section_read_keeps_page_state_replacement_and_hash(vault):
    path = write(vault, "旧.md", page("retired", "superseded_by: wiki/demo/新.md#保存\n"))
    result = read_knowledge(path, "保存")
    assert result["content"] == "## 保存\nbeforeSave 必须绑定 callback。"
    assert result["status"] == "retired"
    assert result["superseded_by"] == "wiki/demo/新.md#保存"
    assert result["verified_on"] == "2026-10-20"
    assert result["applies_to"]["version"] == "unknown"
    assert len(result["read_hash"]) == 64


@pytest.mark.parametrize("content", [
    "---\nstatus: active\n---\n# broken",
    "---\nstatus: [active]\n---\n# broken",
    "---\nstatus: {bad: value}\n---\n# broken",
    "---\nstatus: [\n---\n# broken",
    "---\nstatus: active\n# 未闭合",
    page(extra="superseded_by: ../outside.md\n"),
    page().replace("2026-10-20", "2026-99-99"),
])
def test_invalid_metadata_becomes_review_instead_of_active(content):
    metadata, _ = parse_knowledge_metadata(content)
    assert metadata["status"] == "review"
    assert metadata["metadata_errors"]


def test_old_verification_date_does_not_automatically_retire(vault):
    path = write(vault, "稳定规则.md", page().replace("2026-10-20", "2020-01-01"))
    assert read_knowledge(path)["status"] == "active"


def test_instance_and_version_constraints_survive_search_and_section_read(vault):
    path = write(vault, "旧版本.md", page().replace("version: unknown", "version: v1-only"))
    result = search_knowledge(Project(repo_path="/projects/demo"), "beforeSave")
    assert result["sources"][0]["applies_to"] == {
        "project": "demo", "environment": "dev", "version": "v1-only"}
    assert read_knowledge(path, "保存")["applies_to"]["version"] == "v1-only"


def test_only_metadata_is_excluded_from_fulltext_and_excerpt(vault):
    write(vault, "规则.md", page().replace("project: demo", "project: SECRETANCHOR"))
    assert not search_knowledge(Project(repo_path="/projects/demo"), "SECRETANCHOR")["sources"]
    result = search_knowledge(Project(repo_path="/projects/demo"), "beforeSave")
    assert "verified_on" not in result["sources"][0]["excerpt"]


def test_history_index_does_not_reintroduce_retired_conclusion(vault):
    write(vault, "_index.md", "# 索引\n## 历史留档\n[[旧]] — BEFOREOLD 应当执行删除\n")
    write(vault, "旧.md", page("retired", body="# BEFOREOLD\n历史错误"))
    assert not search_knowledge(Project(repo_path="/projects/demo"), "BEFOREOLD")["sources"]


def test_partial_correction_keeps_other_valid_sections(vault):
    path = write(vault, "综合.md", page(body="# 综合\n## 保存\nbeforeSave 当前规则\n## 删除\ndeleteRule 有效规则"))
    assert read_knowledge(path, "删除")["status"] == "active"
    assert "有效规则" in read_knowledge(path, "删除")["content"]


@pytest.mark.parametrize("status,usage,allowed", [
    ("retired", "rule", False), ("retired", "clue", False),
    ("review", "rule", False), ("review", "clue", True), ("active", "rule", True),
])
def test_adoption_enforces_state_after_current_read(vault, status, usage, allowed):
    from api.workbench import adopt_item_knowledge, read_item_knowledge
    path = write(vault, "规则.md", page(status))
    db = sessionmaker(bind=create_engine("sqlite:///:memory:"))()
    Base.metadata.create_all(db.bind)
    db.add_all([Project(id=1, name="Demo", repo_path="/projects/demo"),
                WorkItem(id="lifecycle", project_id=1, title="保存")])
    db.commit()
    read_item_knowledge("lifecycle", KnowledgeReadRequest(path=path, section="保存"), db)
    request = KnowledgeAdoptRequest(path=path, usage=usage, reason="对照当前接口核对保存规则")
    if allowed:
        assert adopt_item_knowledge("lifecycle", request, db) == {"success": True}
        assert db.query(TaskEvent).filter_by(kind="knowledge_adopted").count() == 1
    else:
        with pytest.raises(HTTPException):
            adopt_item_knowledge("lifecycle", request, db)
        assert db.query(TaskEvent).filter_by(kind="knowledge_adopted").count() == 0
    db.close()


def test_scout_cannot_reintroduce_retired_evidence_from_known_path(vault):
    from api.workbench import read_item_knowledge, report_item_knowledge_scout
    from schemas import KnowledgeScoutEvidence, KnowledgeScoutReport
    path = write(vault, "旧.md", page("retired"))
    db = sessionmaker(bind=create_engine("sqlite:///:memory:"))()
    Base.metadata.create_all(db.bind)
    db.add_all([Project(id=1, name="Demo", repo_path="/projects/demo"),
                WorkItem(id="scout-state", project_id=1, title="保存")])
    db.commit()
    read_item_knowledge("scout-state", KnowledgeReadRequest(path=path, actor="scout"), db)
    report = KnowledgeScoutReport(question="保存如何处理？", status="ok", conclusion="沿用旧方案",
                                  evidence=[KnowledgeScoutEvidence(path=path, point="旧规则", relevance="direct")])
    with pytest.raises(HTTPException) as exc:
        report_item_knowledge_scout("scout-state", report, db)
    assert "已留档" in exc.value.detail
    db.close()
