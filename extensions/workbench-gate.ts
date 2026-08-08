import path from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";

const protectedTools = new Set(["resolve_redmine_issue", "resolve_redmine_issues", "log_redmine_time"]);
const guardedCommands = [
	/\bsudo\b/i,
	/\brm\s+(-[^\s]*r|--recursive)/i,
	/\bgit\s+(push|clean|reset\s+--hard)\b/i,
	/\b(npm|pnpm|yarn|pip|pip3|brew)\s+(install|add)\b/i,
	/\b(launchctl|docker|kubectl|ssh|scp|rsync)\b/i,
	/\b(curl|wget)\b/i,
];

export default function workbenchGate(pi: ExtensionAPI) {
	pi.registerCommand("workbench-reload", {
		description: "重新加载工作台扩展、Skill、Prompt 和上下文文件",
		handler: async (_args, ctx) => {
			await ctx.reload();
		},
	});

	pi.on("tool_call", async (event, ctx) => {
		if (protectedTools.has(event.toolName)) {
			return { block: true, reason: "Redmine 状态只能在工作台复核通过后更新" };
		}

		let reason: string | undefined;
		if (event.toolName === "bash") {
			const command = String(event.input.command ?? "");
			if (guardedCommands.some((pattern) => pattern.test(command))) reason = `执行受限命令：\n${command}`;
		}

		if (event.toolName === "edit" || event.toolName === "write") {
			const target = String(event.input.path ?? event.input.file_path ?? "");
			if (target) {
				const resolved = path.resolve(ctx.cwd, target);
				const relative = path.relative(ctx.cwd, resolved);
				if (relative.startsWith("..") || path.isAbsolute(relative)) reason = `修改项目目录外文件：\n${resolved}`;
			}
		}

		if (!reason) return undefined;
		const confirmed = await ctx.ui.confirm("需要你的确认", reason);
		if (!confirmed) return { block: true, reason: "用户拒绝了本次操作" };
		return undefined;
	});

	pi.registerTool({
		name: "ask_workbench",
		label: "请求用户处理阻塞",
		description: "任务缺少必要信息、权限或人工决策时，通过工作台向用户提问并等待回答。",
		parameters: Type.Object({
			question: Type.String({ description: "需要用户回答或处理的具体问题" }),
		}),
		async execute(_toolCallId, params, _signal, _onUpdate, ctx) {
			const answer = await ctx.ui.input(params.question, "请输入处理结果或补充信息");
			if (!answer) {
				return { content: [{ type: "text", text: "用户未提供答案" }], details: { answered: false } };
			}
			return { content: [{ type: "text", text: `用户回复：${answer}` }], details: { answered: true, answer } };
		},
	});
}
