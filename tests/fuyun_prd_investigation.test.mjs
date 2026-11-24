import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, rmSync, statSync, mkdtempSync, writeFileSync, mkdirSync, symlinkSync, readdirSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { createPrdConnection, normalizePrdBase, registerFuyunPrd } from '../extensions/fuyun-prd.mjs';

const owner = { cwd: '/tmp/prd-investigation-project', session: 'investigation' };
const original = { endpoint: '/api/eform/engine/viewEngine/queryViewListPage?viewCode=orders&pageSize=2&lang=en_US',
  method: 'POST', query_payload: { queryValue: [], stores: '{"company":"A"}' },
  page_path: '/view/redirect/orders', sec_lang: 'zh_CN', server_select: 'declare' };
const form = { endpoint: '/api/eform/engine/formEngine/getData?formKey=order&id=123' };
const response = (body, status = 200, headers = {}) => new Response(JSON.stringify(body), { status, headers });
const page = (records, total) => response({ success: true, code: 200, result: { records, total } });
function cleanup(t, connection, testOwner = owner) {
  t.after(() => {
    const directory = connection.evidence(testOwner).directory;
    connection.disconnect();
    if (directory) rmSync(directory, { recursive: true, force: true });
  });
}

test('完整API地址不能作为部署根地址，阻止真实记录中的重复路径404', () => {
  assert.throws(() => normalizePrdBase('https://customer.example/gw/api/eform/engine/viewEngine/queryViewListPage'), /部署根地址/);
  assert.equal(normalizePrdBase('https://customer.example/gw'), 'https://customer.example/gw');
});

test('原请求可精确重放，上下文与企业stores保留，覆盖参数有差异证据', async t => {
  const seen = [];
  const connection = createPrdConnection(async (url, options) => { seen.push({ url, ...options }); return page([], 0); });
  connection.connect('https://customer.example/gw', 'synthetic-replay-secret', owner, original);
  cleanup(t, connection);
  const first = await connection.query({ replay_id: 'original' }, owner);
  assert.equal(first.status, 'ok');
  assert.match(seen[0].url, /lang=en_US/);
  assert.equal(seen[0].headers.Referer, 'https://customer.example/gw/view/redirect/orders');
  assert.equal(seen[0].headers.secLang, 'zh_CN');
  assert.equal(seen[0].headers['X-Server-Select'], 'declare');
  assert.equal(JSON.parse(seen[0].body).stores, original.query_payload.stores);
  const next = await connection.query({ replay_id: first.query_id, query_payload: { ...original.query_payload, queryValue: [{ value: 'ORDER-2' }] } }, owner);
  assert(next.request_diff.some(change => change.path.startsWith('query_payload')));
  assert.equal(next.context_warnings.length, 0);
  assert(!JSON.stringify(next).includes('synthetic-replay-secret'));
  const changedLanguage = await connection.query({ replay_id: 'original', lang: 'zh_CN' }, owner);
  assert.match(seen.at(-1).url, /lang=zh_CN/);
  assert(changedLanguage.request_diff.some(change => change.path === 'endpoint'));
});

test('网络失败分类且保存脱敏失败证据，HTTP200业务500保留业务码和追踪ID', async t => {
  const connection = createPrdConnection(async () => { throw new TypeError('synthetic-network-secret'); });
  connection.connect('https://customer.example', 'synthetic-network-secret', owner);
  cleanup(t, connection);
  const failed = await connection.query(form, owner);
  assert.equal(failed.status, 'error');
  assert.equal(failed.error_kind, 'network');
  assert(failed.evidence_path);
  assert(!readFileSync(failed.evidence_path, 'utf8').includes('synthetic-network-secret'));
  const second = createPrdConnection(async () => response({ success: false, code: 500, message: '服务后端错误' }, 200, { 'x-request-id': 'req-123' }));
  second.connect('https://customer.example', 'synthetic-business-secret', owner);
  cleanup(t, second);
  const business = await second.query(form, owner);
  assert.equal(business.error_kind, 'business');
  assert.equal(business.business_code, 500);
  assert.equal(business.trace_ids['x-request-id'], 'req-123');
});

