import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { createHash } from "node:crypto";
import { registerFuyunSchema, uniqueSql } from "../extensions/fuyun-schema.mjs";

const Type = new Proxy({}, { get: () => () => ({}) });
const columns = ["id", "create_by", "create_time", "update_by", "update_time", "sys_org_code", "trade_code", "business_code"].map(colCode => ({ colCode, colName: colCode, colType: "varchar", colLength: 100, isKey: colCode === "id" ? "Y" : "N", isNull: colCode === "id" ? "N" : "Y" }));
const table = () => ({ groupId: "app1", tableName: "t_gw_master", tableDesc: "主数据", dsCode: "ics", actAppColList: structuredClone(columns) });
const unique = () => ({ groupId: "app1", tableName: "t_gw_master", constraintName: "uk_master_code", columns: ["trade_code", "business_code"] });
const er = () => ({ groupId: "app1", objCode: "tGwMasterObj", objName: "主数据模型", objRelation: { tableKey: "t_gw_master", tableComment: "主数据", type: "main", children: [], fks: [] } });
function fixture(t) {
	const root = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "fuyun-schema-test-")));
	t.after(() => fs.rmSync(root, { recursive: true, force: true }));
	let tool;
	const state = { root, requests: [], dbCalls: [], physical: false, confirms: 0, confirmed: true };
	const deps = {
		baseUrl: value => value || "http://test.invalid", payload: value => ({ text: value }),
		evidenceDir: () => path.join(root, "evidence"), stateDir: path.join(root, "state"),
		withMutation: run => run(),
		request: async (_base, _cwd, endpoint, method, raw) => {
			state.requests.push({ endpoint, method });
			const url = new URL(endpoint, "http://test.invalid");
			const suffix = url.pathname.split("/").at(-1);
			const body = raw && JSON.parse(raw);
			let result;
			if (suffix === "queryById" && url.pathname.includes("actAppGroup")) result = { id: "app1" };
			else if (suffix === "getTableByTableName") result = state.cachedNull ? null : state.model ?? null;
			else if (suffix === "queryPageAll") result = { total: state.model ? 1 : 0, records: state.model ? [state.model] : [] };
			else if (suffix === "queryById" && url.pathname.includes("actAppTable")) {
				assert.equal(url.searchParams.get("id"), state.model?.id);
				const { columns, ...header } = state.model;
				result = header;
			} else if (suffix === "queryActAppColByMainId") {
				assert.equal(url.searchParams.get("id"), state.model?.id);
				result = state.model.columns;
			} else if (suffix === "getDbAllTables") {
				if (state.probeFails) return { status: 500, json: { success: false } };
				result = state.existingPhysical || state.physical ? [{ tableName: "t_gw_master" }] : [];
			}
			else if (suffix === "add" && url.pathname.includes("actAppTable")) {
				assert.equal(body.isSync, "0"); assert.equal(body.isExternal, "0");
				state.model = { ...body, columns: body.actAppColList.map(col => ({ ...col, colCode: col.colCode.replace(/_([a-z])/g, (_, c) => c.toUpperCase()) })) };
				if (state.badColumns) state.model.columns.pop();
				result = "保存成功"; // 平台不返回新ID。
			} else if (suffix === "createTable") {
				state.physical = true;
				if (state.timeout) throw new Error("模拟服务已提交、客户端超时");
				result = state.concurrentCreated ? "created" : "ok";
			} else if (suffix === "getTableMeta") {
				if (!state.physical) return { status: 500, json: { success: false } };
				result = { tableName: "t_gw_master", tableType: "table", columns: structuredClone(columns) };
				if (state.badType) result.columns[0].colType = "number";
			} else if (suffix === "list") result = { total: state.existingEr ? 1 : 0, records: state.existingEr ? [{ objCode: "tGwMasterObj" }] : [] };
			else if (suffix === "checkCode") {
				if (state.globalErConflict) return { status: 200, json: { success: false } };
				result = null;
			} else if (suffix === "add") { state.object = body; result = "保存成功"; }
			else if (suffix === "queryById") result = state.object;
			else if (suffix === "getSysDatasourceConfigByKey") result = { datasourceKey: "ics", url: "jdbc:postgresql://localhost/business", username: "test-user", password: "never-print-this-secret" };
			else throw new Error("未模拟端点：" + endpoint);
			return { status: 200, json: { success: true, result } };
		},
		psql: async (config, sql) => {
			assert.equal(config.password, "never-print-this-secret");
			state.dbCalls.push(sql);
			if (sql.includes("'searchPath'")) return { database: "business", tables: [{ schema: "ics", oid: "12345", columns: columns.map(c => c.colCode) }] };
			if (sql.startsWith("BEGIN")) {
				state.constraintExists = true;
				if (state.ddlTimeout) throw new Error("模拟DDL提交后超时");
			}
			return state.constraintExists ? { tableName: "t_gw_master", constraintName: "uk_master_code", columns: ["trade_code", "business_code"], type: "u", validated: true } : null;
		},
	};
	registerFuyunSchema({ registerTool(def) { tool = def; } }, Type, deps);
	state.run = (action, payload, extra = {}) => tool.execute("test", { action, payload: JSON.stringify(payload), ...extra }, undefined, undefined, {
		cwd: root, ui: { confirm: async () => { state.confirms++; return state.confirmed; }, notify() {} },
	});
	state.writes = () => state.requests.filter(r => r.method === "POST");
	state.seedRegistered = (overrides = {}) => {
		const p = table(), id = "2c5a434b936e4bfa8ac71b6d37d62a9f";
		const hash = value => createHash("sha256").update(JSON.stringify(value)).digest("hex");
		const evidence = path.join(root, "evidence");
		fs.mkdirSync(evidence, { recursive: true });
		const journalDir = path.join(root, "state", "fuyun-schema", hash(evidence));
		fs.mkdirSync(journalDir, { recursive: true });
		state.model = { ...p, id, isSync: "0", columns: structuredClone(columns) };
		const saved = { base: "http://test.invalid", id, payload: p, payloadHash: hash(p), status: "pending", phase: "/api/eform/manage/actAppTable/add", before: { metadata: null, physical: [] }, auditPath: path.join(evidence, "legacy-audit.json"), ...overrides };
		state.journal = path.join(journalDir, `${hash([saved.base, p.groupId, p.tableName])}-table.json`);
		fs.writeFileSync(state.journal, JSON.stringify(saved));
		return id;
	};
	state.seedUniquePending = (overrides = {}) => {
		const hash = value => createHash("sha256").update(JSON.stringify(value)).digest("hex");
		const p = unique(), evidence = path.join(root, "evidence");
		const dir = path.join(root, "state", "fuyun-schema", hash(evidence));
		const saved = { base: "http://test.invalid", id: "unique-id", payload: p, payloadHash: hash(p), status: "pending", error: "数据源必须明确 currentSchema=ics，且具备内部用户名/密码", plan: uniqueSql(p, "ics"), auditPath: path.join(evidence, "legacy-unique.json"), ...overrides };
		state.uniqueJournal = path.join(dir, `${hash([saved.base, p.groupId, p.tableName])}-${hash(["unique", p])}.json`);
		fs.writeFileSync(state.uniqueJournal, JSON.stringify(saved));
	};
	return state;
}

