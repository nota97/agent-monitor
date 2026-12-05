"""契约一致性校验：contracts/workbench-contract.json 是双端契约的唯一事实源。

Pi 扩展从共享 JSON 读取 Reviewer 字段和值，负责解析原始输出并附加标准化结果；
工作台只消费标准化结果。测试验证契约结构、工作台扩展加载及双方职责接线，避免
再复制一份 Reviewer 字段/枚举做字面量对照。

本套件设计为只在部署机（gali 的 Mac）运行：gali-workflow.ts 缺失代表 Pi 环境
本身损坏，直接 fail 而非 skip；异机调试可用 GALI_WORKFLOW_TS 指定路径。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from contracts import CONTRACT, CONTRACT_PATH
from settings import BASE_DIR

GALI_WORKFLOW_TS = Path(
    os.environ.get("GALI_WORKFLOW_TS", str(Path.home() / ".pi" / "agent" / "extensions" / "gali-workflow.ts"))
)


def _find_node() -> str | None:
    version = (BASE_DIR / ".nvmrc").read_text().strip()
    nvm_dir = Path(os.environ.get("NVM_DIR", str(Path.home() / ".nvm")))
    pinned = nvm_dir / "versions" / "node" / f"v{version}" / "bin" / "node"
    found = str(pinned) if pinned.is_file() else shutil.which("node")
    if found:
        result = subprocess.run([found, "--version"], capture_output=True, text=True, timeout=10)
        assert result.stdout.strip() == f"v{version}", f"工作台需要 Node {version}，请执行 nvm install"
    return found


def test_contract_shape():
    assert set(CONTRACT["env"]) == {
        "workbench_flag",
        "work_item_id",
        "work_mode",
        "project_root",
        "work_package",
        "work_package_candidate",
        "review_owner",
        "workbench_api",
        "work_run_id",
        "contract_path",
        "knowledge_actor",
        "reviewer_enabled",
    }
    assert set(CONTRACT["reserved_env_keys"]) <= set(CONTRACT["env"])
    assert set(CONTRACT["gate_env_keys"]) <= set(CONTRACT["env"])
    assert CONTRACT["modes"] == ["investigate", "change", "delivery"]
    assert CONTRACT["work_package"]["delivery_files"] == [
        CONTRACT["work_package"]["report_file"],
        CONTRACT["work_package"]["result_file"],
    ]
    assert len(CONTRACT["fuyun_audit_markers"]) == 4
    assert CONTRACT["reviewer_result"]["required_fields"] == list(CONTRACT["reviewer_result"]["fields"])


def test_pi_reviewer_adapter_reads_shared_contract():
    if not GALI_WORKFLOW_TS.is_file():
        pytest.fail(f"未找到 Pi 全局扩展：{GALI_WORKFLOW_TS}（可用环境变量 GALI_WORKFLOW_TS 指定路径）")
    source = GALI_WORKFLOW_TS.read_text(encoding="utf-8")
    assert f'process.env.{CONTRACT["env"]["contract_path"]}' in source
    assert "contract?.reviewer_result" in source
    assert "Object.entries(spec.fields)" in source
    assert "rule.values?.join" in source
    assert "resultSpec.marker" in source


def test_repo_sources_take_contract_values_instead_of_literals():
    # 契约字面量在本仓库只允许出现在 contracts/workbench-contract.json；
    # 业务代码一律经 contracts 模块 / extensions/workbench-contract.mjs 取值。
    # root_dir("work")/evidence_dir("evidence") 是高误报常用词，不做反扫，靠正向校验与人工评审兜底。
    literals = [
        *[value for key, value in CONTRACT["env"].items() if key != "contract_path"],
        *CONTRACT["session_entries"].values(),
        CONTRACT["notifications"]["mode_change"],
        CONTRACT["work_package"]["report_file"],
        CONTRACT["work_package"]["result_file"],
        *CONTRACT["work_package"]["delivery_files"],
        *CONTRACT["fuyun_audit_markers"],
    ]
    quoted_prefixes = re.compile(
        "[\"'`]("
        + "|".join(
            re.escape(prefix)
            for prefix in {CONTRACT["work_package"]["redmine_prefix"], CONTRACT["work_package"]["local_prefix"], CONTRACT["review_scope_prefix"]}
        )
        + ")"
    )
    offenders = []
    for pattern in ("services/*.py", "api/*.py", "extensions/*.ts", "extensions/*.mjs"):
        for path in sorted(BASE_DIR.glob(pattern)):
            text = path.read_text(encoding="utf-8")
            offenders.extend(f"{path.name}: {literal}" for literal in literals if literal in text)
            offenders.extend(f"{path.name}: 引号内工作包前缀 {match.group(0)}" for match in quoted_prefixes.finditer(text))
    assert not offenders, f"契约字面量应从 contracts 模块取值，而不是硬编码：{offenders}"


def test_workbench_contract_mjs_loads_and_matches_json():
    node = _find_node()
    if node is None:
        pytest.skip("本机未找到 node，跳过 mjs 加载集成校验")
    script = (
        "import(process.argv[1]).then(m => console.log(JSON.stringify("
        "{entry: m.WORKBENCH_MODE_ENTRY, notification: m.WORKBENCH_MODE_NOTIFICATION, work_mode_env: m.WORK_MODE_ENV, contract: m.default}"
        ")))"
    )
    mjs_path = BASE_DIR / "extensions" / "workbench-contract.mjs"
    for env_override in (None, str(CONTRACT_PATH)):
        environment = os.environ.copy()
        environment.pop("GALI_CONTRACT_PATH", None)
        if env_override:
            environment["GALI_CONTRACT_PATH"] = env_override
        result = subprocess.run(
            [node, "-e", script, str(mjs_path)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env=environment,
        )
        assert result.returncode == 0, f"workbench-contract.mjs 加载失败（GALI_CONTRACT_PATH={env_override}）：{result.stderr}"
        payload = json.loads(result.stdout)
        assert payload["entry"] == CONTRACT["session_entries"]["workbench_mode"]
        assert payload["notification"] == CONTRACT["notifications"]["mode_change"]
        assert payload["work_mode_env"] == CONTRACT["env"]["work_mode"]
        assert payload["contract"] == CONTRACT


def test_workbench_reviewer_gate_owns_business_checks_and_uses_shared_protocol():
    source = GALI_WORKFLOW_TS.read_text(encoding="utf-8")
    gate = (BASE_DIR / "extensions" / "workbench-review.mjs").read_text(encoding="utf-8")
    service = (BASE_DIR / "services" / "delivery_service.py").read_text(encoding="utf-8")
    runtime = (BASE_DIR / "services" / "pi_workbench_service.py").read_text(encoding="utf-8")

    assert 'delivery/prepare' not in source
    assert 'delivery/prepare' in gate
    assert 'check_only: true' in gate
    assert "REVIEWER_RUN_ENTRY" in gate and "REVIEWER_RUN_ENTRY" in source
    assert "def _delivery_artifact_issues" in service
    assert "_reviewer_contract(result_text)" in runtime
    assert "status_source\": \"pi_normalized_result\"" in runtime