test('重放不能借用别的页面上下文，缺失上下文有提示且不自动补declare', async t => {
  let seen;
  const connection = createPrdConnection(async (_url, options) => { seen = options; return page([], 0); });
  connection.connect('https://customer.example', 'synthetic-context-secret', owner, original);
  cleanup(t, connection);
  await assert.rejects(connection.query({ replay_id: 'original', endpoint: original.endpoint.replace('orders', 'other') }, owner), /重放不能切换/);
  const result = await connection.query(form, owner);
  assert(result.context_warnings.some(text => text.includes('page_path')));
  assert(result.context_warnings.some(text => text.includes('lang')));
  assert.equal(seen.headers['X-Server-Select'], undefined);
  assert.equal(seen.headers.Referer, undefined);
  await assert.rejects(connection.query({ replay_id: 'original', method: 'DELETE' }, owner), /白名单/);
  await assert.rejects(connection.query({ replay_id: 'original', endpoint: '/api/eform/engine/formEngine/saveData' }, owner));
  connection.connect('https://other.example', 'synthetic-next-secret', owner);
  await assert.rejects(connection.query({ replay_id: result.query_id }, owner), /模板不存在/);
});

test('重放覆盖body及显式请求丢失企业stores、父子关联参数时均提示上下文风险', async t => {
  const connection = createPrdConnection(async () => page([], 0));
  const parentContext = { ...original, query_payload: { ...original.query_payload, fks: [{ colCode: 'head_id', queryValue: 'HEAD-1' }], parameterValue: [{ colCode: 'head_id', queryValue: 'HEAD-1' }] } };
  connection.connect('https://customer.example', 'synthetic-body-context', owner, parentContext);
  cleanup(t, connection);
  for (const request of [
    { replay_id: 'original', query_payload: { queryValue: [] } },
    { ...original, query_payload: { queryValue: [] } },
    { replay_id: 'original', query_payload: { ...parentContext.query_payload, stores: '{}' } },
  ]) {
    const result = await connection.query(request, owner);
    assert(result.context_warnings.some(text => text.includes('query_payload.stores')));
    const repeated = await connection.query({ replay_id: result.query_id }, owner);
    assert(repeated.context_warnings.some(text => text.includes('query_payload.stores')));
    if (!request.query_payload.fks) assert(result.context_warnings.some(text => text.includes('query_payload.fks')));
    if (!request.query_payload.parameterValue) assert(result.context_warnings.some(text => text.includes('query_payload.parameterValue')));
  }
  const changedParent = await connection.query({ replay_id: 'original', query_payload: { ...parentContext.query_payload, fks: [{ colCode: 'head_id', queryValue: 'HEAD-2' }] } }, owner);
  assert(changedParent.context_warnings.some(text => text.includes('query_payload.fks')));
  assert.equal((await connection.query({ replay_id: 'original' }, owner)).context_warnings.length, 0);
});

test('失败种类可区分，save_evidence=false也保存失败；取消不发网络请求', async t => {
  const cases = [
    [async () => new Response(null, { status: 302, headers: { Location: 'https://untrusted.example' } }), 'redirect'],
    [async () => new Response('<html>secret</html>'), 'invalid_json'],
    [async () => new Response('x', { headers: { 'content-length': '2000000' } }), 'response_too_large'],
    [async () => { throw new DOMException('secret', 'TimeoutError'); }, 'timeout'],
    [async () => response({ message: 'error' }, 500), 'http'],
  ];
  for (const [fetcher, kind] of cases) {
    const connection = createPrdConnection(fetcher);
    connection.connect('https://customer.example', 'synthetic-failure-secret', owner);
    cleanup(t, connection);
    const result = await connection.query({ ...form, save_evidence: false }, owner);
    assert.equal(result.error_kind, kind);
    assert(result.evidence_path);
    assert(!JSON.stringify(result).includes('synthetic-failure-secret'));
    assert.equal(connection.status(owner).connected, true);
  }
  let calls = 0;
  const cancelled = createPrdConnection(async () => { calls++; return page([], 0); });
  cancelled.connect('https://customer.example', 'synthetic-cancel-secret', owner);
  cleanup(t, cancelled);
  const controller = new AbortController();
  controller.abort();
  assert.equal((await cancelled.query(form, owner, controller.signal)).error_kind, 'cancelled');
  assert.equal(calls, 0);
});