test("表名接口持续缓存null时，新注册表按ID及全部列完成建表、ER和唯一约束", async t => {
	const f = fixture(t); f.cachedNull = true;
	assert.match((await f.run("table", table(), { apply: true })).content[0].text, /创建完成/);
	await f.run("er", er(), { apply: true });
	await f.run("unique", unique(), { apply: true });
	assert.equal(f.requests.filter(r => r.endpoint.includes("getTableByTableName")).length, 0);
});

test("旧pending记录先recover只读确认注册，再resume仅对原ID建一次物理表", async t => {
	const f = fixture(t), id = f.seedRegistered(); f.cachedNull = true;
	assert.match((await f.run("table", table(), { recover: true })).content[0].text, /已注册待建表/);
	assert.equal(f.writes().length, 0);
	assert.equal(JSON.parse(fs.readFileSync(f.journal)).status, "pending");
	assert.match((await f.run("table", table(), { resume: true })).content[0].text, /创建完成/);
	assert.deepEqual(f.writes().map(r => r.endpoint), [`/api/eform/manage/actAppTable/createTable?id=${id}`]);
	assert.equal(f.model.id, id);
	assert.equal(JSON.parse(fs.readFileSync(f.journal)).status, "complete");
	await f.run("table", table(), { recover: true });
	assert.equal(f.writes().length, 1);
});

test("resume在已注册元数据不符、物理表探查失败或状态非0时拒绝写入", async t => {
	for (const change of [f => { f.model.groupId = "other"; }, f => { f.model.columns.pop(); }, f => { f.model.isSync = "2"; }, f => { f.probeFails = true; }]) {
		const f = fixture(t); f.seedRegistered(); change(f);
		await assert.rejects(f.run("table", table(), { resume: true }));
		assert.equal(f.writes().length, 0);
	}
});

