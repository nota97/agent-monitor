import { spawn } from "node:child_process";
import * as fs from "node:fs";
import * as nodePath from "node:path";
import { fileURLToPath } from "node:url";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import { fuyunArtifactWriteReason, investigationMutationReason, reviewerDisabledReason } from "./workbench-gate-policy.mjs";
import { formatScoutEvidence } from "./workbench-scout-format.mjs";
import { prepareWorkbenchReview } from "./workbench-review.mjs";
import { buildWorkbenchGuidance } from "./workbench-guidance.mjs";
import contract, { REVIEWER_ENABLED_ENV, KNOWLEDGE_ACTOR_ENV, WORK_ITEM_ID_ENV, WORK_MODE_ENV, WORK_RUN_ID_ENV, WORKBENCH_API_ENV, WORKBENCH_MODE_ENTRY, WORKBENCH_MODE_NOTIFICATION } from "./workbench-contract.mjs";

const protectedTools = new Set(["resolve_redmine_issue", "resolve_redmine_issues", "log_redmine_time"]);

async function knowledgeRequest(path: string, body: Record<string, unknown>) {
	const baseUrl = process.env[WORKBENCH_API_ENV];
	if (!baseUrl) throw new Error("工作台知识查询服务未配置");
	const response = await fetch(`${baseUrl}${path}`, {
		method: "POST",
		headers: { "content-type": "application/json" },
		body: JSON.stringify({
			...body,
			run_id: process.env[WORK_RUN_ID_ENV] || undefined,
			actor: process.env[KNOWLEDGE_ACTOR_ENV] === "scout" ? "scout" : "main",
		}),
		signal: AbortSignal.timeout(10_000),
	});
	const data = await response.json().catch(() => ({}));
	if (!response.ok) throw new Error(String(data.detail || "知识查询服务调用失败"));
	return data;
}

const SCOUT_TIMEOUT_MS = 60 * 1000;
// 只读知识探查固定使用 luna；gateway-fallback 按知识探查角色隔离，
// 网关持续失败时 scout 直接失败并提示主代理改用 knowledge_search 直查，不切档
const SCOUT_MODEL = "s2a/gpt-6-luna";
// 止损（2026-09-03）：回合上限管不住并发查询量（实测单次探查 38 连查），按查询次数设预算并对
// 连续低产出熔断。scout 每次探查独立 spawn 子进程，下面的模块级状态天然就是单次探查作用域。
const SCOUT_SEARCH_BUDGET = 4;
const SCOUT_LOW_YIELD_LIMIT = 2;
let scoutSearchCalls = 0;
let scoutLowYieldStreak = 0;
let scoutSearchStopped = false;
const scoutSeenPaths = new Set<string>();
const SCOUT_SYSTEM_PROMPT = `你是知识库探查子代理（scout），只回答给定的探查问题，不做任何开发工作。
可用工具只有 knowledge_search 和 knowledge_read。工作方式：
1. 先用 knowledge_read 读相关域的 wiki/<域>/_index.md 建立导航再进实体页；页内 [[链接]] 指针要跟进；域索引的状态规则同样适用。
2. 检查每页 status 与 applies_to：retired 仅跟进 superseded_by；review_sources/review 只能作为未验证线索；legacy 需要当前证据，unknown 不代表通用。
3. 只处理主 Agent 直接查询后仍需跨页归纳的具体问题；最多回读 3 篇最相关实体页，knowledge_read 尽量带 section 只取所需章节，没有具体入口、字段或业务约束增量就收敛。
4. 结论只能建立在你读过的页上，search 摘录不能当证据。
5. knowledge_search 总预算 ${SCOUT_SEARCH_BUDGET} 次；禁止单个词的查询（至少组合两个概念），与已发查询高度重合的换词重试无意义。
6. 收到「低产出熔断」提示后必须停止搜索：诚实的 not_found 加具体的 searched 清单，比继续换词更有价值；知识库是持续积累的，当前找不到就收敛，不要穷举关键词。
7. 每条 evidence 必须标 relevance：direct=该页直接描述本问题涉及的对象/链路/地区的约定；analogy=其他地区、对象或场景的同类规则，仅供类比。conclusion 先写 direct 的结论；analogy 内容合并成末尾一句并注明「仅类比」，不要逐条展开。
最终消息必须是纯 JSON（无 markdown 围栏、无多余文字）：
{"conclusion": "直接回答问题，≤2000字", "confidence": "high|medium|low", "not_found": false,
 "evidence": [{"path": "wiki/…", "section": "章节名或null", "point": "该页支撑结论的一句话", "relevance": "direct|analogy"}],
 "searched": ["查证过的域/索引页/关键词"], "followup_paths": ["建议主代理回读的页"]}
未找到相关知识时 not_found=true、evidence=[]，searched 必须具体列出查过哪些域、索引和关键词。`;

