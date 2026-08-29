from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess

from models.workbench import WorkItem
from services.pi_workbench_service import _claim_queued_work_item, _git_output, _work_package_strays, capture_review_baseline, collect_review, stage_new_non_test_files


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


def test_git_output_disables_optional_locks(tmp_path, monkeypatch):
    captured = {}

    def fake_run(command, **kwargs):
        captured.update(command=command, environment=kwargs["env"])
        return type("Result", (), {"stdout": "ok", "stderr": ""})()

    monkeypatch.setattr("services.pi_workbench_service.subprocess.run", fake_run)

    assert _git_output(str(tmp_path), ["status", "--short"]) == "ok"
    assert captured["command"] == ["git", "status", "--short"]
    assert captured["environment"]["GIT_OPTIONAL_LOCKS"] == "0"


def test_work_package_strays_only_reports_current_issue_outside_package(tmp_path):
    work = tmp_path / "work"
    package = work / "RM-217342-demo"
    package.mkdir(parents=True)
    (package / "验证记录.md").write_text("ok", encoding="utf-8")
    (work / "217342-precheck.json").write_text("{}", encoding="utf-8")
    (work / "217342-scratch").mkdir()
    (work / "2173420-other.json").write_text("{}", encoding="utf-8")
    (work / "217415-other.json").write_text("{}", encoding="utf-8")
    item = WorkItem(id="item-strays", project_id=1, title="工单", external_id=217342, mode="delivery")

    assert _work_package_strays(str(tmp_path), item) == [
        "work/217342-precheck.json",
        "work/217342-scratch",
    ]


def test_stage_new_non_test_files_stages_only_files_created_after_baseline(tmp_path):
    repo = tmp_path / "backend"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    (repo / "existing.txt").write_text("existing", encoding="utf-8")
    baseline = capture_review_baseline(str(tmp_path))
    (repo / "src").mkdir()
    (repo / "src" / "新文件.py").write_text("created", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_created.py").write_text("test", encoding="utf-8")
    (repo / "src" / "service_test.py").write_text("test", encoding="utf-8")
    staged = stage_new_non_test_files(str(tmp_path), baseline)
    cached = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "-z"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.split("\0")
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.splitlines()

    assert staged == ["[backend] src/新文件.py"]
    assert cached == ["src/新文件.py", ""]
    assert untracked == ["existing.txt", "src/service_test.py", "tests/test_created.py"]


def test_stage_new_non_test_files_removes_unheld_git_index_lock(tmp_path):
    repo = tmp_path / "backend"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    baseline = capture_review_baseline(str(tmp_path))
    (repo / "created.py").write_text("created", encoding="utf-8")
    (repo / ".git" / "index.lock").touch()

    staged = stage_new_non_test_files(str(tmp_path), baseline)

    assert staged == ["[backend] created.py"]
    assert not (repo / ".git" / "index.lock").exists()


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
