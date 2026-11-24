import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { investigationMutationReason, reviewerDisabledReason } from "../extensions/workbench-gate-policy.mjs";
import { commandConfirmationReason, writeConfirmationReason } from "../extensions/execution-safety.mjs";
import { formatScoutEvidence } from "../extensions/workbench-scout-format.mjs";

const cwd = "/workspace/project";

test("普通清理命令不要求确认", () => {
	assert.equal(commandConfirmationReason("rm -f /tmp/generated.gradle"), undefined);
	assert.equal(commandConfirmationReason("rm -f src/generated-test.java"), undefined);
});

test("install 类与裸 ssh/scp/rsync 已放行", () => {
	assert.equal(commandConfirmationReason("npm install"), undefined);
	assert.equal(commandConfirmationReason("pip install requests"), undefined);
	assert.equal(commandConfirmationReason("ssh user@10.0.0.1 'cat /var/log/app.log'"), undefined);
	assert.equal(commandConfirmationReason("scp target.jar user@10.0.0.1:/data/"), undefined);
	assert.equal(commandConfirmationReason("rsync -av src/ user@10.0.0.1:/data/src/"), undefined);
});

test("高风险或外部命令继续要求确认", () => {
	assert.match(commandConfirmationReason("git push origin main"), /执行受限命令/);
	assert.match(commandConfirmationReason("docker compose up"), /执行受限命令/);
	assert.match(commandConfirmationReason("launchctl unload ~/Library/LaunchAgents/x.plist"), /执行受限命令/);
	assert.match(commandConfirmationReason("rsync -av --delete src/ user@10.0.0.1:/data/src/"), /执行受限命令/);
});

test("项目内和临时目录写入不要求确认", () => {
	assert.equal(writeConfirmationReason("src/generated.txt", cwd), undefined);
	assert.equal(writeConfirmationReason("/tmp/generated.txt", cwd), undefined);
	assert.equal(writeConfirmationReason("/private/tmp/generated.txt", cwd), undefined);
	assert.equal(writeConfirmationReason(path.join(os.tmpdir(), "generated.txt"), cwd), undefined);
});

test("GALIXXX 写入交由全局工作流门禁处理", () => {
	assert.equal(writeConfirmationReason("/Users/gali/GALIXXX/raw/example.md", cwd), undefined);
});

test("其他项目外写入继续要求确认", () => {
	assert.match(writeConfirmationReason("/Users/example/outside.txt", cwd), /修改项目目录外文件/);
});

test("探索任务只升级后才允许修改", () => {
	assert.match(investigationMutationReason("edit"), /升级为普通变更/);
	assert.match(investigationMutationReason("fuyun_write"), /升级为普通变更/);
	assert.match(investigationMutationReason("fuyun_create"), /升级为普通变更/);
	assert.match(investigationMutationReason("fuyun_batch_apply"), /升级为普通变更/);
	assert.match(investigationMutationReason("fuyun_schema", { apply: true }), /升级为普通变更/);
	assert.match(investigationMutationReason("fuyun_schema", { recover: true }), /升级为普通变更/);
	assert.match(investigationMutationReason("fuyun_schema", { resume: true }), /升级为普通变更/);
	assert.equal(investigationMutationReason("fuyun_schema", { action: "table" }), undefined);
	assert.match(investigationMutationReason("bash", { command: "mkdir -p work/evidence" }), /升级为普通变更/);
	assert.match(investigationMutationReason("bash", { command: "curl -X POST /api/eform/manage/actAppForm/edit" }), /升级为普通变更/);
	assert.equal(investigationMutationReason("bash", { command: "rg -n formCode src" }), undefined);
	assert.match(investigationMutationReason("bash", { command: "rm -rf node_modules" }), /升级为普通变更/);
	assert.equal(investigationMutationReason("bash", { command: "grep -rn RM-217765 work" }), undefined);
	assert.equal(investigationMutationReason("bash", { command: "cat work/RM-217765/复核记录.md" }), undefined);
});

