import json
import os
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.session import Base
from models.workbench import ExecutionRun, Project, TaskEvent, WorkItem
from schemas import KnowledgeAdoptRequest, KnowledgeReadRequest, KnowledgeSearchRequest
from services.knowledge_query_service import read_knowledge, search_knowledge


def _settings(root):
    return lambda: SimpleNamespace(workbench=SimpleNamespace(knowledge_base_path=str(root)))


def test_search_is_question_driven_and_prefers_entity_pages(tmp_path, monkeypatch):
    root = tmp_path / "GALIXXX"
    domain = root / "wiki" / "demo"
    domain.mkdir(parents=True)
    (domain / "_index.md").write_text("# 表单目录\nbeforeSave 规则导航。", encoding="utf-8")
    (domain / "表单保存.md").write_text("# 保存回调\nbeforeSave 异步回调必须 callback.call(this)。", encoding="utf-8")
    monkeypatch.setattr("services.knowledge_query_service.get_settings", _settings(root))

    result = search_knowledge(Project(name="Demo", repo_path=str(tmp_path / "demo")), "beforeSave 异步回调如何保持 this 上下文？")

    assert result["question"].startswith("beforeSave")
    assert result["sources"][0]["path"] == "wiki/demo/表单保存.md"
    assert "beforesave" in result["sources"][0]["match_reason"]


def test_search_uses_domain_override_and_never_reads_raw(tmp_path, monkeypatch):
    root = tmp_path / "GALIXXX"
    (root / "wiki" / "基恩士").mkdir(parents=True)
    (root / "wiki" / "基恩士" / "规则.md").write_text("# 规则\n对象编码 ACT9001 需要回读。", encoding="utf-8")
    (root / "raw" / "基恩士").mkdir(parents=True)
    (root / "raw" / "基恩士" / "泄露.md").write_text("ACT9001 泄露内容", encoding="utf-8")
    (root / "scripts").mkdir()
    (root / "scripts" / "domain-overrides.json").write_text('{"keyence": "基恩士"}', encoding="utf-8")
    monkeypatch.setattr("services.knowledge_query_service.get_settings", _settings(root))

    result = search_knowledge(Project(name="Keyence", repo_path=str(tmp_path / "keyence")), "ACT9001 的规则是什么？")

    assert result["search_roots"] == ["wiki/基恩士"]
    assert [source["path"] for source in result["sources"]] == ["wiki/基恩士/规则.md"]


def test_read_requires_wiki_path_and_supports_section(tmp_path, monkeypatch):
    root = tmp_path / "GALIXXX"
    page = root / "wiki" / "demo" / "规则.md"
    page.parent.mkdir(parents=True)
    page.write_text("# 规则\n总览\n## 保存\n保存正文\n## 删除\n删除正文", encoding="utf-8")
    monkeypatch.setattr("services.knowledge_query_service.get_settings", _settings(root))

    result = read_knowledge("wiki/demo/规则.md", "保存")

    assert result["content"] == "## 保存\n保存正文\n"
    with pytest.raises(ValueError, match="wiki"):
        read_knowledge("raw/demo/规则.md")


def test_read_section_keeps_subsections(tmp_path, monkeypatch):
    root = tmp_path / "GALIXXX"
    page = root / "wiki" / "demo" / "规则.md"
    page.parent.mkdir(parents=True)
    page.write_text("# 规则\n## 保存\n保存正文\n### 异步细节\n细节正文\n## 删除\n删除正文", encoding="utf-8")
    monkeypatch.setattr("services.knowledge_query_service.get_settings", _settings(root))

    result = read_knowledge("wiki/demo/规则.md", "保存")

    assert result["content"] == "## 保存\n保存正文\n### 异步细节\n细节正文\n"