function getPiInvocation(args: string[]): { command: string; args: string[] } {
	const currentScript = process.argv[1];
	const isBunVirtualScript = currentScript?.startsWith("/$bunfs/root/");
	if (currentScript && !isBunVirtualScript && fs.existsSync(currentScript)) {
		return { command: process.execPath, args: [currentScript, ...args] };
	}
	const execName = nodePath.basename(process.execPath).toLowerCase();
	if (!/^(node|bun)(\.exe)?$/.test(execName)) return { command: process.execPath, args };
	return { command: "pi", args };
}

// 返工轮去重（2026-09-03）：scout 子进程零记忆，把本任务已读页清单注入探查任务文本，
// 避免跨轮重复通读；证据回读校验仍在服务端（actor=scout read 事件按任务级累计）。
async function fetchPriorKnowledgeContext(): Promise<string> {
	try {
		const baseUrl = process.env[WORKBENCH_API_ENV];
		if (!baseUrl) return "";
		const response = await fetch(`${baseUrl}/api/workbench/items/${process.env[WORK_ITEM_ID_ENV]}/knowledge/context`, { signal: AbortSignal.timeout(10_000) });
		if (!response.ok) return "";
		const context: any = await response.json().catch(() => null);
		const readPaths: string[] = (Array.isArray(context?.read_paths) ? context.read_paths : []).map(String).filter(Boolean).slice(0, 30);
		if (!readPaths.length) return "";
		const reasons = new Map<string, string>(
			(Array.isArray(context?.adopted) ? context.adopted : []).map((entry: any): [string, string] => [String(entry?.path || ""), String(entry?.reason || "") + (entry?.usage === "clue" ? " [仅排查线索]" : "")]),
		);
		const lines = readPaths.map((path) => {
			const reason = reasons.get(path);
			return `- ${path}${reason ? `（已采用：${reason.slice(0, 120)}）` : ""}`;
		});
		return `\n本任务此前已读过的知识页（避免重复通读，聚焦增量；要作为证据引用的页仍须自行 knowledge_read 回读）：\n${lines.join("\n")}`;
	} catch {
		return "";
	}
}

