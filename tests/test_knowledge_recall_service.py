from types import SimpleNamespace

from models.workbench import Project, WorkItem
from services.knowledge_recall_service import recall_knowledge, recall_prompt, recall_report, refuted_paths


def test_recall_knowledge_records_ranked_sources_and_matched_terms(tmp_path, monkeypatch):
    root = tmp_path / "GALIXXX"
    (root / "wiki" / "demo").mkdir(parents=True)
    (root / "wiki" / "_通用").mkdir(parents=True)
    (root / "wiki" / "demo" / "表单保存.md").write_text("# 表单保存\nbeforeSave 异步回调需要 callback.call(this)。", encoding="utf-8")
    (root / "wiki" / "_通用" / "无关.md").write_text("# 无关\nFTP 配置。", encoding="utf-8")
    monkeypatch.setattr(
        "services.knowledge_recall_service.get_settings",
        lambda: SimpleNamespace(workbench=SimpleNamespace(knowledge_base_path=str(root))),
    )

    result = recall_knowledge(
        WorkItem(id="item-1", project_id=1, title="表单保存回调", description="beforeSave 异步校验"),
        Project(name="Demo", repo_path=str(tmp_path / "demo")),
    )

    assert result["sources"]
    assert result["sources"][0]["id"] == "K1"
    assert "表单保存.md" in result["sources"][0]["path"]
    assert "beforesave" in result["sources"][0]["matched_terms"]
    assert result["reused"] is False


def test_recall_prefers_three_entity_pages_and_uses_index_only_as_fallback(tmp_path, monkeypatch):
    root = tmp_path / "GALIXXX"
    domain = root / "wiki" / "demo"
    domain.mkdir(parents=True)
    (domain / "_index.md").write_text("# 表单保存回调\nbeforeSave 异步校验。", encoding="utf-8")
    for index in range(4):
        (domain / f"规则{index}.md").write_text(f"# 表单保存规则{index}\nbeforeSave 异步校验。", encoding="utf-8")
    monkeypatch.setattr(
        "services.knowledge_recall_service.get_settings",
        lambda: SimpleNamespace(workbench=SimpleNamespace(knowledge_base_path=str(root))),
    )

    result = recall_knowledge(
        WorkItem(id="item-ranked", project_id=1, title="表单保存", description="beforeSave 异步校验"),
        Project(name="Demo", repo_path=str(tmp_path / "demo")),
    )

    assert len(result["sources"]) == 3
    assert all(not source["path"].endswith("/_index.md") for source in result["sources"])

    for path in domain.glob("规则*.md"):
        path.unlink()
    fallback = recall_knowledge(
        WorkItem(id="item-index", project_id=1, title="表单保存", description="beforeSave 异步校验"),
        Project(name="Demo", repo_path=str(tmp_path / "demo")),
    )
    assert [source["path"] for source in fallback["sources"]] == ["wiki/demo/_index.md"]


def test_recall_maps_project_dir_to_vault_domain_via_overrides(tmp_path, monkeypatch):
    root = tmp_path / "GALIXXX"
    domain = root / "wiki" / "基恩士"
    domain.mkdir(parents=True)
    (domain / "表单保存.md").write_text("# 表单保存\nbeforeSave 异步校验。", encoding="utf-8")
    scripts = root / "scripts"
    scripts.mkdir()
    (scripts / "domain-overrides.json").write_text('{"keyence": "基恩士"}', encoding="utf-8")
    monkeypatch.setattr(
        "services.knowledge_recall_service.get_settings",
        lambda: SimpleNamespace(workbench=SimpleNamespace(knowledge_base_path=str(root))),
    )

    result = recall_knowledge(
        WorkItem(id="item-override", project_id=1, title="表单保存", description="beforeSave 异步校验"),
        Project(name="Keyence", repo_path=str(tmp_path / "keyence")),
    )

    assert "wiki/基恩士" in result["search_roots"]
    assert [source["path"] for source in result["sources"]] == ["wiki/基恩士/表单保存.md"]


