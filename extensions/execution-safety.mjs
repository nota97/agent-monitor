import os from "node:os";
import path from "node:path";

const guardedCommands = [
	/\bgit\s+push\b/i,
	/\b(launchctl|docker|kubectl)\b/i,
	/\brsync\b[^\n]*--delete/i,
];
const temporaryRoots = [os.tmpdir(), "/tmp", "/private/tmp"].map(root => path.resolve(root));

function isInside(target, root) {
	const relative = path.relative(root, target);
	return relative === "" || (relative !== ".." && !relative.startsWith(`..${path.sep}`) && !path.isAbsolute(relative));
}

export function commandConfirmationReason(command) {
	return guardedCommands.some(pattern => pattern.test(command)) ? `执行受限命令：\n${command}` : undefined;
}

export function writeConfirmationReason(target, cwd) {
	const resolved = path.resolve(cwd, target);
	if (
		isInside(resolved, path.resolve(cwd)) ||
		isInside(resolved, "/Users/gali/GALIXXX") ||
		temporaryRoots.some(root => isInside(resolved, root))
	) return undefined;
	return `修改项目目录外文件：\n${resolved}`;
}