test('长响应即使关闭存证也保存完整文件，输出包括多字节文本和大参数差异仍有界', async t => {
  const connection = createPrdConnection(async () => response({ code: 200, result: '中文'.repeat(20000) }));
  connection.connect('https://customer.example', 'synthetic-large-secret', owner, original);
  cleanup(t, connection);
  const result = await connection.query({ replay_id: 'original', query_payload: { value: 'x'.repeat(40000) }, save_evidence: false }, owner);
  assert.equal(result.truncated, true);
  assert(Buffer.byteLength(JSON.stringify(result)) < 50000);
  const full = JSON.parse(readFileSync(result.evidence_path));
  assert.equal(full.response.result.length, 40000);
  assert(full.request_diff.some(change => change.path.startsWith('query_payload')));
  assert.equal(statSync(result.evidence_path).mode & 0o777, 0o600);
  assert.equal(statSync(dirname(result.evidence_path)).mode & 0o777, 0o700);
});

test('整批网络前预检白名单，有业务失败即停止后续请求', async t => {
  let calls = 0;
  const connection = createPrdConnection(async () => { calls++; return calls === 2 ? response({ code: 500 }, 200) : page([], 0); });
  connection.connect('https://customer.example', 'synthetic-batch-secret', owner);
  cleanup(t, connection);
  for (const endpoint of ['/api/cs/data/list', '/api/eform/manage/actAppView/list', '/api/eform/engine/formEngine/saveData', '/api/system/dict/refleshCache']) {
    await assert.rejects(connection.batch([form, { endpoint }], owner), /白名单/);
  }
  assert.equal(calls, 0);
  await assert.rejects(connection.batch(Array(11).fill(form), owner), /1–10/);
  const result = await connection.batch([form, form, form], owner);
  assert.equal(result.status, 'error');
  assert.equal(result.executed, 2);
  assert.equal(calls, 2);
  assert.equal(result.results[1].error_kind, 'business');
});

