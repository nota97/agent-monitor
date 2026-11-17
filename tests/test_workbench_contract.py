"""契约一致性校验：contracts/workbench-contract.json 是双端字面量的唯一事实源。

Pi 全局扩展 gali-workflow.ts 不在本仓库、按字面量硬编码契约，这里对其源码做
逐字面量存在性校验（漂移探测器，不证明语义正确）；本仓库代码则反向校验不允许
出现契约字面量，两边各改一边的静默漂移会在任一方向被测出。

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
    found = shutil.which("node")
    if found:
        return found
    versions = sorted(Path.home().glob(".nvm/versions/node/v2*/bin/node"))
    return str(versions[-1]) if versions else None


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
        "knowledge_actor",
        "reviewer_enabled",
    }
    assert set(CONTRACT["reserved_env_keys"]) <= set(CONTRACT["env"])
    assert set(CONTRACT["gate_env_keys"]) <= set(CONTRACT["env"])
    assert CONTRACT["modes"] == ["investigate", "change", "delivery"]
    assert CONTRACT["work_package"]["delivery_files"] == [CONTRACT["work_package"]["report_file"]]
    assert len(CONTRACT["fuyun_audit_markers"]) == 4


def test_gali_workflow_source_contains_all_contract_literals():
    if not GALI_WORKFLOW_TS.is_file():
        pytest.fail(f"未找到 Pi 全局扩展：{GALI_WORKFLOW_TS}（可用环境变量 GALI_WORKFLOW_TS 指定路径）")
    source = GALI_WORKFLOW_TS.read_text(encoding="utf-8")
    # reserved_env_keys 由工作台设置但 Pi 侧尚无消费方（如 GALI_REVIEW_OWNER），不要求出现在 Pi 源码里；
    # gate_env_keys 只被本仓库 extensions/workbench-gate.ts 消费（经 workbench-contract.mjs 取值），同样不要求出现在 gali-workflow.ts；
    # 其余环境变量要求以 process.env.<NAME> 消费形态出现，排除注释里顺带提及的误通过
    exempt_keys = set(CONTRACT["reserved_env_keys"]) | set(CONTRACT["gate_env_keys"])
    consumed_env = [value for key, value in CONTRACT["env"].items() if key not in exempt_keys]
    literals = [
        *[f"process.env.{name}" for name in consumed_env],
        CONTRACT["session_entries"]["workbench_mode"],
        *CONTRACT["notifications"]["fuyun_prefixes"],
        *CONTRACT["work_package"]["delivery_files"],
        CONTRACT["work_package"]["result_file"],
        *CONTRACT["fuyun_audit_markers"],
        f'"{CONTRACT["work_package"]["root_dir"]}"',
        f'"{CONTRACT["work_package"]["evidence_dir"]}"',
        f'`{CONTRACT["review_scope_prefix"]}${{',
    ]
    missing = [literal for literal in literals if literal not in source]
    assert not missing, f"gali-workflow.ts 缺少契约字面量（双端漂移，需人工核对措辞后同步）：{missing}"


def test_repo_sources_take_contract_values_instead_of_literals():
    # 契约字面量在本仓库只允许出现在 contracts/workbench-contract.json；
    # 业务代码一律经 contracts 模块 / extensions/workbench-contract.mjs 取值。
    # root_dir("work")/evidence_dir("evidence") 是高误报常用词，不做反扫，靠正向校验与人工评审兜底。
    literals = [
        *CONTRACT["env"].values(),
        CONTRACT["session_entries"]["workbench_mode"],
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


def test_pi_reviewer_gate_requires_matrix_for_structured_work_packages():
    source = GALI_WORKFLOW_TS.read_text(encoding="utf-8")
    reviewer = (Path.home() / ".pi/agent/agents/reviewer.md").read_text(encoding="utf-8")

    assert "function acceptanceMatrixErrors" in source
    assert 'join(packagePath, "验收矩阵.md")' in source
    assert "验收矩阵见" in source
    assert "结构化工作包缺少矩阵时报告阻断" in reviewer
