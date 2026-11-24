import { existsSync, readFileSync, readdirSync, realpathSync, statSync } from "node:fs";
import { isAbsolute, join, relative, resolve } from "node:path";
import contract, { FUYUN_PENDING_ENTRY, REVIEWER_RUN_ENTRY, WORK_ITEM_ID_ENV, WORK_RUN_ID_ENV, WORKBENCH_API_ENV } from "./workbench-contract.mjs";
import { addVerificationReviewContext } from "./workbench-verification.mjs";

function workPackage() {
	const root = process.env[contract.env.project_root];
	const configured = process.env[contract.env.work_package] || process.env[contract.env.work_package_candidate];
	if (!root || !configured || !existsSync(configured)) return;
	const workRoot = resolve(root, contract.work_package.root_dir);
	if (!existsSync(workRoot)) return;
	const path = realpathSync(configured);
	const rel = relative(realpathSync(workRoot), path);
	if (rel && !rel.startsWith("..") && !isAbsolute(rel)) return path;
}

function workPackageText(root) {
	const chunks = [];
	let total = 0;
	const walk = (dir, depth) => {
		if (depth > 4 || total >= 2_000_000) return;
		for (const entry of readdirSync(dir, { withFileTypes: true })) {
			const path = join(dir, entry.name);
			if (entry.isDirectory()) { walk(path, depth + 1); continue; }
			if (!entry.isFile() || !/\.(?:md|txt|json|sh)$/i.test(entry.name)) continue;
			const stat = statSync(path);
			if (stat.size > 512_000 || total + stat.size > 2_000_000) continue;
			chunks.push(readFileSync(path, "utf8"));
			total += stat.size;
		}
	};
	walk(root, 0);
	return chunks.join("\n");
}

async function preflight(ctx, mode, packagePath) {
	if (!packagePath) return mode === "delivery" ? ["工作台正式交付任务未分配 work 工作包"] : [];
	const api = process.env[WORKBENCH_API_ENV], itemId = process.env[WORK_ITEM_ID_ENV];
	const response = await fetch(`${api}/api/workbench/items/${encodeURIComponent(itemId)}/delivery/prepare`, {
		method: "POST", headers: { "content-type": "application/json" },
		body: JSON.stringify({ run_id: process.env[WORK_RUN_ID_ENV] || undefined, check_only: true }),
		signal: AbortSignal.timeout(10_000),
	});
	const result = await response.json();
	if (!response.ok) throw new Error(result.detail || "工作台交付预检失败");
	const errors = result.valid === true ? [] : (result.issues?.length ? result.issues.map(String) : ["工作台交付预检未通过"]);
	if (mode !== "delivery") return errors;
	const writes = ctx.sessionManager.getBranch().filter(entry => entry.type === "custom" && entry.customType === FUYUN_PENDING_ENTRY);
	const pending = writes.at(-1)?.data;
	if (pending) errors.push(`Fuyun 对象 ${pending.target} 仍待同对象回读验证`);
	if (writes.some(entry => entry.data)) {
		const text = workPackageText(packagePath);
		const missing = contract.fuyun_audit_markers.filter(marker => !text.includes(marker));
		if (missing.length) errors.push(`工作包缺少 Fuyun 门禁执行审计标记：${missing.join(", ")}`);
	}
	return errors;
}

export async function prepareWorkbenchReview(pi, event, ctx, mode) {
	if (event.toolName !== "subagent") return;
	const reviewers = [event.input, ...(event.input.tasks || []), ...(event.input.chain || [])].filter(request => request.agent === "reviewer");
	if (!reviewers.length) return;
	const block = reason => ({ block: true, reason });
	if (mode === "investigate") return block("探索任务按只读流程归档；升级为普通变更后再执行独立复核。");
	if (reviewers.length > 1) return block("一次 subagent 调用只允许一个 reviewer");
	try {
		const packagePath = workPackage();
		const result = packagePath ? JSON.parse(readFileSync(join(packagePath, contract.work_package.result_file), "utf8")) : {};
		const revision = Number.isInteger(result.behavior_revision) && result.behavior_revision >= 1 ? result.behavior_revision : 1;
		const baseScope = `${contract.review_scope_prefix}${process.env[WORK_ITEM_ID_ENV] || ctx.cwd}`;
		const scope = `${baseScope}:r${revision}`;
		const errors = await preflight(ctx, mode, packagePath);
		if (errors.length) return block(`Reviewer 前置检查未通过：\n- ${errors.join("\n- ")}`);
		const contextError = await addVerificationReviewContext(event.toolName, event.input, process.env[WORKBENCH_API_ENV], process.env[WORK_ITEM_ID_ENV]);
		if (contextError) return contextError;
		const entries = ctx.sessionManager.getBranch().filter(entry => entry.type === "custom" && entry.customType === REVIEWER_RUN_ENTRY).map(entry => entry.data);
		const runs = [...new Map(entries.map(run => [run.id || run.createdAt, run])).values()]
			.filter(run => run.scope === scope || (revision === 1 && run.scope === baseScope));
		if (runs.some(run => run.status === "started")) return block("当前 reviewer 仍在运行，请等待本次结果");
		if (runs.filter(run => run.status === "failed" || run.status === "timeout").length >= 2) {
			return block("reviewer 已失败或中断两次，停止重试；由主 Agent 完成 Standards / Spec 自检，保留独立复核未完成状态后继续收尾，无需请求用户追加次数；已发现的阻断仍须修复");
		}
		const retry = reviewers[0].task?.includes("阻断问题已修复") === true;
		if (runs.some(run => !run.status || run.status === "completed") && !retry) {
			return block("仅修复阻断问题后，才能在 reviewer task 中明确写“阻断问题已修复”再复核");
		}
		reviewers[0].task += `\n复核行为版本 r${revision}，仅核对本轮变更及受影响链路。${packagePath ? `需求入口与对象见 ${join(packagePath, contract.work_package.result_file)}；验收矩阵作为已有结论的索引。` : ""}`;
		pi.appendEntry(REVIEWER_RUN_ENTRY, { id: event.toolCallId, scope, revision, retry, createdAt: new Date().toISOString(), status: "started" });
	} catch (error) {
		return block(`工作台复核预检失败：${error instanceof Error ? error.message : String(error)}`);
	}
}