function runScoutProcess(question: string, domains: string[] | undefined, priorContext: string): Promise<{ status: string; finalText: string; durationMs: number }> {
	const gatePath = fileURLToPath(import.meta.url);
	const task = `探查问题：${question}${domains?.length ? `\n限定知识域：${domains.join("、")}` : ""}${priorContext}`;
	const args = [
		"--mode", "json", "-p", "--no-session",
		"--model", SCOUT_MODEL,
		"--extension", gatePath,
		"--tools", "knowledge_search,knowledge_read",
		"--append-system-prompt", SCOUT_SYSTEM_PROMPT,
		task,
	];
	const started = Date.now();
	return new Promise((resolve) => {
		const invocation = getPiInvocation(args);
		const proc = spawn(invocation.command, invocation.args, {
			shell: false,
			stdio: ["ignore", "pipe", "pipe"],
			env: { ...process.env, [KNOWLEDGE_ACTOR_ENV]: "scout", PI_SUBAGENT: "1" },
		});
		let buffer = "";
		let finalText = "";
		let timedOut = false;
		const processLine = (line: string) => {
			if (!line.trim()) return;
			let event: any;
			try {
				event = JSON.parse(line);
			} catch {
				return;
			}
			if (event.type === "message_end" && event.message?.role === "assistant") {
				for (const part of event.message.content || []) {
					if (part.type === "text" && String(part.text || "").trim()) finalText = part.text;
				}
			}
		};
		proc.stdout.on("data", (data) => {
			buffer += data.toString();
			const lines = buffer.split("\n");
			buffer = lines.pop() || "";
			for (const line of lines) processLine(line);
		});
		proc.stderr.on("data", () => {});
		let forceKill: ReturnType<typeof setTimeout> | undefined;
		const timer = setTimeout(() => {
			timedOut = true;
			proc.kill("SIGTERM");
			forceKill = setTimeout(() => {
				if (proc.exitCode === null) proc.kill("SIGKILL");
			}, 5000);
		}, SCOUT_TIMEOUT_MS);
		proc.on("close", () => {
			clearTimeout(timer);
			if (forceKill) clearTimeout(forceKill);
			if (buffer.trim()) processLine(buffer);
			resolve({ status: timedOut ? "timeout" : "ok", finalText, durationMs: Date.now() - started });
		});
		proc.on("error", () => {
			clearTimeout(timer);
			if (forceKill) clearTimeout(forceKill);
			resolve({ status: "spawn_failed", finalText, durationMs: Date.now() - started });
		});
	});
}

function parseScoutReport(text: string): Record<string, any> | null {
	const trimmed = text.trim().replace(/^```(?:json)?\s*/i, "").replace(/\s*```$/, "");
	const start = trimmed.indexOf("{");
	const end = trimmed.lastIndexOf("}");
	if (start < 0 || end <= start) return null;
	try {
		const parsed = JSON.parse(trimmed.slice(start, end + 1));
		return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : null;
	} catch {
		return null;
	}
}