def test_search_reports_truncated_roots(tmp_path, monkeypatch):
    root = tmp_path / "GALIXXX"
    domain = root / "wiki" / "demo"
    domain.mkdir(parents=True)
    older = domain / "a-规则.md"
    newer = domain / "b-规则.md"
    older.write_text("# 规则\nbeforeSave 回调约束。", encoding="utf-8")
    newer.write_text("# 规则\nbeforeSave 回调约束。", encoding="utf-8")
    os.utime(older, ns=(1_000_000_000, 1_000_000_000))
    os.utime(newer, ns=(2_000_000_000, 2_000_000_000))
    monkeypatch.setattr("services.knowledge_query_service.get_settings", _settings(root))
    monkeypatch.setattr("services.knowledge_query_service._MAX_FILES_PER_ROOT", 1)

    result = search_knowledge(Project(name="Demo", repo_path=str(tmp_path / "demo")), "beforeSave 回调怎么写？")

    assert result["truncated_roots"] == ["wiki/demo"]
    assert [source["path"] for source in result["sources"]] == ["wiki/demo/b-规则.md"]


def test_query_read_and_adopt_are_recorded_on_the_work_item(tmp_path, monkeypatch):
    from api.workbench import adopt_item_knowledge, read_item_knowledge, search_item_knowledge

    root = tmp_path / "GALIXXX"
    page = root / "wiki" / "demo" / "保存.md"
    page.parent.mkdir(parents=True)
    page.write_text("# 保存规则\nbeforeSave 必须绑定 callback。", encoding="utf-8")
    monkeypatch.setattr("services.knowledge_query_service.get_settings", _settings(root))
    session = sessionmaker(bind=create_engine("sqlite:///:memory:"))()
    Base.metadata.create_all(session.bind)
    project = Project(name="Demo", repo_path=str(tmp_path / "demo"))
    item = WorkItem(id="item-query", project_id=1, title="保存回调")
    run = ExecutionRun(id="run-query", work_item_id=item.id, session_id="session-query", prompt="do it")
    session.add_all([project, item, run])
    session.commit()

    search = search_item_knowledge(item.id, KnowledgeSearchRequest(question="beforeSave 回调如何绑定？", run_id=run.id), session)
    read = read_item_knowledge(item.id, KnowledgeReadRequest(path=search["sources"][0]["path"], run_id=run.id), session)
    adopted = adopt_item_knowledge(item.id, KnowledgeAdoptRequest(path=read["path"], reason="采用保存回调约束", run_id=run.id), session)

    assert adopted == {"success": True}
    assert [event.kind for event in session.query(TaskEvent).filter_by(work_item_id=item.id).all()] == [
        "knowledge_query", "knowledge_read", "knowledge_adopted"
    ]


def _session_with_item(item_id, repo_path):
    session = sessionmaker(bind=create_engine("sqlite:///:memory:"))()
    Base.metadata.create_all(session.bind)
    session.add_all([Project(name="Demo", repo_path=str(repo_path)), WorkItem(id=item_id, project_id=1, title="任务")])
    session.commit()
    return session


def test_adopt_requires_main_read_not_scout_read(tmp_path, monkeypatch):
    from api.workbench import adopt_item_knowledge, read_item_knowledge
    from fastapi import HTTPException

    root = tmp_path / "GALIXXX"
    page = root / "wiki" / "demo" / "保存.md"
    page.parent.mkdir(parents=True)
    page.write_text("# 保存规则\n正文", encoding="utf-8")
    monkeypatch.setattr("services.knowledge_query_service.get_settings", _settings(root))
    session = _session_with_item("item-actor", tmp_path / "demo")

    read_item_knowledge("item-actor", KnowledgeReadRequest(path="wiki/demo/保存.md", actor="scout"), session)
    with pytest.raises(HTTPException) as exc:
        adopt_item_knowledge("item-actor", KnowledgeAdoptRequest(path="wiki/demo/保存.md", reason="采用约束"), session)
    assert "探查" in exc.value.detail

    read_item_knowledge("item-actor", KnowledgeReadRequest(path="wiki/demo/保存.md"), session)
    adopted = adopt_item_knowledge("item-actor", KnowledgeAdoptRequest(path="wiki/demo/保存.md", reason="采用约束"), session)
    assert adopted == {"success": True}


