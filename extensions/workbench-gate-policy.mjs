import os from "node:os";
import path from "node:path";

// 收窄版（2026-08-14）：install 类与裸 ssh/scp/rsync 放行——危险载荷（ssh 内含 rm -rf 等）
// 已由 gali-workflow 的 isDangerous 对整条命令兜底；rsync 仅在带 --delete 时确认。
const guardedCommands = [
	/\bgit\s+push\b/i,
	/\b(launchctl|docker|kubectl)\b/i,
	/\brsync\b[^\n]*--delete/i,
];

const temporaryRoots = [os.tmpdir(), "/tmp", "/private/tmp"].map((root) => path.resolve(root));
const galiXXXRoot = "/Users/gali/GALIXXX";

function isInside(target, root) {
	const relative = path.relative(root, target);
	return relative === "" || (relative !== ".." && !relative.startsWith(`..${path.sep}`) && !path.isAbsolute(relative));
}

export function commandConfirmationReason(command) {
	return guardedCommands.some((pattern) => pattern.test(command)) ? `执行受限命令：\n${command}` : undefined;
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
