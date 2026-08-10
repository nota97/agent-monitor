from datetime import datetime, timedelta, timezone
from pathlib import Path

from models.workbench import WorkItem
from services.pi_workbench_service import _claim_queued_work_item, collect_review


def test_collect_review_uses_nested_repo_and_lists_current_work_package(tmp_path, monkeypatch):
    repo = tmp_path / "project" / "backend" / "service"
    (repo / ".git").mkdir(parents=True)
    source = repo / "src" / "demo.py"
    source.parent.mkdir()
    source.write_text("before\n", encoding="utf-8")
    source.write_text("after\n", encoding="utf-8")
    work_file = tmp_path / "work" / "RM-123-demo" / "evidence" / "result.txt"
    work_file.parent.mkdir(parents=True)
    work_file.write_text("only a filename is reviewed\n", encoding="utf-8")
    started_at = datetime.now(timezone.utc) - timedelta(seconds=1)

    def fake_git_output(path, args, limit=60000):
        if args[:2] == ["rev-parse", "HEAD"]:
            return "abc123"
        if args[:2] == ["status", "--short"]:
            return " M src/demo.py"
        if args[:3] == ["diff", "HEAD", "--stat"]:
            return " src/demo.py | 2 + -"
        if args[:3] == ["diff", "HEAD", "--no-color"]:
            return "diff --git a/src/demo.py b/src/demo.py"
        raise AssertionError(args)

    monkeypatch.setattr("services.pi_workbench_service._git_output", fake_git_output)
    item = WorkItem(id="item-1", project_id=1, title="RM-123 演示", external_id=123)
    baseline = {"repositories": [{"path": "project/backend/service", "status": ""}]}

    summary, changed_files, diff = collect_review(str(tmp_path), baseline, item, started_at)

    assert "[project/backend/service] 基线干净" in summary
    assert "[project/backend/service] src/demo.py" in changed_files
    assert "[work] work/RM-123-demo/evidence/result.txt" in changed_files
    assert "only a filename" not in diff


def test_claim_queued_work_item_only_succeeds_once(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from database.session import Base

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    item = WorkItem(id="claim-1", project_id=1, title="原子领取", status="queued")
    db.add(item)
    db.commit()

    assert _claim_queued_work_item(db, item.id) is True
    assert _claim_queued_work_item(db, item.id) is False
    assert db.get(WorkItem, item.id).status == "running"