def test_scout_report_requires_scout_read_evidence(tmp_path, monkeypatch):
    from api.workbench import read_item_knowledge, report_item_knowledge_scout
    from fastapi import HTTPException
    from schemas import KnowledgeScoutEvidence, KnowledgeScoutReport

    root = tmp_path / "GALIXXX"
    page = root / "wiki" / "demo" / "规则.md"
    page.parent.mkdir(parents=True)
    page.write_text("# 规则\n正文", encoding="utf-8")
    monkeypatch.setattr("services.knowledge_query_service.get_settings", _settings(root))
    session = _session_with_item("item-scout", tmp_path / "demo")

    report = KnowledgeScoutReport(
        question="保存有什么坑？",
        status="ok",
        conclusion="必须绑定 callback",
        evidence=[KnowledgeScoutEvidence(path="wiki/demo/规则.md", point="支撑点", relevance="direct")],
    )
    with pytest.raises(HTTPException) as exc:
        report_item_knowledge_scout("item-scout", report, session)
    assert "未经探查读取" in exc.value.detail

    read_item_knowledge("item-scout", KnowledgeReadRequest(path="wiki/demo/规则.md", actor="scout"), session)
    assert report_item_knowledge_scout("item-scout", report, session) == {"success": True}
    kinds = [event.kind for event in session.query(TaskEvent).filter_by(work_item_id="item-scout").all()]
    assert "knowledge_scout" in kinds
    stored = session.query(TaskEvent).filter_by(work_item_id="item-scout", kind="knowledge_scout").one()
    assert json.loads(stored.payload)["evidence"][0]["relevance"] == "direct"


def test_scout_evidence_relevance_accepts_analogy_and_rejects_unknown_values():
    from pydantic import ValidationError
    from schemas import KnowledgeScoutEvidence

    assert KnowledgeScoutEvidence(path="wiki/demo/规则.md", point="类比", relevance="analogy").relevance == "analogy"
    with pytest.raises(ValidationError):
        KnowledgeScoutEvidence(path="wiki/demo/规则.md", point="x", relevance="maybe")
    with pytest.raises(ValidationError):
        KnowledgeScoutEvidence(path="wiki/demo/规则.md", point="未填写相关性")


def test_scout_negative_conclusion_requires_searched_scope(tmp_path):
    from api.workbench import report_item_knowledge_scout
    from fastapi import HTTPException
    from schemas import KnowledgeScoutReport

    session = _session_with_item("item-neg", tmp_path / "demo")

    empty = KnowledgeScoutReport(question="有相关知识吗？", status="ok", not_found=True)
    with pytest.raises(HTTPException) as exc:
        report_item_knowledge_scout("item-neg", empty, session)
    assert "查证范围" in exc.value.detail

    listed = KnowledgeScoutReport(
        question="有相关知识吗？", status="ok", not_found=True,
        searched=["wiki/demo/_index.md", "关键词 beforeSave"],
    )
    assert report_item_knowledge_scout("item-neg", listed, session) == {"success": True}


def test_scout_failure_status_is_recorded_without_validation(tmp_path):
    from api.workbench import report_item_knowledge_scout
    from schemas import KnowledgeScoutReport

    session = _session_with_item("item-fail", tmp_path / "demo")

    failed = KnowledgeScoutReport(question="超时的问题", status="timeout", duration_ms=360000)
    assert report_item_knowledge_scout("item-fail", failed, session) == {"success": True}
    event = session.query(TaskEvent).filter_by(work_item_id="item-fail", kind="knowledge_scout").one()
    assert "timeout" in event.message


