import { readFileSync } from "node:fs";

export const verificationPolicy = readFileSync(new URL("./workbench-verification.md", import.meta.url), "utf8").trim();
export const reviewMethod = readFileSync(new URL("./workbench-review-method.md", import.meta.url), "utf8").trim();

export async function addVerificationReviewContext(toolName, input, baseUrl, itemId) {
	if (toolName !== "subagent") return;
	const reviewers = [input, ...(input.tasks || []), ...(input.chain || [])].filter(request => request.agent === "reviewer");
	if (!reviewers.length) return;
	try {
		const response = await fetch(`${baseUrl}/api/workbench/items/${encodeURIComponent(itemId)}/review/context`, { signal: AbortSignal.timeout(5000) });
		if (!response.ok) throw new Error("读取原始需求失败");
		const context = await response.json();
		if (context.work_item_id !== itemId) throw new Error("任务身份不一致");
		const { implementation, ...facts } = context;
		const note = `你是本任务的只读 Reviewer。\n\n${reviewMethod}\n\n【原始验收依据：按需注入相关记录】\n${JSON.stringify(facts)}\n\n【实现与验证记录：待独立核对】\n${JSON.stringify(implementation || {})}\n\n【主 Agent 复核说明】\n`;
		for (const request of reviewers) request.task = note + (request.task || "");
	} catch {
		return { block: true, reason: "无法取得当前任务原始需求，Reviewer 尚未启动；恢复工作台连接后重试。" };
	}
}