def test_recall_query_ignores_attachment_timestamps_and_two_character_slices(tmp_path, monkeypatch):
    root = tmp_path / "GALIXXX"
    page = root / "wiki" / "demo" / "泰国进口制单.md"
    page.parent.mkdir(parents=True)
    page.write_text("# 泰国进口制单\nthaDecIHead 使用 BIRTIMP1。", encoding="utf-8")
    monkeypatch.setattr(
        "services.knowledge_recall_service.get_settings",
        lambda: SimpleNamespace(workbench=SimpleNamespace(knowledge_base_path=str(root))),
    )

    result = recall_knowledge(
        WorkItem(
            id="item-noise",
            project_id=1,
            title="泰国进口制单",
            description="thaDecIHead BIRTIMP1 ![截图](clipboard-202608251327-avfsz.png)",
        ),
        Project(name="Demo", repo_path=str(tmp_path / "demo")),
    )

    assert "thadecihead" in result["query_terms"]
    assert "birtimp1" in result["query_terms"]
    assert not {"clipboard", "202608251327", "avfsz", "png"} & set(result["query_terms"])
    assert "泰国" not in result["query_terms"]


def test_recall_query_drops_log_noise_and_ip_fragments_keeps_business_codes(tmp_path, monkeypatch):
    root = tmp_path / "GALIXXX"
    (root / "wiki" / "demo").mkdir(parents=True)
    monkeypatch.setattr(
        "services.knowledge_recall_service.get_settings",
        lambda: SimpleNamespace(workbench=SimpleNamespace(knowledge_base_path=str(root))),
    )

    result = recall_knowledge(
        WorkItem(
            id="item-log-noise",
            project_id=1,
            title="新加坡 7000 物料库定制",
            description="报错日志 true all _t create_time fetch http://192.168.13.190:9014 监管方式0615",
        ),
        Project(name="Demo", repo_path=str(tmp_path / "demo")),
    )

    terms = set(result["query_terms"])
    assert {"7000", "0615"} <= terms
    assert not {"true", "all", "_t", "create_time", "http", "192", "168", "13", "190", "9014"} & terms


def test_recall_treats_homepage_like_index_as_fallback_only(tmp_path, monkeypatch):
    root = tmp_path / "GALIXXX"
    domain = root / "wiki" / "demo"
    domain.mkdir(parents=True)
    (domain / "demo-实例首页.md").write_text("# 实例首页\nbeforeSave 异步校验。", encoding="utf-8")
    (domain / "表单保存.md").write_text("# 表单保存\nbeforeSave 异步校验。", encoding="utf-8")
    monkeypatch.setattr(
        "services.knowledge_recall_service.get_settings",
        lambda: SimpleNamespace(workbench=SimpleNamespace(knowledge_base_path=str(root))),
    )

    result = recall_knowledge(
        WorkItem(id="item-homepage", project_id=1, title="表单保存", description="beforeSave 异步校验"),
        Project(name="Demo", repo_path=str(tmp_path / "demo")),
    )
    assert [source["path"] for source in result["sources"]] == ["wiki/demo/表单保存.md"]

    (domain / "表单保存.md").unlink()
    fallback = recall_knowledge(
        WorkItem(id="item-homepage-fallback", project_id=1, title="表单保存", description="beforeSave 异步校验"),
        Project(name="Demo", repo_path=str(tmp_path / "demo")),
    )
    assert [source["path"] for source in fallback["sources"]] == ["wiki/demo/demo-实例首页.md"]


