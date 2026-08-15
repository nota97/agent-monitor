import assert from "node:assert/strict";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { commandConfirmationReason, writeConfirmationReason } from "../extensions/workbench-gate-policy.mjs";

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
