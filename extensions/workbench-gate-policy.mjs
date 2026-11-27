import os from "node:os";
import path from "node:path";

export function fuyunArtifactWriteReason(toolName, input = {}, cwd = process.cwd(), evidenceDir) {
	const forbidden = value => {
		const target = path.resolve(cwd, value);
		if (evidenceDir && isInside(target, path.resolve(evidenceDir))) return false;
		const parts = target.split(path.sep);
		return parts.some((part, index) => part === "db" && parts[index + 1] === "fuyun");
	};
	let blocked = false;
	if (toolName === "write" || toolName === "edit") {
		blocked = forbidden(String(input.path ?? input.file_path ?? ""));
	} else if (toolName === "bash") {
		const command = String(input.command || "");
		const paths = command.match(/[^\s"'`<>();,=]*\bdb\/fuyun(?:\/[^\s"'`<>();,=]*)?/g) || [];
		const scriptWrite = /\.(?:write_text|write_bytes|mkdir)\s*\(/.test(command);
		blocked = scriptWrite && paths.some(forbidden);
		for (const call of command.match(/\b(?:mkdir|cp|mv|tee|touch)\b[^;&|\n]*/g) || []) {
			const [name, ...args] = call.trim().split(/\s+/);
			const targets = args.filter(arg => !arg.startsWith("-"));
			const destinations = name === "cp" || name === "mv" ? targets.slice(-1) : targets;
			blocked ||= destinations.some(target => forbidden(target.replace(/^["']|["']$/g, "")));
		}
		for (const target of command.matchAll(/>>?\s*["']?([^\s"';|&]+)/g)) blocked ||= forbidden(target[1]);
	}
	return blocked ? "浮云配置、脚本副本及验证材料请写入当前任务工作包的 evidence/，不要写入后端 db/fuyun/；平台变更通过受控工具应用和回读。" : undefined;
}

export function reviewerDisabledReason(toolName, input, enabled) {
	if (enabled || toolName !== "subagent") return undefined;
	const requests = [input, ...(input.tasks || []), ...(input.chain || [])];
	if (requests.some(request => request.agent === "reviewer")) {
		return "本任务已关闭独立 Reviewer，请由主 Agent 完成 Standards / Spec 自检后交人工验收。";
	}
	return undefined;
}

// 探索期不可豁免的修改命令：装依赖、git 写操作、原地编辑、浮云 manage 接口、SQL 写。
const investigationMutationCommands = [
	/\binstall\b/,
	/\bgit\s+(?:add|commit|amend|merge|rebase|reset|restore|clean|checkout)\b/i,
	/\b(?:sed|perl)\s+(?:-[^\s]*i\b|--in-place)\b/i,
	/\/api\/eform\/manage\/[^\s"']+/i,
	/\b(?:insert|update|delete|truncate|alter\s+table|drop\s+table)\b/i,
];

// 文件命令区分大小写——RM-xxxxx 工单号常出现在命令里，不能命中 rm（2026-08-14 isDangerous 同款降噪）。
const investigationFileCalls = /\b(?:rm|mv|cp|mkdir|touch|tee)\b[^;&|\n]*/g;
const investigationRedirect = /(?:^|[;&|]\s*)(?:cat|printf|echo)\b[^\n;]*>>?/i;
// 写目标全部在 /tmp（或 $TMPDIR/$tmp 变量）、/dev/null 下时视为排查临时产物，免升级——
// 对齐 isDangerous 的 /tmp 自清理豁免；cp 只有目的地是写目标，mv/rm 连源头一起算。
const exemptWriteTarget = /^["']?(?:(?:\/private)?\/tmp\/|\$\{?(?:tmp|TMP)|\/dev\/null\b)/;

function fileCallsMutate(command) {
	const calls = command.match(investigationFileCalls) || [];
	return calls.some((call) => {
		const [name, ...rest] = call.trim().split(/\s+/);
		const targets = rest.filter((token) => token && !token.startsWith("-"));
		if (targets.length === 0) return true;
		const writeTargets = name === "cp" ? targets.slice(-1) : targets;
		return !writeTargets.every((token) => exemptWriteTarget.test(token));
	});
}

function redirectsMutate(command) {
	if (!investigationRedirect.test(command)) return false;
	const targets = command.match(/>>?\s*[^\s;|&]+/g) || [];
	return !targets.every((match) => exemptWriteTarget.test(match.replace(/^>>?\s*/, "")));
}

const temporaryRoots = [os.tmpdir(), "/tmp", "/private/tmp"].map((root) => path.resolve(root));

function isInside(target, root) {
	const relative = path.relative(root, target);
	return relative === "" || (relative !== ".." && !relative.startsWith(`..${path.sep}`) && !path.isAbsolute(relative));
}

export function investigationMutationReason(toolName, input = {}, cwd = process.cwd()) {
	if (toolName === "write" || toolName === "edit") {
		const target = String(input.path ?? input.file_path ?? "");
		if (target && temporaryRoots.some((root) => isInside(path.resolve(cwd, target), root))) return undefined;
		return "探索任务默认只读，修改文件前需要升级为普通变更。";
	}
	if (["fuyun_write", "fuyun_create", "fuyun_batch_apply"].includes(toolName)) return "探索任务默认只读，写入浮云配置前需要升级为普通变更。";
	if (toolName === "fuyun_schema" && (input.apply || input.recover || input.resume)) return "探索任务默认只读，创建基础对象前需要升级为普通变更。";
	if (toolName !== "bash") return undefined;
	const command = String(input.command || "");
	return investigationMutationCommands.some((pattern) => pattern.test(command)) || fileCallsMutate(command) || redirectsMutate(command)
		? "探索任务默认只读，执行该修改命令前需要升级为普通变更。"
		: undefined;
}