def test_recall_ignores_raw_sources_and_raw_changes(tmp_path, monkeypatch):
    root = tmp_path / "GALIXXX"
    wiki_page = root / "wiki" / "demo" / "表单保存.md"
    raw_page = root / "raw" / "demo" / "表单保存完整实证.md"
    wiki_page.parent.mkdir(parents=True)
    raw_page.parent.mkdir(parents=True)
    wiki_page.write_text("# 表单保存\nbeforeSave 回调规则。", encoding="utf-8")
    raw_page.write_text("# 表单保存回调\nbeforeSave 异步校验完整实证。", encoding="utf-8")
    monkeypatch.setattr(
        "services.knowledge_recall_service.get_settings",
        lambda: SimpleNamespace(workbench=SimpleNamespace(knowledge_base_path=str(root))),
    )
    item = WorkItem(id="item-raw", project_id=1, title="表单保存回调", description="beforeSave 异步校验")
    project = Project(name="Demo", repo_path=str(tmp_path / "demo"))

    first = recall_knowledge(item, project)

    assert first["sources"]
    assert all(source["path"].startswith("wiki/") for source in first["sources"])
    assert all(search_root.startswith("wiki/") for search_root in first["search_roots"])

    raw_page.write_text("# 表单保存回调\nbeforeSave 异步校验完整实证已更新。", encoding="utf-8")
    reused = recall_knowledge(item, project, first)

    assert reused["reused"] is True


def test_recall_reuses_unchanged_result_but_refreshes_for_feedback_or_knowledge_change(tmp_path, monkeypatch):
    root = tmp_path / "GALIXXX"
    page = root / "wiki" / "demo" / "表单保存.md"
    page.parent.mkdir(parents=True)
    page.write_text("# 表单保存\nbeforeSave 回调规则。", encoding="utf-8")
    monkeypatch.setattr(
        "services.knowledge_recall_service.get_settings",
        lambda: SimpleNamespace(workbench=SimpleNamespace(knowledge_base_path=str(root))),
    )
    project = Project(name="Demo", repo_path=str(tmp_path / "demo"))
    item = WorkItem(id="item-2", project_id=1, title="表单保存", description="beforeSave 回调")

    first = recall_knowledge(item, project)
    reused = recall_knowledge(item, project, first)

    assert reused["reused"] is True
    assert reused["sources"] == first["sources"]
    assert "表单保存.md" not in recall_prompt(reused)
    assert "沿用当前 Pi session" in recall_prompt(reused)

    item.next_prompt = "补充发票号码校验"
    feedback_refresh = recall_knowledge(item, project, first)
    assert feedback_refresh["reused"] is False
    assert any("发票" in term for term in feedback_refresh["query_terms"])

    item.next_prompt = None
    page.write_text("# 表单保存\nbeforeSave 回调规则已更新。", encoding="utf-8")
    knowledge_refresh = recall_knowledge(item, project, first)
    assert knowledge_refresh["reused"] is False


def test_recall_folds_entity_fragments_and_rewards_independent_evidence(tmp_path, monkeypatch):
    root = tmp_path / "GALIXXX"
    domain = root / "wiki" / "demo"
    domain.mkdir(parents=True)
    (domain / "邻居页.md").write_text("# 大陆发货PRC交货映射\n大陆发货接口明细的 PRC 交货映射。", encoding="utf-8")
    (domain / "目标页.md").write_text("# 大陆发货新增编辑共用表单\n大陆发货接口明细新增编辑共用一个表单,保存按钮限定新增态。", encoding="utf-8")
    monkeypatch.setattr(
        "services.knowledge_recall_service.get_settings",
        lambda: SimpleNamespace(workbench=SimpleNamespace(knowledge_base_path=str(root))),
    )

    result = recall_knowledge(
        WorkItem(id="item-fold", project_id=1, title="大陆发货接口明细新增页面优化", description="点击新增后没有保存按钮"),
        Project(name="Demo", repo_path=str(tmp_path / "demo")),
    )

    assert "目标页.md" in result["sources"][0]["path"]
    assert result["sources"][0]["score"] > result["sources"][1]["score"]
    neighbour = next(source for source in result["sources"] if "邻居页" in source["path"])
    assert len(neighbour["matched_terms"]) == 1