test('真实HTTP两页20+7完整采集，关联条件和原页面上下文逐页保持', async t => {
  const seen = [];
  const rows = Array.from({ length: 27 }, (_, i) => ({ id: 'row-' + i, line: i + 1 }));
  const server = createServer(async (req, res) => {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const url = new URL(req.url, 'http://localhost');
    seen.push({ method: req.method, url, headers: req.headers, body: JSON.parse(Buffer.concat(chunks)) });
    const pageNo = Number(url.searchParams.get('pageNo'));
    res.setHeader('Content-Type', 'application/json');
    res.end(JSON.stringify({ code: 200, success: true, result: { records: rows.slice((pageNo - 1) * 20, pageNo * 20), total: rows.length, current: pageNo, size: 20, pages: 2 } }));
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => { server.closeAllConnections(); server.close(); });
  const connection = createPrdConnection();
  const base = `http://127.0.0.1:${server.address().port}/gw`;
  connection.connect(base, 'synthetic-pages-secret', owner, { ...original, endpoint: original.endpoint.replace('pageSize=2', 'pageSize=20') });
  cleanup(t, connection);
  const result = await connection.paginate({ replay_id: 'original' }, { max_pages: 3, max_rows: 100 }, owner);
  assert.equal(result.complete, true);
  assert.equal(result.collected, 27);
  assert.equal(result.total, 27);
  assert.equal(seen.length, 2);
  assert.deepEqual(seen.map(item => item.url.searchParams.get('pageNo')), ['1', '2']);
  for (const request of seen) {
    assert.equal(request.method, 'POST');
    assert.equal(request.headers.referer, base + original.page_path);
    assert.equal(request.headers['x-access-token'], 'synthetic-pages-secret');
    assert.deepEqual(request.body, original.query_payload);
  }
  const index = JSON.parse(readFileSync(result.evidence_index));
  assert.equal(index.entries.filter(item => item.kind === 'query').length, 2);
  assert.equal(index.entries.at(-1).kind, 'pagination');
});

test('分页遇到重复ID、总数漂移、缺ID、短页或错误结构均停止并标为不完整', async t => {
  const cases = [
    [[[{ id: 'a' }, { id: 'b' }], 3], [[{ id: 'b' }], 3], 'duplicate_id'],
    [[[{ id: 'a' }, { id: 'b' }], 3], [[{ id: 'c' }], 4], 'total_changed'],
    [[[{ id: 'a' }, {}], 2], undefined, 'missing_id'],
    [[[{ id: 'a' }], 3], undefined, 'count_mismatch'],
  ];
  for (const [first, second, reason] of cases) {
    let calls = 0;
    const connection = createPrdConnection(async () => { calls++; return page(...(calls === 1 ? first : second)); });
    connection.connect('https://customer.example', 'synthetic-page-case', owner, original);
    cleanup(t, connection);
    const result = await connection.paginate({ replay_id: 'original' }, { max_pages: 3, max_rows: 10 }, owner);
    assert.equal(result.status, 'incomplete');
    assert.equal(result.reason, reason);
    assert(calls <= 2);
  }
  const invalid = createPrdConnection(async () => response({ code: 200, result: [] }));
  invalid.connect('https://customer.example', 'synthetic-invalid-page', owner, original);
  cleanup(t, invalid);
  assert.equal((await invalid.paginate({ replay_id: 'original' }, {}, owner)).reason, 'invalid_page_structure');
});

test('自动分页严格限制请求次数和记录数，不把上限截断、业务失败当完整', async t => {
  let calls = 0;
  const connection = createPrdConnection(async url => {
    calls++;
    const n = Number(new URL(url).searchParams.get('pageNo'));
    return page([{ id: `${n}a` }, { id: `${n}b` }], 20);
  });
  connection.connect('https://customer.example', 'synthetic-cap', owner, original);
  cleanup(t, connection);
  assert.equal((await connection.paginate({ replay_id: 'original' }, { max_pages: 1 }, owner)).reason, 'max_pages');
  assert.equal(calls, 1);
  calls = 0;
  const capped = await connection.paginate({ replay_id: 'original' }, { max_pages: 10, max_rows: 3 }, owner);
  assert.equal(capped.reason, 'max_rows');
  assert.equal(capped.collected, 2);
  assert.equal(calls, 1);
  for (const limits of [{ max_pages: 11 }, { max_rows: 1001 }, { max_rows: 0 }]) await assert.rejects(connection.paginate({ replay_id: 'original' }, limits, owner));
  await assert.rejects(connection.paginate(form, {}, owner), /分页列表/);
  await assert.rejects(connection.paginate({ replay_id: 'original', endpoint: original.endpoint + '&pageNo=2' }, {}, owner), /pageNo=1/);
  await assert.rejects(connection.paginate({ replay_id: 'original', query_payload: { pageNo: 1 } }, {}, owner), /分页参数/);
});

function localFixture(t) {
  const root = mkdtempSync(join(tmpdir(), 'prd-local-evidence-'));
  const localOwner = { ...owner, cwd: root };
  const connection = createPrdConnection(async () => { throw new Error('本地证据操作不能联网'); });
  const importRows = async (name, records, extra = {}) => {
    const path = join(root, name + '.json');
    writeFileSync(path, JSON.stringify({ kind: 'business_snapshot', source: '用户导出-' + name, captured_at: '2026-11-21T04:00:00Z', complete: true, records, ...extra }));
    return connection.local({ action: 'import', path }, localOwner);
  };
  cleanup(t, connection, localOwner);
  t.after(() => rmSync(root, { recursive: true, force: true }));
  return { root, localOwner, connection, importRows };
}

test('离线导入不联网、不改变连接，操作记录/版本与实时查询来源分开，导出不覆盖', async t => {
  const { root, localOwner, connection, importRows } = localFixture(t);
  connection.connect('https://customer.example', 'synthetic-offline-secret', localOwner);
  for (const kind of ['operation_history', 'deployment_version']) {
    const imported = await importRows(kind, [{ id: 'doc-1', token: 'nested-secret', password: 'hidden', detail: 'Bearer synthetic-other-secret', note: 'password=hidden2', quoted: 'password="synthetic-quoted-secret"', embedded: '{"password":"synthetic-json-secret"}', remark: 'synthetic-offline-secret' }], { kind });
    assert.match(imported.provenance, /离线证据/);
    const text = readFileSync(imported.evidence_path, 'utf8');
    for (const secret of ['nested-secret', 'hidden', 'hidden2', 'synthetic-other-secret', 'synthetic-offline-secret', 'synthetic-quoted-secret', 'synthetic-json-secret']) assert(!text.includes(secret));
    assert.equal(connection.status(localOwner).connected, true);
  }
  const before = connection.evidence(localOwner);
  const exported = await connection.local({ action: 'export', output_path: 'work/investigation/evidence/prd' }, localOwner);
  assert.equal(exported.count, 2);
  const index = JSON.parse(readFileSync(join(exported.directory, 'index.json')));
  assert.equal(index.entries.length, 2);
  for (const file of readdirSync(exported.directory)) assert.equal(statSync(join(exported.directory, file)).mode & 0o777, 0o600);
  await assert.rejects(connection.local({ action: 'export', output_path: exported.directory }, localOwner));
  for (const output_path of ['../evidence/outside', 'not-evidence/path', '_local/evidence/test']) await assert.rejects(connection.local({ action: 'export', output_path }, localOwner));
  assert.deepEqual(connection.evidence(localOwner).entries, before.entries);
  const outside = mkdtempSync(join(tmpdir(), 'prd-export-outside-'));
  t.after(() => rmSync(outside, { recursive: true, force: true }));
  mkdirSync(join(root, 'evidence'), { recursive: true });
  symlinkSync(outside, join(root, 'evidence', 'linked'));
  await assert.rejects(connection.local({ action: 'export', output_path: 'evidence/linked/result' }, localOwner), /符号链接/);
  assert.deepEqual(readdirSync(outside), []);
});

test('离线导入拒绝凭证目录、非JSON、符号链接、超限及不明确来源', async t => {
  const { root, localOwner, connection, importRows } = localFixture(t);
  const valid = await importRows('source', [{ id: 1 }]);
  symlinkSync(join(root, 'source.json'), join(root, 'linked.json'));
  mkdirSync(join(root, '_local'));
  writeFileSync(join(root, '_local', 'anything.json'), '{}');
  writeFileSync(join(root, 'bad.json'), 'not json');
  writeFileSync(join(root, 'big.json'), 'x'.repeat(1024 * 1024 + 1));
  for (const path of ['linked.json', '_local/anything.json', 'bad.json', 'big.json', 'source.txt', 'auth.json', 'models.json']) {
    await assert.rejects(connection.local({ action: 'import', path }, localOwner));
  }
  await assert.rejects(importRows('bad-source', [], { source: '' }), /证据格式/);
  await assert.rejects(importRows('unknown-kind', [], { kind: 'sql' }), /证据格式/);
  assert.equal(connection.evidence(localOwner).entries.length, 1);
  assert(valid.artifact_id);
});

test('稳定键对照区分缺键/null/空字符串、字段映射和键类型，不按数组位置配对', async t => {
  const { localOwner, connection, importRows } = localFixture(t);
  const left = await importRows('left', [{ line: 1, extractNo: 'A' }, { line: 2, extractNo: null }, { line: 3, extractNo: '' }, { line: 4, extractNo: 'D' }, { line: 5, extractNo: 'E' }]);
  const right = await importRows('right', [{ lineNo: 3, linkedNo: null }, { lineNo: 1 }, { lineNo: 2, linkedNo: '' }, { lineNo: 4, linkedNo: 'D' }, { lineNo: '5', linkedNo: 'E' }]);
  const result = await connection.local({ action: 'compare', left_id: left.artifact_id, right_id: right.artifact_id, keys: [{ left: 'line', right: 'lineNo' }], fields: [{ left: 'extractNo', right: 'linkedNo' }] }, localOwner);
  assert.equal(result.status, 'ok');
  assert.deepEqual(result.summary, { left_rows: 5, right_rows: 5, same: 1, changed: 3, left_only: 1, right_only: 1 });
  const first = result.comparison.find(row => row.key[0] === 1);
  assert.equal(first.differences[0].right.state, 'missing');
  const second = result.comparison.find(row => row.key[0] === 2);
  assert.equal(second.differences[0].left.state, 'null');
  assert.equal(second.differences[0].right.state, 'empty');
  assert.match(result.left_source, /离线证据/);
});

test('重复或空稳定键单独报告歧义，不把不完整快照当作可比全量', async t => {
  const { localOwner, connection, importRows } = localFixture(t);
  const left = await importRows('duplicate', [{ id: 'a', value: 1 }, { id: 'a', value: 2 }, { value: 3 }, { id: '', value: 4 }]);
  const right = await importRows('right', [{ id: 'a', value: 1 }]);
  const params = { action: 'compare', left_id: left.artifact_id, right_id: right.artifact_id, keys: [{ left: 'id', right: 'id' }], fields: [{ left: 'value', right: 'value' }] };
  const result = await connection.local(params, localOwner);
  assert.equal(result.status, 'ambiguous');
  assert.equal(result.ambiguous_keys.length, 1);
  assert.equal(result.invalid_left_rows.length, 2);
  assert.equal(result.comparison.length, 0);
  const incomplete = await importRows('incomplete', [], { complete: false });
  await assert.rejects(connection.local({ ...params, left_id: incomplete.artifact_id }, localOwner), /未完整/);
  await assert.rejects(connection.local({ ...params, keys: [] }, localOwner), /稳定键/);
  await assert.rejects(connection.local({ ...params, keys: [{ left: '__proto__.x', right: 'id' }] }, localOwner), /字段路径/);
});

test('断开仍能处理当前会话证据，跨项目/会话不能读取旧索引、模板或artifact', async t => {
  const connection = createPrdConnection(async () => page([], 0));
  connection.connect('https://customer.example', 'synthetic-scope-secret', owner, original);
  const result = await connection.query({ replay_id: 'original' }, owner);
  const directory = dirname(result.evidence_path);
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  connection.disconnect();
  assert.equal((await connection.local({ action: 'index' }, owner)).entries.length, 1);
  const next = { ...owner, session: 'different-session' };
  assert.deepEqual((await connection.local({ action: 'index' }, next)).entries, []);
  await assert.rejects(connection.local({ action: 'compare', left_id: result.artifact_id, right_id: result.artifact_id }, next), /不属于当前/);
  connection.connect('https://customer.example', 'synthetic-next-scope', next);
  await assert.rejects(connection.query({ replay_id: result.query_id }, next), /模板不存在/);
  connection.disconnect();
});

test('真实Pi注册的新工具保持只读，导入/采集/对照参数可由工具schema校验', async t => {
  const { Type } = await import('/Users/gali/.nvm/versions/node/v22.19.0/lib/node_modules/@earendil-works/pi-coding-agent/node_modules/typebox/build/index.mjs');
  const { Check } = await import('/Users/gali/.nvm/versions/node/v22.19.0/lib/node_modules/@earendil-works/pi-coding-agent/node_modules/typebox/build/value/index.mjs');
  const tools = new Map(), commands = new Map();
  const connection = createPrdConnection(async () => page([], 0));
  registerFuyunPrd({ on() {}, registerCommand(name, value) { commands.set(name, value); }, registerTool(value) { tools.set(value.name, value); }, sendUserMessage() {} }, Type, () => {}, connection);
  const ctx = { cwd: owner.cwd, isIdle: () => true, sessionManager: { getSessionId: () => owner.session }, ui: { setStatus() {}, notify() {} } };
  cleanup(t, connection);
  const curl = `curl 'https://customer.example${original.endpoint}' -H 'X-Access-Token: synthetic-tool-secret' --data-raw '{}'`;
  await commands.get('prd-connect').handler(curl, ctx);
  const queried = await tools.get('fuyun_prd_query').execute('q', { replay_id: 'original' }, undefined, undefined, ctx);
  assert.equal(queried.isError, false);
  const collected = await tools.get('fuyun_prd_collect').execute('c', { mode: 'paginate', request: { replay_id: 'original' }, max_pages: 1 }, undefined, undefined, ctx);
  assert.equal(collected.isError, false);
  const indexed = await tools.get('fuyun_prd_evidence').execute('i', { action: 'index' }, undefined, undefined, ctx);
  assert.equal(indexed.isError, false);
  assert.equal(indexed.details.fuyun_prd.entries.length, 3);
  assert.equal(tools.size, 3);
  for (const tool of tools.values()) assert.equal(tool.parameters.type, 'object');
  assert(Check(tools.get('fuyun_prd_query').parameters, { replay_id: 'original' }));
  assert(Check(tools.get('fuyun_prd_collect').parameters, { mode: 'paginate', request: { replay_id: 'original' }, max_pages: 3 }));
  assert(!Check(tools.get('fuyun_prd_collect').parameters, { mode: 'paginate', request: {}, max_pages: 11 }));
  assert(Check(tools.get('fuyun_prd_evidence').parameters, { action: 'import', path: 'evidence/log.json' }));
  assert(!Check(tools.get('fuyun_prd_evidence').parameters, { action: 'execute' }));
});