export default function workbenchGate(pi: ExtensionAPI) {
	let mode = process.env[WORK_MODE_ENV] || "change";
	const reviewerEnabled = process.env[REVIEWER_ENABLED_ENV] !== "0";
	const restoreMode = (ctx?: Pick<ExtensionContext, "sessionManager">) => {
		const entry = ctx?.sessionManager.getBranch().findLast(entry => entry.type === "custom" && entry.customType === WORKBENCH_MODE_ENTRY);
		const stored = entry?.type === "custom" ? (entry.data as { mode?: string } | undefined)?.mode : undefined;
		if (contract.modes.includes(stored)) mode = stored;
	};
	pi.on("before_agent_start", async (event, ctx) => {
		if (process.env.PI_SUBAGENT === "1") return;
		restoreMode(ctx);
		const systemPrompt = event.systemPrompt.replace(/\n?## Pi 独立任务复核\s*\n[\s\S]*?(?=\n## |$)/, "\n");
		const guidance = buildWorkbenchGuidance({ mode, reviewerEnabled, itemId: process.env[WORK_ITEM_ID_ENV],
			packagePath: process.env[contract.env.work_package] || process.env[contract.env.work_package_candidate], taskContext: event.prompt });
		return { systemPrompt: `${systemPrompt}\n\n${guidance}` };
	});
	pi.registerCommand("workbench-reload", {
		description: "重新加载工作台扩展、Skill、Prompt 和上下文文件",
		handler: async (_args, ctx) => {
			await ctx.reload();
		},
	});

	pi.on("tool_call", async (event, ctx) => {
		restoreMode(ctx);
		const packagePath = process.env[contract.env.work_package] || process.env[contract.env.work_package_candidate];
		const artifactReason = fuyunArtifactWriteReason(event.toolName, event.input, ctx.cwd, packagePath && nodePath.join(packagePath, contract.work_package.evidence_dir));
		if (artifactReason) return { block: true, reason: artifactReason };
		const reviewerReason = reviewerDisabledReason(event.toolName, event.input, reviewerEnabled);
		if (reviewerReason) return { block: true, reason: reviewerReason };
		const reviewContextError = await prepareWorkbenchReview(pi, event, ctx, mode);
		if (reviewContextError) return reviewContextError;
		if (protectedTools.has(event.toolName)) {
			return { block: true, reason: "Redmine 状态只能在工作台复核通过后更新" };
		}

		const investigationReason = mode === "investigate" ? investigationMutationReason(event.toolName, event.input as Record<string, unknown>, ctx.cwd) : undefined;
		if (investigationReason) {
			const confirmed = await ctx.ui.confirm("升级为普通变更", investigationReason);
			if (!confirmed) return { block: true, reason: "用户保留探索模式，本次修改未执行" };
			mode = "change";
			pi.appendEntry(WORKBENCH_MODE_ENTRY, { mode, changedAt: new Date().toISOString() });
			ctx.ui.notify(WORKBENCH_MODE_NOTIFICATION, "info");
			return { block: true, reason: "任务已升级为普通变更；工作台正在初始化工作包，请重新执行本次操作。" };
		}

		return undefined;
	});

	pi.registerTool({
		name: "ask_workbench",
		label: "请求用户处理阻塞",
		description: "仅业务口径冲突、授权范围变化、不可逆操作或无法自行查得且影响实施的必要信息，才向用户提问并等待；先查当前配置、记录和已有回复。样本不足、业务待验、矩阵/格式和复核次数问题按系统指令自行处理，不请求批准放行。提问简述已完成改动、必须由用户决定的事项及影响。",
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

	pi.registerTool({
		name: "prepare_delivery",
		label: "校验并生成交付材料",
		description: "合并差量 updates，校验并生成报告/结果JSON/验收矩阵。requirements 按预置 id、platform_changes 按 target、acceptance 按层 id 合并，runtime/report 按字段合并。平台对象由本轮快照差异自动补入，手填未覆盖对象或业务说明即可。自动带入本轮当前行为版本的 verification_records/reviewer，并同步 runtime 验收层。改动说明可复用已填需求结论，关闭 Reviewer 时补 standards/spec。校验失败不落盘，修正后重传本次更新；check_only 仅预览，内容未变复用已有结果。",
		parameters: Type.Object({
			check_only: Type.Optional(Type.Boolean()),
			updates: Type.Optional(Type.Object({
				behavior_revision: Type.Optional(Type.Integer({ minimum: 1, description: "行为逻辑变化才递增；仅补文档、证据或重复验证保持版本" })),
				requirements: Type.Optional(Type.Array(Type.Object({
					id: Type.String(), entry: Type.Optional(Type.String()), target: Type.Optional(Type.String()),
					change: Type.Optional(Type.String()), status: Type.Optional(Type.Union([Type.Literal("pending"), Type.Literal("covered"), Type.Literal("n/a")])),
					verification: Type.Optional(Type.Union([Type.Literal("pending"), Type.Literal("passed"), Type.Literal("failed"), Type.Literal("n/a")])),
					evidence: Type.Optional(Type.String({ description: "引用已有证据路径或 verification_records，不抄录完整过程" })),
				}), { maxItems: 100 })),
				platform_changes: Type.Optional(Type.Array(Type.Object({
					target: Type.String({ description: "实际平台对象 type:id；Git 代码和工作包文件不填此处" }), name: Type.Optional(Type.String()), change: Type.Optional(Type.String()),
					code: Type.Optional(Type.String({ description: "实际 formCode/viewCode/编排编码，不以对象 ID 代替" })),
					code_path: Type.Optional(Type.String({ description: "实际 JSON 属性路径、SQL 节点或事件位置" })),
					code_before: Type.Optional(Type.String({ description: "相关 SQL/JS/配置修改前片段；未知留空并在 change 说明" })),
					code_after: Type.Optional(Type.String({ description: "相关 SQL/JS/配置修改后片段，不传完整平台对象" })),
					status: Type.Optional(Type.Union([Type.Literal("applied"), Type.Literal("reverted")])),
					version_before: Type.Optional(Type.String({ description: "真实修改前版本，未知填空字符串" })),
					version_after: Type.Optional(Type.String({ description: "真实修改后版本，未知填空字符串" })),
					evidence: Type.Optional(Type.String()),
				}), { maxItems: 100 })),
				runtime: Type.Optional(Type.Object({
					status: Type.Optional(Type.Union([Type.Literal("pending"), Type.Literal("passed"), Type.Literal("failed"), Type.Literal("n/a")])),
					method: Type.Optional(Type.Union([Type.Literal("none"), Type.Literal("api"), Type.Literal("business"), Type.Literal("manual")])),
					evidence: Type.Optional(Type.String()),
				})),
				acceptance: Type.Optional(Type.Array(Type.Object({
					id: Type.Union([Type.Literal("scope"), Type.Literal("platform"), Type.Literal("code"), Type.Literal("data"), Type.Literal("runtime"), Type.Literal("evidence")]),
					status: Type.Optional(Type.Union([Type.Literal("pending"), Type.Literal("passed"), Type.Literal("failed"), Type.Literal("n/a")])),
					evidence: Type.Optional(Type.String()),
				}), { maxItems: 6 })),
				report: Type.Optional(Type.Object({
					change: Type.Optional(Type.String()), verification: Type.Optional(Type.String()), todo: Type.Optional(Type.String()),
					standards: Type.Optional(Type.String()), spec: Type.Optional(Type.String()),
					deliverables: Type.Optional(Type.Array(Type.Object({ title: Type.String(), path: Type.String({ description: "工作包内实际成果文件的相对路径" }) }), { maxItems: 30 })),
				})),
				failure_evidence: Type.Optional(Type.Array(Type.Object({
					symptom: Type.String(), observed: Type.String(), source: Type.String(), decision: Type.String(), hypothesis: Type.Optional(Type.String()),
				}), { maxItems: 50 })),
			})),
		}),
		async execute(_toolCallId, params) {
			const result = await knowledgeRequest(`/api/workbench/items/${process.env[WORK_ITEM_ID_ENV]}/delivery/prepare`, params);
			return { content: [{ type: "text", text: JSON.stringify(result, null, 2) }], details: result, isError: !result.valid };
		},
	});

	pi.registerTool({
		name: "knowledge_search",
		label: "查询知识库",
		description: "默认先用本工具围绕具体对象和行为直接查询一次，再回读最相关的 1–2 篇实体页；没有具体增量就停止，转当前代码/配置调查。sources 是有效/存量候选，review_sources 仅供排查，retired 默认排除；仅项目名匹配不算有效候选。关键结论仍须 knowledge_read 回读，Skill 不在检索范围。",
		parameters: Type.Object({
			question: Type.String({ description: "要向知识库提出的具体问题" }),
			domains: Type.Optional(Type.Array(Type.String({ description: "可选知识域目录名，例如 _fuyun 或客户实例域" }))),
			limit: Type.Optional(Type.Integer({ minimum: 1, maximum: 10 })),
		}),
		async execute(_toolCallId, params) {
			const isScout = process.env[KNOWLEDGE_ACTOR_ENV] === "scout";
			if (isScout && scoutSearchStopped) {
				return { content: [{ type: "text", text: `知识库连续 ${SCOUT_LOW_YIELD_LIMIT} 次查询没有发现新页面，已停止继续探查。请基于已有证据收敛；证据不足就 not_found=true。` }] };
			}
			if (isScout && scoutSearchCalls >= SCOUT_SEARCH_BUDGET) {
				return { content: [{ type: "text", text: `查询预算（${SCOUT_SEARCH_BUDGET} 次）已用完。停止搜索，基于已读页收敛结论；证据不足就 not_found=true，并在 searched 里列出已查关键词。` }] };
			}
			if (isScout) scoutSearchCalls += 1;
			try {
				const result = await knowledgeRequest(`/api/workbench/items/${process.env[WORK_ITEM_ID_ENV]}/knowledge/search`, params as Record<string, unknown>);
				let text = JSON.stringify(result, null, 2);
				if (isScout) {
					const paths = [...(Array.isArray((result as any).sources) ? (result as any).sources : []),
						...(Array.isArray((result as any).review_sources) ? (result as any).review_sources : [])]
						.map((source: any) => String(source?.path || ""))
						.filter(Boolean);
					const freshCount = paths.filter((path: string) => !scoutSeenPaths.has(path)).length;
					for (const path of paths) scoutSeenPaths.add(path);
					if (freshCount === 0) scoutLowYieldStreak += 1;
					else scoutLowYieldStreak = 0;
					const lines: string[] = [];
					if (scoutLowYieldStreak >= SCOUT_LOW_YIELD_LIMIT) {
						scoutSearchStopped = true;
						lines.push(`⚠️ 低产出熔断：连续 ${scoutLowYieldStreak} 次查询未产出新知识页，该主题很可能无知识库覆盖。停止换词重试，转为回读已有最相关页或直接 not_found 收尾。`);
					}
					lines.push(text, `[预算] 已用 ${scoutSearchCalls}/${SCOUT_SEARCH_BUDGET}`);
					text = lines.join("\n");
				}
				return { content: [{ type: "text", text }] };
			} catch (error) {
				return { content: [{ type: "text", text: `知识查询失败：${error instanceof Error ? error.message : String(error)}` }] };
			}
		},
	});

	pi.registerTool({
		name: "knowledge_read",
		label: "读取知识原文",
		description: "读取 wiki/ 下的知识页或指定章节，同时返回整页状态、适用范围和替代来源；retired 仅供历史查阅，review 仅作线索。",
		parameters: Type.Object({
			path: Type.String({ description: "知识页相对路径，例如 wiki/_fuyun/表模型写入.md" }),
			section: Type.Optional(Type.String({ description: "可选的 Markdown 标题，不含 #" })),
		}),
		async execute(_toolCallId, params) {
			try {
				const result = await knowledgeRequest(`/api/workbench/items/${process.env[WORK_ITEM_ID_ENV]}/knowledge/read`, params as Record<string, unknown>);
				return { content: [{ type: "text", text: JSON.stringify(result, null, 2) }] };
			} catch (error) {
				return { content: [{ type: "text", text: `知识读取失败：${error instanceof Error ? error.message : String(error)}` }] };
			}
		},
	});

	pi.registerTool({
		name: "knowledge_adopt",
		label: "标记采用知识",
		description: "仅在已读取的知识页实际影响当前任务结论或实现时调用；retired 禁止采用，review 只能以 usage=clue 记录线索。",
		parameters: Type.Object({
			path: Type.String({ description: "已通过 knowledge_read 读取的知识页路径" }),
			reason: Type.String({ description: "该页对当前任务产生的具体影响及适用范围核对依据" }),
			usage: Type.Optional(Type.Union([Type.Literal("rule"), Type.Literal("clue")], { description: "默认 rule；review 页仅允许 clue，表示排查线索" })),
			section: Type.Optional(Type.String({ description: "采用的 Markdown 章节标题，不含 #" })),
			read_hash: Type.Optional(Type.String({ description: "knowledge_read 返回的 read_hash，用于关联实际读过的版本" })),
		}),
		async execute(_toolCallId, params) {
			try {
				await knowledgeRequest(`/api/workbench/items/${process.env[WORK_ITEM_ID_ENV]}/knowledge/adopt`, params as Record<string, unknown>);
				return { content: [{ type: "text", text: "已记录知识采用情况。" }] };
			} catch (error) {
				return { content: [{ type: "text", text: `知识采用记录失败：${error instanceof Error ? error.message : String(error)}` }] };
			}
		},
	});

	pi.registerTool({
		name: "knowledge_scout",
		label: "知识库探查",
		description:
			"仅在主 Agent 已直接查询、但仍需跨页归纳既有设计时使用，不是默认开工步骤；未命中不自动升级探查。60 秒预算、最多 4 次搜索，找不到就收敛；超时或失败不重试同一问题，转当前代码/配置调查。已知对象、字段或接口请直接 knowledge_search 并回读最相关的 1–2 篇实体页。",
		parameters: Type.Object({
			question: Type.String({ description: "要探查的具体问题" }),
			domains: Type.Optional(Type.Array(Type.String({ description: "可选知识域目录名，例如 _fuyun 或客户实例域" }))),
		}),
		async execute(_toolCallId, params) {
			const { question, domains } = params as { question: string; domains?: string[] };
			const outcome = await runScoutProcess(question, domains, await fetchPriorKnowledgeContext());
			let status = outcome.status;
			let report: Record<string, any> = {};
			if (status === "ok") {
				const parsed = parseScoutReport(outcome.finalText);
				if (parsed && Array.isArray(parsed.evidence) && parsed.evidence.every((item: any) => item && ["direct", "analogy"].includes(item.relevance))) report = parsed;
				else status = "invalid_output";
			}
			const evidence = (Array.isArray(report.evidence) ? report.evidence : [])
				.filter((item: any) => item && typeof item === "object" && item.path)
				.slice(0, 5)
				.map((item: any) => ({
					path: String(item.path),
					section: item.section ? String(item.section) : null,
					point: String(item.point || "见该页").slice(0, 500),
				relevance: item.relevance,
				}));
			const payload = {
				question,
				status,
				conclusion: String(report.conclusion ?? "").slice(0, 2000),
				confidence: ["high", "medium", "low"].includes(report.confidence) ? report.confidence : undefined,
				not_found: Boolean(report.not_found),
				evidence,
				searched: (Array.isArray(report.searched) ? report.searched : []).slice(0, 10).map((entry: any) => String(entry).slice(0, 300)),
				followup_paths: (Array.isArray(report.followup_paths) ? report.followup_paths : []).slice(0, 5).map((entry: any) => String(entry)),
				duration_ms: outcome.durationMs,
			};
			try {
				await knowledgeRequest(`/api/workbench/items/${process.env[WORK_ITEM_ID_ENV]}/knowledge/scout`, payload);
			} catch (error) {
				return { content: [{ type: "text", text: `知识探查未入账：${error instanceof Error ? error.message : String(error)}。请改用 knowledge_search 直查。` }] };
			}
			if (status !== "ok") {
				return { content: [{ type: "text", text: `知识探查失败（${status}）。请改用 knowledge_search 直查。` }] };
			}
			const lines: string[] = [];
			if (payload.not_found) {
				lines.push("探查结论：未找到相关知识。");
				if (payload.searched.length) lines.push(`查证范围：${payload.searched.join("；")}`);
			} else {
				lines.push(`探查结论（confidence: ${payload.confidence || "未标"}）：`);
				lines.push(payload.conclusion);
				lines.push(...formatScoutEvidence(evidence, payload.followup_paths));
			}
			lines.push("提醒：采用任何结论前必须自己用 knowledge_read 回读证据页原文，探查子代理的读取不满足 knowledge_adopt 校验。");
			return { content: [{ type: "text", text: lines.join("\n") }] };
		},
	});
}