def test_recall_query_strips_workbench_boilerplate(tmp_path, monkeypatch):
    root = tmp_path / "GALIXXX"
    (root / "wiki" / "demo").mkdir(parents=True)
    monkeypatch.setattr(
        "services.knowledge_recall_service.get_settings",
        lambda: SimpleNamespace(workbench=SimpleNamespace(knowledge_base_path=str(root))),
    )

    result = recall_knowledge(
        WorkItem(
            id="item-boilerplate",
            project_id=1,
            title="编辑页打开方式",
            description="",
            next_prompt=(
                "编辑页也这么改\n\n复核截图（请使用 Read 工具查看）：\n"
                "/Users/gali/x/review-images/a.png\n"
                "Pi 已安全重启。请检查当前工作区和会话上下文，继续完成任务。"
            ),
        ),
        Project(name="Demo", repo_path=str(tmp_path / "demo")),
    )

    terms = set(result["query_terms"])
    assert "编辑页" in terms
    assert "read" not in terms and "pi" not in terms
    assert not any("复核截" in term or "工具查" in term or "请使用" in term for term in terms)
    assert not any("安全重" in term or "工作区" in term for term in terms)


def test_refuted_paths_protects_pages_ever_hit():
    events = [
        ("knowledge_recall", {"run_id": "r1", "sources": [{"id": "K1", "path": "wiki/a.md"}, {"id": "K2", "path": "wiki/b.md"}]}),
        ("knowledge_recall_result", {"run_id": "r1", "status": "reported", "hit_ids": ["K1"], "miss_ids": ["K2"]}),
        ("knowledge_recall", {"run_id": "r2", "sources": [{"id": "K1", "path": "wiki/a.md"}, {"id": "K2", "path": "wiki/c.md"}]}),
        ("knowledge_recall_result", {"run_id": "r2", "status": "reported", "hit_ids": [], "miss_ids": ["K1", "K2"]}),
        ("knowledge_recall", {"run_id": "r3", "sources": [{"id": "K1", "path": "wiki/d.md"}]}),
        ("knowledge_recall_result", {"run_id": "r3", "status": "unreported", "hit_ids": [], "miss_ids": ["K1"]}),
    ]

    assert refuted_paths(events) == {"wiki/b.md", "wiki/c.md"}


def test_rework_recall_excludes_refuted_pages_and_blocks_stale_reuse(tmp_path, monkeypatch):
    root = tmp_path / "GALIXXX"
    domain = root / "wiki" / "demo"
    domain.mkdir(parents=True)
    (domain / "甲.md").write_text("# 表单保存甲\nbeforeSave 异步校验。", encoding="utf-8")
    (domain / "乙.md").write_text("# 表单保存乙\nbeforeSave 异步校验。", encoding="utf-8")
    monkeypatch.setattr(
        "services.knowledge_recall_service.get_settings",
        lambda: SimpleNamespace(workbench=SimpleNamespace(knowledge_base_path=str(root))),
    )
    item = WorkItem(id="item-exclude", project_id=1, title="表单保存", description="beforeSave 异步校验")
    project = Project(name="Demo", repo_path=str(tmp_path / "demo"))

    first = recall_knowledge(item, project)
    assert len(first["sources"]) == 2
    refuted = {first["sources"][0]["path"]}

    fresh = recall_knowledge(item, project, first, excluded_paths=refuted)
    assert fresh["reused"] is False
    assert [source["path"] for source in fresh["sources"]] == [first["sources"][1]["path"]]
    assert fresh["excluded_paths"] == sorted(refuted)

    untouched = recall_knowledge(item, project, first, excluded_paths={"wiki/demo/无关.md"})
    assert untouched["reused"] is True


def test_recall_report_extracts_hit_and_miss_ids_from_multiple_lines():
    recall = {"sources": [{"id": "K1"}, {"id": "K2"}, {"id": "K3"}]}

    result = recall_report(
        "完成报告\n\n## 知识召回复盘\n- 命中：K1（复用了回调绑定规则）\n- 命中：K2（复用了对象定位）\n- 未命中：K3（仅作参考）\n\n## 遗留风险\n无",
        recall,
    )

    assert result["status"] == "reported"
    assert result["hit_ids"] == ["K1", "K2"]
    assert result["miss_ids"] == ["K3"]
