import { createHash, randomUUID } from "node:crypto";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, realpathSync, rmSync, unlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { spawn } from "node:child_process";
import { isDeepStrictEqual } from "node:util";
import { WORK_MODE_ENV } from "./workbench-contract.mjs";

const TABLE = "/api/eform/manage/actAppTable/";
const OBJECT = "/api/eform/manage/actAppObject/";
const REQUIRED = ["id", "create_by", "create_time", "update_by", "update_time", "sys_org_code", "trade_code"];
const RESERVED = /^(?:prd_exp_|batch_no$|temp_flag$|temp_remark$|data_status$|update_flag$|temp_relation_id$)/;
const digest = (value) => createHash("sha256").update(JSON.stringify(value)).digest("hex");
const snake = (name) => name.replace(/[A-Z]/g, c => `_${c.toLowerCase()}`);
const quote = (name) => `"${identifier(name)}"`;
const message = (text) => ({ content: [{ type: "text", text }] });
function fuyunToolError(code, text, details = {}) {
	const failure = { error_code: code, message: text, ...details };
	const error = new Error(`[FUYUN_TOOL_ERROR]${JSON.stringify(failure)} ${text}`);
	error.code = code;
	error.fuyun_failure = failure;
	return error;
}
function identifier(value) {
	if (typeof value !== "string" || !/^[a-z][a-z0-9_]{0,62}$/.test(value)) throw new Error("名称须为不超过63字节的小写标识符");
	return value;
}
function only(object, keys) {
	if (!object || typeof object !== "object" || Array.isArray(object) || Object.keys(object).some(key => !keys.includes(key))) throw new Error(`仅支持字段：${keys.join("/")}`);
}
function requiredString(value, label) {
	if (typeof value !== "string" || !value.trim()) throw new Error(`${label} 必填`);
}
function tablePayload(p) {
	only(p, ["groupId", "tableName", "tableDesc", "dsCode", "actAppColList"]);
	identifier(p.tableName);
	if (/^(?:sys_|act_)/.test(p.tableName)) throw new Error("不可创建系统表或元数据表");
	requiredString(p.groupId, "groupId"); requiredString(p.tableDesc, "tableDesc"); identifier(p.dsCode);
	// 平台部分版本直接拼接表注释，先拒绝可中断SQL字面量的字符。
	if (/['\\\x00-\x1f]/.test(p.tableDesc)) throw new Error("tableDesc 不支持单引号、反斜杠或控制字符");
	if (["fuyun", "system", "master"].includes(p.dsCode)) throw new Error("建表仅允许业务数据源");
	if (!Array.isArray(p.actAppColList) || !p.actAppColList.length) throw new Error("actAppColList 必须包含完整字段");
	const codes = new Set();
	for (const col of p.actAppColList) {
		only(col, ["colCode", "colName", "colType", "colLength", "colPointLength", "isKey", "isNull", "orderNum", "showType", "isRequired"]);
		identifier(col.colCode); requiredString(col.colName, "colName");
		if (/_[0-9]+$/.test(col.colCode) || RESERVED.test(col.colCode) || codes.has(col.colCode)) throw new Error("字段重名或使用平台保留字段/数字后缀");
		codes.add(col.colCode);
		if (!["varchar", "clob", "blob", "number", "date"].includes(col.colType)) throw new Error("colType 仅支持平台类型 varchar/clob/blob/number/date，不能传 SQL");
		for (const key of ["colLength", "colPointLength", "orderNum"]) if (col[key] !== undefined && (!Number.isInteger(Number(col[key])) || Number(col[key]) < 0 || Number(col[key]) > 100000)) throw new Error(`${key} 不是合法长度/序号`);
		if (!["Y", "N"].includes(col.isKey) || !["Y", "N"].includes(col.isNull)) throw new Error("isKey/isNull 须明确为 Y/N");
		if (["varchar", "number"].includes(col.colType) && !(Number(col.colLength) > 0)) throw new Error("varchar/number 必须指定正数 colLength");
		if (col.colType === "number" && Number(col.colPointLength || 0) > Number(col.colLength)) throw new Error("数字小数位不可超过长度");
		if (col.colType === "number") col.colPointLength ??= 0;
	}
	if (REQUIRED.some(key => !codes.has(key))) throw new Error("新表必须包含七要素：" + REQUIRED.join("/"));
	const keys = p.actAppColList.filter(c => c.isKey === "Y");
	if (keys.length !== 1 || keys[0].colCode !== "id" || keys[0].isNull !== "N") throw new Error("仅允许 id 单主键且不可为空");
	return p;
}
function prepare(action, p) {
	if (action === "table") return tablePayload(p);
	if (action === "er") {
		only(p, ["groupId", "objCode", "objName", "objRelation"]);
		requiredString(p.groupId, "groupId"); requiredString(p.objName, "objName");
		if (typeof p.objCode !== "string" || !/^[A-Za-z][A-Za-z0-9_]{0,99}$/.test(p.objCode)) throw new Error("objCode 不是合法模型编码");
		const rel = typeof p.objRelation === "string" ? JSON.parse(p.objRelation) : p.objRelation;
		only(rel, ["tableKey", "tableComment", "type", "children", "fks"]);
		identifier(rel.tableKey);
		if (rel.type !== "main" || (rel.children !== undefined && (!Array.isArray(rel.children) || rel.children.length)) || (rel.fks !== undefined && (!Array.isArray(rel.fks) || rel.fks.length))) throw new Error("当前仅创建独立单表 ER：type=main，children/fks 为空");
		return { ...p, objRelation: JSON.stringify(rel) };
	}
	if (action !== "unique") throw new Error("action 只支持 table/er/unique");
	only(p, ["groupId", "tableName", "constraintName", "columns"]);
	requiredString(p.groupId, "groupId"); identifier(p.tableName); identifier(p.constraintName);
	if (!Array.isArray(p.columns) || !p.columns.length || p.columns.length > 16 || new Set(p.columns).size !== p.columns.length) throw new Error("columns 须为1–16个不重复物理列名");
	p.columns.forEach(identifier);
	return p;
}


function datasourceError(code, message) {
	return Object.assign(new Error(`[${code}] ${message}`), { code });
}

// 与平台createDataSource一致，以attributes的name/value为准；空顶层虚拟字段不覆盖属性。
export function parseFuyunDatasource(config) {
	let attrs;
	try { attrs = config?.attributes ?? JSON.parse(config?.attributesJson || "[]"); }
	catch { throw datasourceError("DS_ATTRIBUTES_INVALID", "数据源属性JSON无效"); }
	if (!Array.isArray(attrs) || attrs.some(a => !a || typeof a.name !== "string")) throw datasourceError("DS_ATTRIBUTES_INVALID", "数据源属性须为name/value数组");
	const fields = Object.fromEntries(attrs.map(a => [a.name, a.value]));
	for (const [key, code] of [["url", "DS_URL_MISSING"], ["username", "DS_USERNAME_MISSING"], ["password", "DS_PASSWORD_MISSING"]]) {
		fields[key] ??= config?.[key];
		if (typeof fields[key] !== "string" || !fields[key].length) throw datasourceError(code, `数据源内部${key}属性缺失`);
	}
	if (!fields.url.startsWith("jdbc:postgresql://")) throw datasourceError("DS_URL_UNSUPPORTED", "仅支持PostgreSQL JDBC连接");
	let url;
	try { url = new URL(fields.url.slice(5)); }
	catch { throw datasourceError("DS_URL_INVALID", "JDBC连接地址格式无效"); }
	if (url.username || url.password || url.searchParams.has("user") || url.searchParams.has("password")) throw datasourceError("DS_URL_CREDENTIALS", "凭证须在内部属性中，不能嵌在URL中");
	const currentSchema = url.searchParams.get("currentSchema") || undefined;
	if (currentSchema && currentSchema.split(",").some(s => !/^[a-z][a-z0-9_]{0,62}$/.test(s))) throw datasourceError("DS_SCHEMA_INVALID", "currentSchema格式不支持");
	let database;
	try { database = decodeURIComponent(url.pathname.slice(1)); }
	catch { throw datasourceError("DS_URL_INVALID", "数据库名称编码无效"); }
	if (!database || /[\r\n]/.test(database + fields.username + fields.password)) throw datasourceError("DS_CREDENTIAL_FORMAT", "数据库名或内部凭证格式不支持");
	const sslmode = url.searchParams.get("sslmode") || (url.searchParams.get("ssl") === "true" ? "verify-full" : undefined);
	if (sslmode && !["disable", "allow", "prefer", "require", "verify-ca", "verify-full"].includes(sslmode)) throw datasourceError("DS_SSL_INVALID", "JDBC sslmode不支持");
	return { host: url.hostname, port: url.port || "5432", database, username: fields.username, password: fields.password, currentSchema, sslmode };
}

// 连接来自平台数据源；密码仅写入短生命周期的0600 pgpass，SQL经stdin传递。
export async function psqlUnique(config, sql) {
	const fields = parseFuyunDatasource(config);
	const escape = (s) => String(s).replace(/\\/g, "\\\\").replace(/:/g, "\\:");
	const dir = mkdtempSync(join(tmpdir(), "fuyun-schema-auth-"));
	try {
		const passfile = join(dir, "pgpass");
		writeFileSync(passfile, [fields.host, fields.port, fields.database, fields.username, fields.password].map(escape).join(":") + "\n", { mode: 0o600 });
		const env = Object.fromEntries(Object.entries(process.env).filter(([key]) => !/^PG/.test(key)));
		if (fields.currentSchema) env.PGOPTIONS = `-c search_path=${fields.currentSchema}`;
		if (fields.sslmode) env.PGSSLMODE = fields.sslmode;
		return await new Promise((resolve, reject) => {
			const child = spawn("/opt/homebrew/bin/psql", ["-X", "--no-password", "-qAt", "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=sqlstate", "-h", fields.host, "-p", fields.port, "-U", fields.username, "-d", fields.database], { env: { ...env, PGPASSFILE: passfile, PGCONNECT_TIMEOUT: "10" }, stdio: ["pipe", "pipe", "pipe"] });
			let stdout = "", stderr = "";
			const timer = setTimeout(() => child.kill("SIGKILL"), 30000);
			child.stdout.on("data", data => { stdout += data; });
			child.stderr.on("data", data => { stderr = (stderr + data).slice(-8192); }); // 仅内部识别错误类别，原文绝不输出。
			child.on("error", () => { clearTimeout(timer); reject(datasourceError("DB_CLIENT_UNAVAILABLE", "psql无法启动")); });
			child.stdin.on("error", () => {});
			child.on("close", code => {
				clearTimeout(timer);
				if (code !== 0) {
					const category = /password authentication failed|no password supplied|28P01/.test(stderr) ? "DB_AUTH_FAILED" : /permission denied|42501/.test(stderr) ? "DB_PERMISSION_DENIED" : /could not connect|connection.*(?:refused|timed out)|timeout expired|could not translate host/i.test(stderr) ? "DB_CONNECT_FAILED" : "DB_EXECUTION_FAILED";
					return reject(datasourceError(category, "数据库请求或事务失败；凭证和原始错误已隐藏，若已发送DDL则先回读，禁止盲目重试"));
				}
				try { resolve(JSON.parse(stdout.trim())); } catch { reject(datasourceError("DB_READBACK_INVALID", "数据库回读不是合法JSON")); }
			});
			child.stdin.end(sql);
		});
	} finally { rmSync(dir, { recursive: true, force: true }); }
}

export function uniqueSql(p, schema, oid) {
	const table = `${quote(schema)}.${quote(p.tableName)}`, columns = p.columns.map(quote).join(", ");
	if (oid !== undefined && !/^\d+$/.test(String(oid))) throw new Error("目标表OID无效");
	const ddl = `ALTER TABLE ${table} ADD CONSTRAINT ${quote(p.constraintName)} UNIQUE (${columns});`;
	const readback = `SELECT coalesce((SELECT json_build_object('tableName', '${p.tableName}', 'constraintName', c.conname, 'type', c.contype, 'validated', c.convalidated, 'columns', (SELECT json_agg(a.attname ORDER BY k.n) FROM unnest(c.conkey) WITH ORDINALITY k(num,n) JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=k.num)) FROM pg_constraint c WHERE c.conrelid='${table}'::regclass AND c.conname='${p.constraintName}'), 'null'::json);`;
	return {
		ddl, readback,
		rollback: `ALTER TABLE ${table} DROP CONSTRAINT ${quote(p.constraintName)};`,
		sql: `BEGIN;\nSET LOCAL lock_timeout='5s';\nSET LOCAL statement_timeout='20s';\nLOCK TABLE ${table} IN ACCESS EXCLUSIVE MODE;\nDO $guard$ BEGIN ${oid === undefined ? "" : `IF '${table}'::regclass::oid <> ${oid} THEN RAISE EXCEPTION 'target table changed'; END IF; `}IF EXISTS (SELECT 1 FROM ${table} LIMIT 1) THEN RAISE EXCEPTION 'new table must be empty'; END IF; END $guard$;\n${ddl}\n${readback}\nCOMMIT;\n`,
	};
}

export async function resolveUniqueTarget(config, p, expectedColumns, run = psqlUnique) {
	parseFuyunDatasource(config);
	identifier(p.tableName);
	const probe = `SELECT json_build_object('database',current_database(),'searchPath',current_schemas(false),'tables',coalesce((SELECT json_agg(json_build_object('schema',n.nspname,'oid',c.oid::text,'columns',(SELECT json_agg(a.attname ORDER BY a.attnum) FROM pg_attribute a WHERE a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped))) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE c.relname='${p.tableName}' AND c.relkind IN ('r','p') AND n.nspname=ANY(current_schemas(false))), '[]'::json));`;
	const result = await run(config, probe);
	if (!Array.isArray(result?.tables) || result.tables.length !== 1) throw datasourceError("DS_SCHEMA_UNRESOLVED", "实际search_path内目标表不存在或同名表不唯一，未执行DDL");
	const target = result.tables[0];
	identifier(target.schema);
	if (/^pg_|^(?:fuyun|information_schema)$/.test(target.schema)) throw datasourceError("DS_SCHEMA_FORBIDDEN", "目标属于系统或元数据schema");
	if (!/^\d+$/.test(target.oid) || !Array.isArray(target.columns) || !isDeepStrictEqual([...target.columns].sort(), [...expectedColumns].sort())) throw datasourceError("DS_TABLE_MISMATCH", "数据库目录与该数据源下已注册表的完整列集合不一致");
	return { database: result.database, schema: target.schema, tableOid: target.oid, columns: target.columns };
}

export function registerFuyunSchema(pi, Type, deps) {
	pi.registerTool({
		name: "fuyun_schema", label: "Fuyun 基础对象创建",
		description: "受控新建物理表、独立单表ER及本任务新空表的唯一约束。凭证由工具内部消费；默认预演，apply=true首次执行；recover只读，resume仅恢复已证明未发送的物理建表或约束DDL。",
		promptGuidelines: [
			"按 table → unique（需要时）→ er 执行，先预演，再用完全相同报文 apply=true。",
			"pending 先 recover；只有已证明未发送物理建表或 DDL 才能 resume，已发送或结果未知只回读。跨环境交付纳入生成的 Liquibase 脚本。",
		],
		parameters: Type.Object({
			base_url: Type.Optional(Type.String()),
			action: Type.Union([Type.Literal("table"), Type.Literal("er"), Type.Literal("unique")]),
			payload: Type.Optional(Type.String({ description: "JSON报文；与payload_path二选一" })),
			payload_path: Type.Optional(Type.String({ description: "当前工作包evidence/内的JSON文件" })),
			apply: Type.Optional(Type.Boolean({ default: false })),
			recover: Type.Optional(Type.Boolean({ default: false, description: "仅核查上次不确定写入的结果" })),
			resume: Type.Optional(Type.Boolean({ default: false, description: "原报文恢复：table已注册但未尝试建表；unique经recover证明未发送DDL。与apply/recover互斥" })),
		}),
		async execute(_id, params, _signal, _onUpdate, ctx) {
			if (process.env.PI_SUBAGENT === "1") throw new Error("基础对象创建仅限主Agent");
			if (params.resume && (!["table", "unique"].includes(params.action) || params.apply || params.recover)) throw new Error("resume仅用于table/unique未执行阶段恢复，且与apply/recover互斥");
			const cwd = ctx?.cwd || process.cwd();
			const p = prepare(params.action, JSON.parse(deps.payload(params.payload, params.payload_path, cwd).text));
			const base = deps.baseUrl(params.base_url, cwd);
			if (!params.apply && !params.recover && !params.resume) return message(`[Fuyun 结构预演] ${params.action}\n${JSON.stringify(p, null, 2)}\n${params.action === "unique" ? "仅检查约束结构；执行前通过原数据源只读目录确认schema和表OID，再生成固定SQL。" : "未执行平台写入；apply=true前会核查名称、应用归属和物理结构。"}`);
			if (process.env[WORK_MODE_ENV] === "investigate") throw new Error("探索任务须升级为普通变更");
			return deps.withMutation(async () => {
				const evidencePath = deps.evidenceDir();
				mkdirSync(evidencePath, { recursive: true });
				const evidence = realpathSync(evidencePath);
				if (dirname(evidence) !== realpathSync(dirname(evidencePath))) throw new Error("evidence不能通过符号链接指向工作包外");
				const stateDir = join(deps.stateDir, "fuyun-schema", digest(evidence));
				mkdirSync(stateDir, { recursive: true });
				const name = p.tableName ?? JSON.parse(p.objRelation).tableKey;
				const key = digest([base, p.groupId, name]);
				const lock = join(deps.stateDir, `fuyun-schema-${digest([base, name])}.lock`);
				try { writeFileSync(lock, "schema mutation\n", { flag: "wx", mode: 0o600 }); }
				catch { throw new Error("同表结构操作正在执行或上次进程中断，请先核查锁文件：" + lock); }
				try {
					const request = async (endpoint, method = "GET", body) => {
						const r = await deps.request(base, cwd, endpoint, method, body === undefined ? undefined : JSON.stringify(body));
						if (r.status < 200 || r.status >= 300 || !r.json || r.json.success === false) throw new Error(`平台调用失败：${method} ${endpoint.split("?")[0]} HTTP ${r.status}；核查审计，勿盲目重试`);
						return r.json.result;
					};
					const group = await request(`/api/eform/manage/actAppGroup/queryById?id=${encodeURIComponent(p.groupId)}`);
					if (String(group?.id) !== p.groupId) throw new Error("groupId 应用归属核查失败");
					const journal = join(stateDir, `${key}-${params.action === "table" ? "table" : digest([params.action, p])}.json`);
					for (const file of readdirSync(stateDir)) {
						const other = join(stateDir, file);
						if (other !== journal && JSON.parse(readFileSync(other, "utf8")).status === "pending") throw new Error("本任务存在待核查的结构写入，请先 recover 原对象");
					}
					let state = existsSync(journal) ? JSON.parse(readFileSync(journal, "utf8")) : undefined;
					if (state && state.payloadHash !== digest(p)) throw new Error("与该表原创建报文不同；禁止覆盖或重复创建");
					if (state?.status === "pending" && !params.recover && !params.resume) throw new Error("上次结构写入结果待核查；使用相同报文 recover=true 只回读");
					if ((params.recover || params.resume) && !state) throw new Error("未找到本任务创建记录");
					if (params.recover && state.status === "prepared" && params.action !== "unique") throw new Error("尚未提交写入，无需recover；recover不会发起创建");
					if (params.resume && params.action === "table" && (state.status !== "pending" || state.phase !== TABLE + "add" || state.physicalCreateResult !== undefined)) throw new Error("resume仅允许已注册且从未尝试过物理建表的pending对象；其他情况仅回读recover");
					if (params.resume && params.action === "unique" && (state.status !== "pending" || state.phase !== "unique-preflight" || state.ddlNotStarted !== true || state.resumeReady !== true)) throw new Error("唯一约束须先recover确认未发送DDL且目录中不存在约束，才允许resume；已发送或状态未知时仅回读");
					const auditPath = state?.auditPath ?? join(evidence, `schema-${params.action}-${randomUUID()}.json`);
					state ??= { base, payloadHash: digest(p), id: randomUUID().replace(/-/g, ""), payload: p, auditPath, status: "prepared" };
					if (params.action !== "unique") state.rollback = {
						metadata: `DELETE ${params.action === "table" ? TABLE : OBJECT}delete?id=${state.id}`,
						note: params.action === "table" ? `仅供管理员确认后撤销：平台delete只删元数据；物理表${name}须确认仍无业务数据、无引用后另行删除。` : "仅供管理员确认后删除新ER；不自动撤销。",
					};
					const save = () => {
						writeFileSync(journal, JSON.stringify(state, null, 2) + "\n", { mode: 0o600 });
						writeFileSync(auditPath, JSON.stringify(state, null, 2) + "\n", { mode: 0o600 });
					};
					const post = async (endpoint, body) => { state.status = "pending"; state.phase = endpoint.split("?")[0]; save(); return request(endpoint, "POST", body); };
					// 表名接口可缓存创建前的null。列表仅用于发现；注册、续建和验收均绑定原ID。
					const findTable = async () => {
						const page = await request(TABLE + `queryPageAll?tableName=${name}&pageNo=1&pageSize=100`);
						if (!Array.isArray(page?.records) || !Number.isSafeInteger(Number(page.total)) || Number(page.total) < 0 || Number(page.total) > page.records.length) throw new Error("实体查重列表不完整，禁止创建");
						const matches = page.records.filter(row => row.tableName === name);
						if (matches.length > 1) throw new Error("同名实体不唯一，须核查稳定ID");
						return matches[0];
					};
					const getModelById = async id => {
						const model = await request(TABLE + `queryById?id=${encodeURIComponent(id)}`);
						if (String(model?.id) !== id || model.tableName !== name) throw new Error("实体模型ID/表名不一致");
						const columns = await request(TABLE + `queryActAppColByMainId?id=${encodeURIComponent(id)}`);
						return { ...model, columns };
					};
					const physicalExists = async dsCode => {
						const tables = await request(TABLE + `getDbAllTables?tableName=${name}&dsCode=${encodeURIComponent(dsCode)}`);
						if (!Array.isArray(tables) || tables.some(t => typeof t?.tableName !== "string")) throw new Error("物理表查重响应不完整");
						return { tables, exists: tables.some(t => t.tableName === name) };
					};
					const verifyColumns = (expected, columns, label) => {
						const expectedCols = expected.actAppColList.map(c => c.colCode).sort();
						if (!Array.isArray(columns) || !isDeepStrictEqual(columns.map(c => snake(c.colCode)).sort(), expectedCols) || columns.filter(c => c.isKey === "Y").map(c => snake(c.colCode)).join() !== "id") throw new Error(`${label}列集合或单主键回读不一致`);
						for (const col of expected.actAppColList) {
							const actual = columns.find(c => snake(c.colCode) === col.colCode);
							if (actual.colType !== col.colType || actual.isNull !== col.isNull || (["varchar", "number"].includes(col.colType) && Number(actual.colLength) !== Number(col.colLength)) || (col.colType === "number" && Number(actual.colPointLength || 0) !== Number(col.colPointLength || 0))) throw new Error(`${label}字段类型/长度/空值属性不一致：${col.colCode}`);
						}
					};
					const verifyMetadata = async (expected, id) => {
						const model = await getModelById(id);
						if (String(model?.id) !== id || model?.groupId !== expected.groupId || model?.dsCode !== expected.dsCode || model?.tableName !== name || model?.tableDesc !== expected.tableDesc) throw new Error("实体模型ID/应用/数据源/表名/描述不一致");
						verifyColumns(expected, model.columns, "元数据");
						return model;
					};
					const verifyTable = async (expected, id) => {
						const model = await verifyMetadata(expected, id);
						const physical = await request(TABLE + `getTableMeta?tableName=${name}&dsCode=${expected.dsCode}`);
						for (const [label, columns] of [["元数据", model.columns], ["物理表", physical?.columns]]) {
							verifyColumns(expected, columns, label);
						}
						if (physical.tableName !== name || physical.tableType !== "table") throw new Error("物理对象并非目标表");
						state.readback = { model, physical };
						return model;
					};
					try {
						if (params.action === "table") {
							if (state.physicalCreateResult === "created") throw new Error("建表接口报告物理表被并发创建，不能认领为本任务新表，请人工核查");
							if (state.status === "prepared") {
								if (await findTable()) throw new Error("实体模型已存在，禁止作为新表创建");
								const { tables, exists } = await physicalExists(p.dsCode);
								if (exists) throw new Error("物理表已存在，禁止新建");
								state.before = { metadata: null, physical: tables }; save();
								await post(TABLE + "add", { ...p, id: state.id, isSync: "0", isExternal: "0" });
							}
							const registered = await verifyMetadata(p, state.id);
							if (state.phase === TABLE + "add") {
								state.registration = { model: registered, verifiedAt: new Date().toISOString() }; save();
								const probe = await physicalExists(p.dsCode);
								if (probe.exists && !params.recover && !params.resume) throw new Error("物理表在注册期间被并发创建，停止认领，请核查");
								if (!probe.exists && params.recover) return message(`[Fuyun 已注册待建表] table:${state.id} 已按ID核对全部${registered.columns.length}列，物理表未创建，保持pending。\n仅需续建时使用原报文 resume=true；不再apply或注册。\n审计：${auditPath}`);
								if (!probe.exists) {
									if (registered.isSync !== "0") throw new Error("仅允许isSync=0的已注册对象续建；不修改同步状态");
									state.resumeBefore = { model: registered, physical: probe.tables }; save();
									state.physicalCreateResult = await post(TABLE + `createTable?id=${state.id}`); save();
									if (state.physicalCreateResult !== "ok") throw new Error("物理建表接口未返回ok，可能存在并发创建或版本差异，请先核查");
								}
							}
							await verifyTable(p, state.id);
						} else if (params.action === "er") {
							const found = await findTable();
							const model = found?.id ? await getModelById(String(found.id)) : undefined;
							if (!model?.id || model.groupId !== p.groupId) throw new Error("ER引用表不存在或不属于目标应用");
							const physical = await request(TABLE + `getTableMeta?tableName=${name}&dsCode=${encodeURIComponent(model.dsCode)}`);
							if (physical?.tableName !== name || physical.tableType !== "table" || !physical.columns?.some(c => c.colCode === "id" && c.isKey === "Y")) throw new Error("ER引用的物理表或id主键不存在");
							const endpoint = OBJECT + `list?${new URLSearchParams({ groupId: p.groupId, objCode: p.objCode, pageSize: "100", pageNo: "1" })}`;
							const list = await request(endpoint);
							if (!Array.isArray(list?.records) || Number(list.total) > list.records.length) throw new Error("ER查重响应不完整，请缩小编码范围");
							if (state.status === "prepared") {
								if (list.records.some(row => row.objCode === p.objCode)) throw new Error("ER编码已存在，禁止覆盖");
								await request(OBJECT + `checkCode?value=${encodeURIComponent(p.objCode)}`);
								state.before = list; save();
								await post(OBJECT + "add", { ...p, id: state.id });
							}
							const result = await request(OBJECT + `queryById?id=${state.id}`);
							if (String(result?.id) !== state.id || result.groupId !== p.groupId || result.objCode !== p.objCode || result.objName !== p.objName || !isDeepStrictEqual(typeof result.objRelation === "string" ? JSON.parse(result.objRelation) : result.objRelation, JSON.parse(p.objRelation))) throw new Error("ER目标字段回读不一致");
							state.readback = result;
						} else {
							// 旧版只在确认后、连接校验前置pending；仅此本地校验错误能证明尚未启动psql。
							if (!state.phase && state.error === "数据源必须明确 currentSchema=ics，且具备内部用户名/密码") {
								state.phase = "unique-preflight"; state.ddlNotStarted = true;
								state.approvedDdl = state.plan?.ddl;
							}
							if (state.status === "prepared" && !state.phase) { state.phase = "unique-preflight"; state.ddlNotStarted = true; }
							save();
							const createdPath = join(stateDir, `${key}-table.json`);
							const created = existsSync(createdPath) ? JSON.parse(readFileSync(createdPath, "utf8")) : undefined;
							if (created?.status !== "complete" || created.base !== base) throw new Error("唯一约束仅限本工具在当前工作包创建并验证的新表");
							state.tableId = created.id;
							await verifyTable(created.payload, created.id);
							state.before = state.readback;
							if (p.columns.some(c => !created.payload.actAppColList.some(col => col.colCode === c))) throw new Error("唯一约束引用不存在的字段");
							// 原数据源响应仅驻留工具内部，不保存或返回。
							const config = await request(`/api/system/sysDatasourceConfig/getSysDatasourceConfigByKey?key=${created.payload.dsCode}`);
							if (config?.datasourceKey !== created.payload.dsCode) throw datasourceError("DS_IDENTITY_MISMATCH", "业务数据源身份不一致");
							const run = deps.psql ?? psqlUnique;
							const connectionProof = await resolveUniqueTarget(config, p, created.payload.actAppColList.map(c => c.colCode), run);
							if (params.resume && state.connectionProof && ["database", "schema", "tableOid"].some(key => state.connectionProof[key] !== connectionProof[key])) throw datasourceError("DS_TARGET_CHANGED", "目标数据库/schema/表OID与恢复前核查不一致，未发送DDL");
							state.connectionProof = { dsCode: created.payload.dsCode, ...connectionProof };
							const plan = uniqueSql(p, connectionProof.schema, connectionProof.tableOid);
							const sqlPath = auditPath.replace(/\.json$/, ".liquibase.sql");
							writeFileSync(sqlPath, `--liquibase formatted sql\n--changeset workbench:${digest([base, p]).slice(0, 24)}\n${plan.ddl}\n--rollback ${plan.rollback}\n`, { mode: 0o600 });
							state.plan = { ...plan, sqlPath }; save();
							let result = await run(config, plan.readback);
							if (result === null) {
								if (params.recover) {
									state.resumeReady = state.ddlNotStarted === true && state.phase === "unique-preflight";
									if (state.resumeReady) { delete state.error; delete state.errorCode; }
									state.status = "pending"; save();
									return message(`[Fuyun 唯一约束待执行] 原数据源已连接，实际schema=${connectionProof.schema}，目录未发现目标约束，保持pending。\n${state.resumeReady ? "已确认未发送DDL，可使用原报文resume=true。" : "曾发送DDL或执行状态未知，仅允许回读，不能重发。"}\n审计：${auditPath}`);
								}
								if (state.ddlNotStarted !== true || state.phase !== "unique-preflight") throw new Error("唯一约束执行状态未知，仅允许recover，不能重发DDL");
								if (state.approvedDdl !== plan.ddl) {
									if (!ctx?.ui?.confirm || !await ctx.ui.confirm("新表唯一约束确认", `目标：${base} / ${connectionProof.schema}.${name}\n影响：1个约束，0业务行（非空表会拒绝）\n${plan.ddl}\n恢复：${plan.rollback}\n快照/审计：${auditPath}\nLiquibase：${sqlPath}`)) return message("[Fuyun 结构未执行] 唯一约束未获确认。");
									state.approvedDdl = plan.ddl;
								}
								state.status = "pending"; state.phase = "unique-ddl"; state.ddlNotStarted = false; state.resumeReady = false; save();
								result = await run(config, plan.sql);
								// 提交后再独立回读，不只采信同事务中的SELECT。
								result = await run(config, plan.readback);
							}
							if (result?.tableName !== name || result.constraintName !== p.constraintName || result.type !== "u" || result.validated !== true || !isDeepStrictEqual(result.columns, p.columns)) throw new Error("唯一约束目录回读不一致");
							state.readback = result;
						}
						state.status = "complete"; delete state.error; delete state.errorCode; save();
						const target = `${params.action === "er" ? "object" : "table"}:${params.action === "unique" ? state.tableId : state.id}`;
						ctx?.ui?.notify?.(`[Fuyun 创建完成] ${target}；审计：${auditPath}`, "info");
						return message(`[Fuyun 创建完成] ${params.action} ${target} 已通过结构回读。\n审计：${auditPath}${state.plan ? `\nLiquibase脚本（需纳入项目变更集）：${state.plan.sqlPath}` : ""}`);
						} catch (error) {
							const errorText = String(error?.message || error);
							const toolingError = !errorText.startsWith("[FUYUN_TOOL_ERROR]") && /回读/.test(errorText)
								? fuyunToolError(/接口/.test(errorText) ? "FUYUN_READBACK_ENDPOINT_MISSING" : "FUYUN_CONTRACT_MISMATCH", errorText, {
									tool: "fuyun_schema", operation: params.action, resume_strategy: "readback_only", safe_to_resume: true,
								})
								: error;
							if (toolingError !== error) error = toolingError;
						if (state.status === "complete") state.status = "pending";
						state.error = error.message; state.errorCode = error.code; save();
						if (state.status === "pending") ctx?.ui?.notify?.(`[Fuyun 创建待回读] schema:${name}；审计：${auditPath}`, "warning");
						throw new Error(`${error.message}；审计：${auditPath}`);
					}
				} finally { unlinkSync(lock); }
			});
		},
	});
}