test("探索任务 /tmp 临时产物豁免", () => {
	assert.equal(investigationMutationReason("bash", { command: "mkdir -p /tmp/xbxu1/probe" }), undefined);
	assert.equal(investigationMutationReason("bash", { command: "cp config.yaml /tmp/xbxu1/config-snapshot.yaml" }), undefined);
	assert.equal(investigationMutationReason("bash", { command: "curl -s http://192.168.13.205:9090/api/list | tee /tmp/xbxu1/resp.json" }), undefined);
	assert.equal(investigationMutationReason("bash", { command: "echo done >> /tmp/xbxu1/marker" }), undefined);
	assert.equal(investigationMutationReason("bash", { command: 'rm -rf "$tmp/extract"' }), undefined);
	assert.equal(investigationMutationReason("bash", { command: "cat data.bin 2>/dev/null" }), undefined);
	assert.equal(investigationMutationReason("write", { path: "/tmp/xbxu1/notes.md" }, "/workspace/project"), undefined);
	// 豁免不放过真实修改：目的地在项目内、混入 git 写、装依赖、项目内重定向
	assert.match(investigationMutationReason("bash", { command: "cp /tmp/xbxu1/patch.py services/task_service.py" }), /升级为普通变更/);
	assert.match(investigationMutationReason("bash", { command: "mkdir -p /tmp/xbxu1/x && git commit -m tmp" }), /升级为普通变更/);
	assert.match(investigationMutationReason("bash", { command: "npm install lodash" }), /升级为普通变更/);
	assert.match(investigationMutationReason("bash", { command: "echo hack >> settings.py" }), /升级为普通变更/);
	assert.match(investigationMutationReason("write", { path: "notes.md" }, "/workspace/project"), /升级为普通变更/);
});

test("探查证据返回文本逐条保留 direct/analogy 标记", () => {
	const base = { path: "wiki/demo/规则.md", section: "正确做法", point: "同一句要点" };
	const direct = formatScoutEvidence([{ ...base, relevance: "direct" }]);
	const analogy = formatScoutEvidence([{ ...base, relevance: "analogy" }]);
	assert.notDeepEqual(direct, analogy);
	assert.match(direct.join("\n"), /\[直接\] wiki\/demo\/规则\.md #正确做法：同一句要点/);
	assert.match(analogy.join("\n"), /\[类比\] wiki\/demo\/规则\.md #正确做法：同一句要点/);
});

test("缺少 relevance 的证据按直接处理，类比页在建议回读里同样标注", () => {
	const lines = formatScoutEvidence(
		[
			{ path: "wiki/demo/a.md", section: null, point: "A" },
			{ path: "wiki/demo/b.md", section: null, point: "B", relevance: "analogy" },
		],
		["wiki/demo/a.md", "wiki/demo/b.md"],
	);
	assert.match(lines.join("\n"), /\[直接\] wiki\/demo\/a\.md：A/);
	assert.equal(lines.at(-1), "建议回读：wiki/demo/a.md、wiki/demo/b.md（类比）");
});

test("没有证据时不输出证据页标题", () => {
	assert.deepEqual(formatScoutEvidence([], []), []);
});

test("缺少或非法 relevance 不得被静默标成 direct", () => {
	const source = fs.readFileSync(new URL("../extensions/workbench-gate.ts", import.meta.url), "utf8");
	assert.match(source, /item\.relevance\)\)\) report = parsed/);
	assert.doesNotMatch(source, /relevance: item\.relevance === "analogy" \? "analogy" : "direct"/);
});

test("Scout 低产出熔断只在没有新页面时递增", () => {
	const source = fs.readFileSync(new URL("../extensions/workbench-gate.ts", import.meta.url), "utf8");
	assert.match(source, /if \(freshCount === 0\) scoutLowYieldStreak \+= 1/);
	assert.doesNotMatch(source, /freshCount === 0 \|\| paths\.length <= 2/);
});


test("关闭 Reviewer 时拦截单次、并行与链式复核，其他调查不受影响", () => {
	for (const input of [{ agent: "reviewer" }, { tasks: [{ agent: "code-scout" }, { agent: "reviewer" }] }, { chain: [{ agent: "reviewer" }] }]) {
		assert.match(reviewerDisabledReason("subagent", input, false), /已关闭独立 Reviewer/);
		assert.equal(reviewerDisabledReason("subagent", input, true), undefined);
	}
	assert.equal(reviewerDisabledReason("subagent", { agent: "code-scout" }, false), undefined);
	assert.equal(reviewerDisabledReason("read", { path: "reviewer.md" }, false), undefined);
});
