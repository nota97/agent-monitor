import assert from "node:assert/strict";
import fs from "node:fs";
import net from "node:net";
import path from "node:path";
import { spawnSync } from "node:child_process";
import test from "node:test";
import { psqlUnique, uniqueSql, resolveUniqueTarget } from "../extensions/fuyun-schema.mjs";

test("真实PostgreSQL：唯一约束生效，非空表和重复建约束事务回滚", async t => {
	const root = fs.mkdtempSync("/tmp/fuyun-schema-pg-");
	const data = path.join(root, "data");
	let started = false;
	t.after(() => {
		if (started) spawnSync("/opt/homebrew/bin/pg_ctl", ["-D", data, "stop", "-m", "immediate", "-w"], { timeout: 15000 });
		fs.rmSync(root, { recursive: true, force: true });
	});
	const listener = net.createServer();
	await new Promise(resolve => listener.listen(0, "127.0.0.1", resolve));
	const port = listener.address().port;
	await new Promise(resolve => listener.close(resolve));
	const password = "local-test-secret:with\\escapes";
	const passfile = path.join(root, "init-password");
	fs.writeFileSync(passfile, password + "\n", { mode: 0o600 });
	const init = spawnSync("/opt/homebrew/bin/initdb", ["-D", data, "-U", "schema_test", "-A", "scram-sha-256", `--pwfile=${passfile}`, "--no-locale", "-E", "UTF8"], { encoding: "utf8", timeout: 20000 });
	assert.equal(init.status, 0, init.stderr);
	const start = spawnSync("/opt/homebrew/bin/pg_ctl", ["-D", data, "-l", path.join(root, "server.log"), "-o", `-h 127.0.0.1 -p ${port} -k ${root}`, "start", "-w", "-t", "15"], { encoding: "utf8", timeout: 20000 });
	assert.equal(start.status, 0, start.stderr);
	started = true;
	const config = { attributes: [
		{ name: "url", value: `jdbc:postgresql://127.0.0.1:${port}/postgres?currentSchema=ics` },
		{ name: "username", value: "schema_test" }, { name: "password", value: password },
	] };
	await psqlUnique(config, `CREATE SCHEMA ics;
CREATE TABLE ics.t_gw_empty (id varchar(32) PRIMARY KEY, trade_code varchar(20), business_code varchar(20));
CREATE TABLE ics.t_gw_used (id varchar(32) PRIMARY KEY, trade_code varchar(20), business_code varchar(20));
INSERT INTO ics.t_gw_used VALUES ('1', 'org', 'code');
SELECT '{}'::json;`);
	const p = { tableName: "t_gw_empty", constraintName: "uk_empty_code", columns: ["trade_code", "business_code"] };
	assert.deepEqual(await psqlUnique(config, uniqueSql(p, "ics").sql), { tableName: p.tableName, constraintName: p.constraintName, columns: p.columns, type: "u", validated: true });
	await assert.rejects(psqlUnique(config, uniqueSql(p, "ics").sql), /事务失败/);
	await assert.rejects(psqlUnique(config, uniqueSql({ ...p, tableName: "t_gw_used", constraintName: "uk_used_code" }, "ics").sql), /事务失败/);
	assert.deepEqual(await psqlUnique(config, "SELECT json_build_object('n', count(*)) FROM pg_constraint WHERE conname='uk_used_code';"), { n: 0 });
	await psqlUnique(config, "INSERT INTO ics.t_gw_empty VALUES ('a', 'org', 'code'); SELECT '{}'::json;");
	await assert.rejects(psqlUnique(config, "INSERT INTO ics.t_gw_empty VALUES ('b', 'org', 'code'); SELECT '{}'::json;"), /事务失败/);
	await psqlUnique(config, "ALTER ROLE schema_test SET search_path=ics; CREATE TABLE ics.t_gw_resolved (id varchar(32) PRIMARY KEY, trade_code varchar(20), business_code varchar(20)); SELECT '{}'::json;");
	const noSchema = { attributes: config.attributes.map(a => a.name === "url" ? { ...a, value: a.value.split('?')[0] } : a) };
	const targetPayload = { ...p, tableName: "t_gw_resolved", constraintName: "uk_resolved_code" };
	const expected = ["id", "trade_code", "business_code"];
	const target = await resolveUniqueTarget(noSchema, targetPayload, expected);
	assert.equal(target.schema, "ics");
	assert.equal(await psqlUnique(noSchema, uniqueSql(targetPayload, target.schema, target.tableOid).readback), null);
	await psqlUnique(noSchema, uniqueSql(targetPayload, target.schema, target.tableOid).sql);
	await psqlUnique(config, "DROP TABLE ics.t_gw_resolved; CREATE TABLE ics.t_gw_resolved (id varchar(32) PRIMARY KEY, trade_code varchar(20), business_code varchar(20)); SELECT '{}'::json;");
	await assert.rejects(psqlUnique(noSchema, uniqueSql(targetPayload, target.schema, target.tableOid).sql), /DB_EXECUTION_FAILED/);
	await psqlUnique(config, "CREATE SCHEMA secondary; CREATE TABLE secondary.t_gw_resolved (id varchar(32)); ALTER ROLE schema_test SET search_path=ics,secondary; SELECT '{}'::json;");
	await assert.rejects(resolveUniqueTarget(noSchema, targetPayload, expected), /DS_SCHEMA_UNRESOLVED/);
	await assert.rejects(psqlUnique({ attributes: noSchema.attributes.map(a => a.name === "password" ? { ...a, value: "wrong-password" } : a) }, "SELECT '{}'::json;"), /DB_AUTH_FAILED/);
});
