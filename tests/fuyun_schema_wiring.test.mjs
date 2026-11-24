import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { loadExtensions } from "/Users/gali/.nvm/versions/node/v22.19.0/lib/node_modules/@earendil-works/pi-coding-agent/dist/core/extensions/loader.js";

test("工作台 Pi 注册受控建表、ER 与唯一约束入口", async () => {
	const root = fs.mkdtempSync(path.join(os.tmpdir(), "schema-wiring-"));
	try {
		const { extensions, errors } = await loadExtensions(["/Users/gali/.pi/agent/extensions/gali-workflow.ts"], root);
		assert.deepEqual(errors, []);
		assert.ok(extensions[0].tools.has("fuyun_schema"), "当前 Pi 尚未注册基础对象创建工具");
		assert.equal(extensions[0].tools.has("fuyun_race_check"), false, "竞态检查不应新增可见工具");
		const write = extensions[0].tools.get("fuyun_write").definition.execute;
		for (const endpoint of ["actAppTable/add", "actAppTable/addAndCreateTable", "actAppTable/createTable?id=12345", "actAppTable/autoCreateObject?id=12345", "actAppObject/add"]) {
			await assert.rejects(write("test", {
				base_url: "http://test.invalid", target: "table:12345",
				snapshot_endpoint: "/api/eform/manage/actAppTable/queryById?id=12345",
				write_endpoint: "/api/eform/manage/" + endpoint,
				payload: "{}", verify_assertions: '{"result.tableName":"x"}',
			}, undefined, undefined, { cwd: root }), /不是受支持/);
		}
	} finally {
		fs.rmSync(root, { recursive: true, force: true });
	}
});