test("曾尝试createTable但结果未知时，resume不能再次发起建表", async t => {
	const f = fixture(t); f.seedRegistered({ phase: "/api/eform/manage/actAppTable/createTable" });
	await assert.rejects(f.run("table", table(), { resume: true }), /尝试过物理建表|仅回读/);
	assert.equal(f.writes().length, 0);
});

test("管理员已完成物理表时，resume仅回读，保留原ID", async t => {
	const f = fixture(t), id = f.seedRegistered(); f.physical = true; f.model.isSync = "1";
	await f.run("table", table(), { resume: true });
	assert.equal(f.writes().length, 0);
	assert.equal(JSON.parse(fs.readFileSync(f.journal)).id, id);
});

test("预演完整字段，且不认证、不发送平台请求", async t => {
	const f = fixture(t);
	assert.match((await f.run("table", table())).content[0].text, /结构预演/);
	assert.equal(f.requests.length, 0);
});

test("表头无ID响应仍按工具指定ID回读物理字段，随后创建ER和唯一约束", async t => {
	const f = fixture(t);
	assert.match((await f.run("table", table(), { apply: true })).content[0].text, /创建完成/);
	assert.equal(f.writes().length, 2);
	await f.run("er", er(), { apply: true });
	assert.equal(f.object.objCode, "tGwMasterObj");
	assert.equal(JSON.parse(f.object.objRelation).tableKey, "t_gw_master");
	const result = await f.run("unique", unique(), { apply: true });
	assert.match(result.content[0].text, /Liquibase/);
	assert.equal(f.confirms, 1);
	assert.match(f.dbCalls.find(sql => sql.startsWith("BEGIN")), /LOCK TABLE "ics"\."t_gw_master" IN ACCESS EXCLUSIVE MODE/);
	const writes = f.writes().length;
	await f.run("table", table(), { apply: true });
	await f.run("unique", unique(), { apply: true });
	assert.equal(f.writes().length, writes);
	assert.equal(f.dbCalls.filter(sql => sql.startsWith("BEGIN")).length, 1);
	const evidence = fs.readdirSync(path.join(f.root, "evidence")).map(name => fs.readFileSync(path.join(f.root, "evidence", name), "utf8")).join();
	assert.doesNotMatch(evidence + JSON.stringify(result), /never-print-this-secret/);
});

test("七要素、单主键、字段码、类型和任意SQL在认证前被拒绝", async t => {
	const f = fixture(t);
	for (const mutate of [
		p => p.actAppColList.pop() && p.actAppColList.shift(),
		p => p.actAppColList[1].isKey = "Y",
		p => p.actAppColList[1].colCode = "createBy",
		p => p.actAppColList[1].colCode = "batch_no",
		p => p.actAppColList[1].colDefaultVal = "1; DROP TABLE x",
		p => p.actAppColList[1].colType = "varchar); DROP TABLE x",
		p => p.tableName = "sys_permission",
		p => p.dsCode = "fuyun",
	]) {
		const p = table(); mutate(p);
		await assert.rejects(f.run("table", p, { apply: true }));
	}
	assert.equal(f.requests.length, 0);
});

test("已有物理表拒绝；不允许将存量表登记为本任务新表", async t => {
	const f = fixture(t); f.existingPhysical = true;
	await assert.rejects(f.run("table", table(), { apply: true }), /物理表已存在/);
	assert.equal(f.writes().length, 0);
	await assert.rejects(f.run("unique", unique(), { apply: true }), /当前工作包/);
	assert.equal(f.dbCalls.length, 0);
});

test("提交后超时保留pending，重复执行不发写请求，recover只读通过", async t => {
	const f = fixture(t); f.timeout = true;
	await assert.rejects(f.run("table", table(), { apply: true }), /超时/);
	const writes = f.writes().length;
	await assert.rejects(f.run("table", table(), { apply: true }), /recover=true/);
	await assert.rejects(f.run("er", er(), { apply: true }), /待核查/);
	assert.match((await f.run("table", table(), { recover: true })).content[0].text, /创建完成/);
	assert.equal(f.writes().length, writes);
});

