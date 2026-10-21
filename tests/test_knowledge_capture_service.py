import json

import pytest

from services.knowledge_capture_service import CAPTURE_RESULT_PREFIX, verify_capture_result


def report(status, paths=None, reason=""):
    return CAPTURE_RESULT_PREFIX + json.dumps({"status": status, "paths": paths or [], "reason": reason})


def material(root, task="task-1"):
    page = root / "raw" / "demo" / "proof.md"
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text(f"# 实证\n来源：工作台任务 {task}\n## 证据\n修复前后对比", encoding="utf-8")
    return "raw/demo/proof.md"


def test_written_requires_new_material_and_matching_task_source(tmp_path):
    path = material(tmp_path)
    result = verify_capture_result(report("written", [path]), 1, tmp_path, set(), "task-1")
    assert result["status"] == "written"
    assert result["paths"] == [path]
    assert len(result["hashes"][path]) == 64
    with pytest.raises(ValueError, match="既有"):
        verify_capture_result(report("written", [path]), 0, tmp_path, {path}, "task-1")
    with pytest.raises(ValueError, match="来源"):
        verify_capture_result(report("written", [path]), 0, tmp_path, set(), "other-task")


@pytest.mark.parametrize("returncode", [0, 1])
def test_plain_stdout_never_proves_capture_success(tmp_path, returncode):
    with pytest.raises(ValueError, match="结构化"):
        verify_capture_result("已新增1篇素材", returncode, tmp_path, set(), "task-1")


def test_skipped_needs_reason_successful_exit_and_no_new_task_material(tmp_path):
    assert verify_capture_result(report("skipped", reason="常规CRUD，无长期价值"), 0, tmp_path, set(), "task-1")["status"] == "skipped"
    with pytest.raises(ValueError):
        verify_capture_result(report("skipped", reason="无价值"), 1, tmp_path, set(), "task-1")
    material(tmp_path)
    with pytest.raises(ValueError):
        verify_capture_result(report("skipped", reason="无价值"), 0, tmp_path, set(), "task-1")


@pytest.mark.parametrize("paths", [["raw/demo/missing.md"], ["wiki/demo/proof.md"], ["../outside.md"], []])
def test_missing_or_outside_material_is_rejected(tmp_path, paths):
    with pytest.raises(ValueError):
        verify_capture_result(report("written", paths), 0, tmp_path, set(), "task-1")


def test_material_symlink_outside_raw_is_rejected(tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("来源：工作台任务 task-1", encoding="utf-8")
    raw = tmp_path / "raw"
    raw.mkdir()
    (raw / "link.md").symlink_to(outside)
    with pytest.raises(ValueError):
        verify_capture_result(report("written", ["raw/link.md"]), 0, tmp_path, set(), "task-1")


@pytest.mark.parametrize("payload", ["{}", "[]", '{"status":[],"paths":[]}', '{"status":"written","paths":42}'])
def test_malformed_model_report_is_rejected_as_validation_error(tmp_path, payload):
    with pytest.raises(ValueError):
        verify_capture_result(CAPTURE_RESULT_PREFIX + payload, 0, tmp_path, set(), "task-1")


def test_source_task_id_prefix_is_not_a_match_and_duplicates_are_rejected(tmp_path):
    path = material(tmp_path, task="task-10")
    with pytest.raises(ValueError, match="来源"):
        verify_capture_result(report("written", [path]), 0, tmp_path, set(), "task-1")
    with pytest.raises(ValueError, match="重复"):
        verify_capture_result(report("written", [path, path]), 0, tmp_path, set(), "task-10")