def test_knowledge_context_lists_read_paths_with_adopt_reasons(tmp_path, monkeypatch):
    from api.workbench import adopt_item_knowledge, item_knowledge_context, read_item_knowledge

    root = tmp_path / "GALIXXX"
    domain = root / "wiki" / "demo"
    domain.mkdir(parents=True)
    (domain / "保存.md").write_text("# 保存规则\n正文", encoding="utf-8")
    (domain / "规则.md").write_text("# 规则\n正文", encoding="utf-8")
    monkeypatch.setattr("services.knowledge_query_service.get_settings", _settings(root))
    session = _session_with_item("item-context", tmp_path / "demo")

    read_item_knowledge("item-context", KnowledgeReadRequest(path="wiki/demo/保存.md", actor="scout"), session)
    read_item_knowledge("item-context", KnowledgeReadRequest(path="wiki/demo/保存.md"), session)
    read_item_knowledge("item-context", KnowledgeReadRequest(path="wiki/demo/规则.md"), session)
    adopt_item_knowledge("item-context", KnowledgeAdoptRequest(path="wiki/demo/保存.md", reason="采用保存约束"), session)

    context = item_knowledge_context("item-context", session)

    assert context["read_paths"] == ["wiki/demo/保存.md", "wiki/demo/规则.md"]
    assert len(context["adopted"]) == 1
    assert context["adopted"][0]["path"] == "wiki/demo/保存.md"
    assert context["adopted"][0]["reason"] == "采用保存约束"
    assert len(context["adopted"][0]["read_hash"]) == 64


def test_scout_report_records_search_calls_for_own_run_only(tmp_path, monkeypatch):
    import json

    from api.workbench import report_item_knowledge_scout, search_item_knowledge
    from schemas import KnowledgeScoutReport

    root = tmp_path / "GALIXXX"
    page = root / "wiki" / "demo" / "规则.md"
    page.parent.mkdir(parents=True)
    page.write_text("# 规则\nbeforeSave 正文", encoding="utf-8")
    monkeypatch.setattr("services.knowledge_query_service.get_settings", _settings(root))
    session = _session_with_item("item-calls", tmp_path / "demo")
    session.add_all([
        ExecutionRun(id="run-calls", work_item_id="item-calls", session_id="session-calls", prompt="do it"),
        ExecutionRun(id="run-other", work_item_id="item-calls", session_id="session-other", prompt="do it"),
    ])
    session.commit()

    search_item_knowledge("item-calls", KnowledgeSearchRequest(question="beforeSave 怎么写？", run_id="run-calls", actor="scout"), session)
    search_item_knowledge("item-calls", KnowledgeSearchRequest(question="beforeSave 回调？", run_id="run-calls", actor="scout"), session)
    search_item_knowledge("item-calls", KnowledgeSearchRequest(question="beforeSave 主代理直查？", run_id="run-calls"), session)
    search_item_knowledge("item-calls", KnowledgeSearchRequest(question="beforeSave 别的 run？", run_id="run-other", actor="scout"), session)

    report = KnowledgeScoutReport(question="保存有什么坑？", status="timeout", run_id="run-calls")
    assert report_item_knowledge_scout("item-calls", report, session) == {"success": True}
    event = session.query(TaskEvent).filter_by(work_item_id="item-calls", kind="knowledge_scout").one()
    assert json.loads(event.payload)["search_calls"] == 2


def test_adopt_tracks_exact_read_section_and_version_and_rejects_stale_read(tmp_path, monkeypatch):
    import hashlib
    import json
    from api.workbench import adopt_item_knowledge, read_item_knowledge
    from fastapi import HTTPException

    root = tmp_path / "GALIXXX"
    page = root / "wiki" / "demo" / "规则.md"
    page.parent.mkdir(parents=True)
    page.write_text("# 规则\n## 保存\n成功返回 true\n## 删除\n先留证据", encoding="utf-8")
    monkeypatch.setattr("services.knowledge_query_service.get_settings", _settings(root))
    session = _session_with_item("item-version", tmp_path / "demo")
    path = "wiki/demo/规则.md"
    read = read_item_knowledge("item-version", KnowledgeReadRequest(path=path, section="保存"), session)
    expected_hash = hashlib.sha256(page.read_bytes()).hexdigest()
    assert read["read_hash"] == expected_hash
    adopted = KnowledgeAdoptRequest(path=path, section="保存", read_hash=expected_hash, reason="采用成功返回值约束")
    adopt_item_knowledge("item-version", adopted, session)
    event = session.query(TaskEvent).filter_by(kind="knowledge_adopted").one()
    data = json.loads(event.payload)
    assert data["section"] == "保存"
    assert data["read_hash"] == expected_hash
    assert session.get(TaskEvent, data["read_event_id"]).kind == "knowledge_read"
    with pytest.raises(HTTPException):
        adopt_item_knowledge("item-version", KnowledgeAdoptRequest(path=path, section="删除", reason="采用删除规则"), session)
    page.write_text("# 规则\n## 保存\n规则已更新", encoding="utf-8")
    with pytest.raises(HTTPException) as exc:
        adopt_item_knowledge("item-version", adopted, session)
    assert "变化" in exc.value.detail
    # 旧参数调用仍关联本人最新读过的章节，而不是声称读过整页。
    read_item_knowledge("item-version", KnowledgeReadRequest(path=path, section="保存"), session)
    adopt_item_knowledge("item-version", KnowledgeAdoptRequest(path=path, reason="采用更新后的约束"), session)
    latest = session.query(TaskEvent).filter_by(kind="knowledge_adopted").order_by(TaskEvent.id.desc()).first()
    assert json.loads(latest.payload)["section"] == "保存"
    assert json.loads(latest.payload)["read_hash"] != expected_hash