test("接口返回已存在标志时，不将并发创建的物理表认领为本任务新表", async t => {
	const f = fixture(t); f.concurrentCreated = true;
	await assert.rejects(f.run("table", table(), { apply: true }), /未返回ok/);
	await assert.rejects(f.run("table", table(), { recover: true }), /不能认领/);
	await assert.rejects(f.run("unique", unique(), { apply: true }), /待核查/);
	assert.equal(f.dbCalls.length, 0);
});

test("列缺失、类型不匹配不会被成功HTTP响应掩盖", async t => {
	for (const flag of ["badColumns", "badType"]) {
		const f = fixture(t); f[flag] = true;
		await assert.rejects(f.run("table", table(), { apply: true }), /回读不一致|属性不一致/);
		await assert.rejects(f.run("table", table(), { apply: true }), /待核查/);
	}
});

test("ER跨应用、全局重码、子表关系都不能创建", async t => {
	const f = fixture(t);
	await f.run("table", table(), { apply: true });
	f.globalErConflict = true;
	await assert.rejects(f.run("er", er(), { apply: true }), /平台调用失败/);
	assert.equal(f.writes().length, 2);
	f.globalErConflict = false; f.model.groupId = "other";
	await assert.rejects(f.run("er", er(), { apply: true }), /目标应用/);
	const p = er(); p.objRelation.children = [{ tableKey: "x" }];
	await assert.rejects(f.run("er", p, { apply: true }), /独立单表/);
});

test("唯一约束确认拒绝后只有只读预检，不发DDL，允许之后重新确认", async t => {
	const f = fixture(t);
	await f.run("table", table(), { apply: true });
	f.confirmed = false;
	assert.match((await f.run("unique", unique(), { apply: true })).content[0].text, /未获确认/);
	assert.equal(f.dbCalls.filter(sql => sql.startsWith("BEGIN")).length, 0);
	f.confirmed = true;
	await f.run("unique", unique(), { apply: true });
	assert.equal(f.dbCalls.filter(sql => sql.startsWith("BEGIN")).length, 1);
});

test("旧连接预检失败：recover确认实际schema且DDL未发出，resume复用原确认仅执行一次", async t => {
	const f = fixture(t);
	await f.run("table", table(), { apply: true });
	f.seedUniquePending();
	const recovered = await f.run("unique", unique(), { recover: true });
	assert.match(recovered.content[0].text, /实际schema=ics/);
	assert.match(recovered.content[0].text, /resume=true/);
	assert.equal(f.dbCalls.filter(sql => sql.startsWith("BEGIN")).length, 0);
	await f.run("unique", unique(), { resume: true });
	assert.equal(f.confirms, 0);
	assert.equal(f.dbCalls.filter(sql => sql.startsWith("BEGIN")).length, 1);
	assert.equal(JSON.parse(fs.readFileSync(f.uniqueJournal)).status, "complete");
});

test("曾发DDL、旧错误来源未知时，目录未见约束也不放开resume", async t => {
	for (const previous of [{ phase: "unique-ddl", ddlNotStarted: false }, { error: "unknown execution failure" }]) {
		const f = fixture(t);
		await f.run("table", table(), { apply: true });
		f.seedUniquePending(previous);
		const result = await f.run("unique", unique(), { recover: true });
		assert.match(result.content[0].text, /不能重发/);
		await assert.rejects(f.run("unique", unique(), { resume: true }), /已发送或状态未知/);
		assert.equal(f.dbCalls.filter(sql => sql.startsWith("BEGIN")).length, 0);
	}
});

test("DDL提交后超时，recover核查已存在约束完成收尾，不再执行DDL", async t => {
	const f = fixture(t);
	await f.run("table", table(), { apply: true }); f.ddlTimeout = true;
	await assert.rejects(f.run("unique", unique(), { apply: true }), /DDL提交后超时/);
	assert.match((await f.run("unique", unique(), { recover: true })).content[0].text, /创建完成/);
	assert.equal(f.dbCalls.filter(sql => sql.startsWith("BEGIN")).length, 1);
});

test("unique恢复前确认的OID变化时拒绝发送DDL", async t => {
	const f = fixture(t);
	await f.run("table", table(), { apply: true });
	f.seedUniquePending({ phase: "unique-preflight", ddlNotStarted: true, resumeReady: true, connectionProof: { database: "business", schema: "ics", tableOid: "99999" } });
	await assert.rejects(f.run("unique", unique(), { resume: true }), /DS_TARGET_CHANGED/);
	assert.equal(f.dbCalls.filter(sql => sql.startsWith("BEGIN")).length, 0);
});
