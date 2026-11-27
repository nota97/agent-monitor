import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import test from "node:test";

import contract, { REVIEWER_ENABLED_ENV, WORK_MODE_ENV } from "../extensions/workbench-contract.mjs";
import { conditionalPolicyPath, buildWorkbenchGuidance } from "../extensions/workbench-guidance.mjs";
import { reviewMethod, verificationPolicy } from "../extensions/workbench-verification.mjs";

const loaderPath = path.resolve(path.dirname(process.execPath), "../lib/node_modules/@earendil-works/pi-coding-agent/dist/core/extensions/loader.js");
const { loadExtensions } = await import(pathToFileURL(loaderPath));
const cwd = fileURLToPath(new URL("..", import.meta.url));
const extensionPath = fileURLToPath(new URL("../extensions/workbench-gate.ts", import.meta.url));

test("实际 tool_call 拦截后端浮云副本，当前任务 evidence 和后端实现可正常写入", async t => {
	const key = contract.env.work_package;
	const previous = process.env[key];
	const packagePath = "/workspace/project/work/RM-123-demo";
	process.env[key] = packagePath;
	t.after(() => {
		if (previous === undefined) delete process.env[key];
		else process.env[key] = previous;
	});
	const { extensions, errors } = await loadExtensions([extensionPath], cwd);
	assert.deepEqual(errors, []);
	const [handler] = extensions[0].handlers.get("tool_call");
	const ctx = { cwd: "/workspace/project", sessionManager: { getBranch: () => [] } };
	const blocked = await handler({ toolName: "write", input: { path: "backend/db/fuyun/form.json" } }, ctx);
	assert.equal(blocked.block, true);
	assert.match(blocked.reason, /evidence/);
	const scriptBlocked = await handler({ toolName: "bash", input: { command: "python3 -c \"from pathlib import Path; Path('backend/db/fuyun/form.json').write_text('{}')\"" } }, ctx);
	assert.equal(scriptBlocked.block, true);
	for (const target of [`${packagePath}/evidence/db/fuyun/form.json`, "backend/src/main/resources/settings.json", "backend/db/liquibase/change.sql"]) {
		assert.equal(await handler({ toolName: "write", input: { path: target } }, ctx), undefined);
	}
});

test("实际扩展仅注入当前模式和角色规则，专项线索通过实际事件传入", async t => {
	const saved = { ...process.env };
	t.after(() => {
		for (const key of [WORK_MODE_ENV, REVIEWER_ENABLED_ENV, "PI_SUBAGENT"]) {
			if (saved[key] === undefined) delete process.env[key];
			else process.env[key] = saved[key];
		}
	});
	for (const mode of ["investigate", "change", "delivery"]) {
		for (const enabled of [true, false]) {
			process.env[WORK_MODE_ENV] = mode;
			process.env[REVIEWER_ENABLED_ENV] = enabled ? "1" : "0";
			delete process.env.PI_SUBAGENT;
			const { extensions, errors } = await loadExtensions([extensionPath], cwd);
			assert.deepEqual(errors, []);
			const handlers = extensions[0].handlers.get("before_agent_start");
			assert.equal(handlers.length, 1);
			const { systemPrompt } = await handlers[0]({ systemPrompt: "基础提示", prompt: "Fuyun 表单调整" });
			assert(systemPrompt.startsWith("基础提示\n\n"));
			assert.equal(systemPrompt.split(verificationPolicy).length - 1, 1);
			assert.equal(systemPrompt.split("禁止伪造证据或虚报通过").length - 1, 1);
			assert.equal(systemPrompt.split("【当前模式：").length - 1, 1);
			assert(systemPrompt.includes("## Fuyun\n"));
			assert(!systemPrompt.includes("## 页面克隆\n"));
			assert(!systemPrompt.includes("〈专项规则文件绝对路径〉"));
			assert(!systemPrompt.includes("覆盖旧会话"));
			assert(!systemPrompt.includes("runtime.method"));
			if (mode === "investigate") {
				assert(systemPrompt.includes("禁止修改项目文件、数据库或 Fuyun 配置"));
				assert(!systemPrompt.includes("【独立复核】") && !systemPrompt.includes("【主 Agent 自检】"));
				assert(!systemPrompt.includes("prepare_delivery(updates=...)"));
			} else if (!enabled) {
				assert(systemPrompt.includes("禁止调用 reviewer 或委派其他 Agent"));
				assert(systemPrompt.includes("report.standards/spec"));
				assert(systemPrompt.includes(reviewMethod));
			} else {
				assert(systemPrompt.includes("收尾准备后调用一次 reviewer"));
				assert(systemPrompt.includes("成功复核次数不设上限"));
				assert(systemPrompt.includes("失败或超时最多尝试两次"));
				assert(!systemPrompt.includes(reviewMethod));
			}
			assert.equal(systemPrompt.includes("prepare_delivery(updates=...)"), mode === "delivery");
			process.env.PI_SUBAGENT = "1";
			assert.equal(await handlers[0]({ systemPrompt: "子代理基础提示" }), undefined);
		}
	}
});

test("专项自动识别与未知任务的读取兜底共用可达文件", () => {
	const base = { mode: "change", reviewerEnabled: true, packagePath: "/PROJECT/work/task" };
	const rules = readFileSync(conditionalPolicyPath, "utf8");
	for (const [taskContext, selected] of [
		["修复 /api/eform/manage/actAppForm/edit 配置", ["Fuyun"]],
		["新增后端接口供按钮调用", ["后端接口"]],
		["参照出口制单页面复制并定制", ["页面克隆"]],
		["浮云页面克隆并新增接口", ["Fuyun", "后端接口", "页面克隆"]],
		["新反馈：先核对真实保存对象", []],
	]) {
		const prompt = buildWorkbenchGuidance({ ...base, taskContext });
		assert(prompt.includes(conditionalPolicyPath));
		assert(prompt.includes("新线索出现时补读"));
		for (const name of ["Fuyun", "后端接口", "页面克隆"]) {
			assert(rules.includes(`## ${name}\n`));
			assert.equal(prompt.includes(`## ${name}\n`), selected.includes(name));
		}
	}
});