def test_adopt_legacy_read_requires_reread_and_full_read_allows_section(tmp_path, monkeypatch):
    from api.workbench import adopt_item_knowledge, read_item_knowledge
    from fastapi import HTTPException
    from services.workbench_service import add_event

    root = tmp_path / "GALIXXX"
    page = root / "wiki" / "demo" / "规则.md"
    page.parent.mkdir(parents=True)
    page.write_text("# 规则\n## 保存\n已验证", encoding="utf-8")
    monkeypatch.setattr("services.knowledge_query_service.get_settings", _settings(root))
    session = _session_with_item("item-legacy", tmp_path / "demo")
    path = "wiki/demo/规则.md"
    add_event(session, "item-legacy", "knowledge_read", "历史读取", {"path": path})
    session.commit()
    with pytest.raises(HTTPException):
        adopt_item_knowledge("item-legacy", KnowledgeAdoptRequest(path=path, reason="采用历史约束"), session)
    read_item_knowledge("item-legacy", KnowledgeReadRequest(path=path), session)
    assert adopt_item_knowledge("item-legacy", KnowledgeAdoptRequest(path=path, section="保存", reason="采用保存约束"), session) == {"success": True}


@pytest.mark.parametrize("identity", ["innolight", "旭创科技", "客户知识域"])
def test_project_identity_alone_cannot_turn_unknown_object_into_a_hit(tmp_path, monkeypatch, identity):
    root = tmp_path / "vault"
    domain = root / "wiki" / "客户知识域"
    domain.mkdir(parents=True)
    (root / "scripts").mkdir()
    (root / "scripts" / "domain-overrides.json").write_text('{"innolight": "客户知识域"}', encoding="utf-8")
    for name, status in [("有效.md", "active"), ("待复核.md", "review")]:
        (domain / name).write_text(
            f"---\nstatus: {status}\nverified_on: 2026-11-13\napplies_to:\n"
            "  project: innolight\n  environment: dev\n  version: unknown\n---\n"
            "# innolight 旭创科技 客户知识域\nbeforeSave 回调规则。", encoding="utf-8")
    monkeypatch.setattr("services.knowledge_query_service.get_settings", _settings(root))
    project = Project(name="旭创科技", repo_path="/projects/innolight")

    missing = search_knowledge(project, f"{identity} ZZZ_KNOWLEDGE_ABSENT_20261113")
    assert missing["sources"] == []
    assert missing["review_sources"] == []
    assert missing["search_roots"] == ["wiki/客户知识域"]
    assert search_knowledge(project, identity)["sources"] == []

    matched = search_knowledge(project, f"{identity} beforeSave")
    assert [row["path"] for row in matched["sources"]] == ["wiki/客户知识域/有效.md"]
    assert [row["path"] for row in matched["review_sources"]] == ["wiki/客户知识域/待复核.md"]
    assert matched["sources"][0]["matched_terms"] == ["beforesave"]
