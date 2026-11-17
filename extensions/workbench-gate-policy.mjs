import os from "node:os";
import path from "node:path";

export function reviewerDisabledReason(toolName, input, enabled) {
	if (enabled || toolName !== "subagent") return undefined;
	const requests = [input, ...(input.tasks || []), ...(input.chain || [])];
	if (requests.some(request => request.agent === "reviewer")) {
		return "本任务已关闭独立 Reviewer，请由主 Agent 完成 Standards / Spec 自检后交人工验收。";
	}
	return undefined;
}

// 收窄版（2026-08-14）：install 类与裸 ssh/scp/rsync 放行——危险载荷（ssh 内含 rm -rf 等）
// 已由 gali-workflow 的 isDangerous 对整条命令兜底；rsync 仅在带 --delete 时确认。
const guardedCommands = [
	/\bgit\s+push\b/i,
	/\b(launchctl|docker|kubectl)\b/i,
	/\brsync\b[^\n]*--delete/i,
];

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
const galiXXXRoot = "/Users/gali/GALIXXX";

function isInside(target, root) {
	const relative = path.relative(root, target);
	return relative === "" || (relative !== ".." && !relative.startsWith(`..${path.sep}`) && !path.isAbsolute(relative));
}

export function commandConfirmationReason(command) {
	return guardedCommands.some((pattern) => pattern.test(command)) ? `执行受限命令：\n${command}` : undefined;
}

export function investigationMutationReason(toolName, input = {}, cwd = process.cwd()) {
	if (toolName === "write" || toolName === "edit") {
		const target = String(input.path ?? input.file_path ?? "");
		if (target && temporaryRoots.some((root) => isInside(path.resolve(cwd, target), root))) return undefined;
		return "探索任务默认只读，修改文件前需要升级为普通变更。";
	}
	if (["fuyun_write", "fuyun_create", "fuyun_batch_apply"].includes(toolName)) return "探索任务默认只读，写入浮云配置前需要升级为普通变更。";
	if (toolName !== "bash") return undefined;
	const command = String(input.command || "");
	return investigationMutationCommands.some((pattern) => pattern.test(command)) || fileCallsMutate(command) || redirectsMutate(command)
		? "探索任务默认只读，执行该修改命令前需要升级为普通变更。"
		: undefined;
}

export function writeConfirmationReason(target, cwd) {
	const resolved = path.resolve(cwd, target);
	if (
		isInside(resolved, path.resolve(cwd)) ||
		isInside(resolved, galiXXXRoot) ||
		temporaryRoots.some((root) => isInside(resolved, root))
	) return undefined;
	return `修改项目目录外文件：\n${resolved}`;
}
