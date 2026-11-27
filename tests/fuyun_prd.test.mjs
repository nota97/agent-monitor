import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, statSync, rmSync, mkdtempSync, mkdirSync, writeFileSync } from 'node:fs';
import { tmpdir, homedir } from 'node:os';
import { dirname, join, relative } from 'node:path';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { normalizePrdBase, preparePrdRequest, createPrdConnection, registerFuyunPrd, isPrdRequestInput, parsePrdCurl } from '../extensions/fuyun-prd.mjs';

const owner = { cwd: '/tmp/project-a', session: 'session-a' };
const list = { endpoint: '/api/eform/engine/viewEngine/queryViewListPage?viewCode=orders', query_payload: {
  queryValue: [{ colCode: 'order_no', queryOp: 'eq', queryValue: 'ORDER-123' }], parameterValue: [], fks: [], myInstanceClassify: 'all',
} };
const data = { endpoint: '/api/eform/engine/formEngine/getData?formKey=order&id=123' };
const jsonResponse = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

test('部署子路径保留，拒绝携带凭证或页面路由的根地址', () => {
  assert.equal(normalizePrdBase(' https://customer.example/gw3/ '), 'https://customer.example/gw3');
  for (const value of ['ftp://example.com', 'https://user:pass@example.com', 'https://example.com/?token=x', 'https://example.com/#/view']) {
    assert.throws(() => normalizePrdBase(value));
  }
});

test('分页默认有界，子表 pageNo=0、重复/嵌套超限参数和方法错误均在网络前拒绝', () => {
  const request = preparePrdRequest('https://customer.example/gw3', list);
  assert.equal(request.url, 'https://customer.example/gw3' + list.endpoint + '&pageSize=20&pageNo=1&lang=zh_CN');
  const sub = preparePrdRequest('https://customer.example', { ...list, endpoint: '/api/eform/engine/viewEngine/querySubTableListPage?formCode=order' });
  assert.match(sub.url, /pageNo=1/);
  for (const suffix of ['&pageSize=-1', '&pageSize=101', '&pageSize=5&pageSize=999', '&pageNo=0', '&pageNo=1&pageNo=0']) {
    assert.throws(() => preparePrdRequest('https://example.com', { ...list, endpoint: list.endpoint + suffix }));
  }
  assert.throws(() => preparePrdRequest('https://example.com', { ...list, query_payload: { nested: { pageSize: -1 } } }));
  assert.throws(() => preparePrdRequest('https://example.com', { ...list, method: 'GET' }));
  assert.throws(() => preparePrdRequest('https://example.com', { ...data, query_payload: {} }));
});

test('日志列表仅允许GET，cURL导入和查询保持筛选条件且分页有界', async t => {
  for (const endpoint of ['/api/system/log/operationlog/list', '/api/system/dataLog/list']) {
    const parsed = parsePrdCurl(`curl 'https://customer.example/gw3${endpoint}?keyWord=ORDER-123' -H 'X-Access-Token: synthetic-log-secret'`);
    const request = preparePrdRequest(parsed.base, parsed.params);
    assert.equal(request.method, 'GET');
    assert.equal(request.url, `https://customer.example/gw3${endpoint}?keyWord=ORDER-123&pageSize=20&pageNo=1&lang=zh_CN`);
    for (const suffix of ['pageSize=101', 'pageSize=0', 'pageNo=0', 'pageSize=5&pageSize=999']) {
      assert.throws(() => preparePrdRequest(parsed.base, { endpoint: `${endpoint}?${suffix}` }));
    }
    for (const method of ['POST', 'PUT', 'DELETE']) {
      assert.throws(() => preparePrdRequest(parsed.base, { endpoint, method, query_payload: {} }), /白名单/);
    }
    for (const path of [endpoint.replace('/list', '/delete'), endpoint + '/extra', endpoint.toLowerCase().replace('/list', '/List')]) {
      assert.throws(() => preparePrdRequest(parsed.base, { endpoint: path }), /白名单/);
    }
    const seen = [];
    const connection = createPrdConnection(async (url, options) => {
      seen.push({ url: new URL(url), options });
      const number = Number(new URL(url).searchParams.get('pageNo'));
      return jsonResponse({ success: true, result: { records: [{ id: `log-${number}`, token: 'hidden' }], total: 2, current: number, size: 1 } });
    });
    connection.connect(parsed.base, parsed.token, owner, { ...parsed.params, endpoint: parsed.params.endpoint + '&pageSize=1' });
    const result = await connection.paginate({ replay_id: 'original' }, { max_pages: 2, max_rows: 2 }, owner);
    t.after(() => rmSync(dirname(result.evidence_path), { recursive: true, force: true }));
    assert.equal(result.complete, true);
    assert.equal(result.collected, 2);
    assert.deepEqual(seen.map(item => item.url.searchParams.get('pageNo')), ['1', '2']);
    for (const item of seen) {
      assert.equal(item.url.pathname, '/gw3' + endpoint);
      assert.equal(item.url.searchParams.get('keyWord'), 'ORDER-123');
      assert.equal(item.options.method, 'GET');
      assert.equal(item.options.body, undefined);
      assert.equal(item.options.headers['X-Access-Token'], parsed.token);
    }
    assert(!readFileSync(result.evidence_path, 'utf8').includes('hidden'));
  }
});

test('写接口、管理接口、SQL、CS、跨站及路径混淆不能绕过白名单', () => {
  for (const endpoint of ['/api/eform/engine/formEngine/saveData', '/api/eform/manage/actAppView/list',
    '/api/system/dict/refleshCache', '/api/eform/engine/formEngine/getDataBySql', '/api/cs/orders/list',
    '/api/eform/engine/viewEngine/getMainViewModel',
    '//other.example/api/eform/engine/formEngine/getData', '/api/eform/engine/formEngine/../formEngine/getData',
    '/api/eform/engine/formEngine/%67etData', data.endpoint + '#hash', data.endpoint + '\\path']) {
    assert.throws(() => preparePrdRequest('https://example.com', { endpoint }));
  }
  assert.throws(() => preparePrdRequest('https://example.com', { ...data, endpoint: data.endpoint + '&X-Access-Token=x' }));
  assert.throws(() => preparePrdRequest('https://example.com', { ...list, query_payload: { nested: { Authorization: 'x' } } }));
});

test('请求上下文按用户原请求添加，默认没有 declare 或任意附加请求头', () => {
  const request = preparePrdRequest('https://example.com/gw', { ...list, server_select: 'declare', lang: 'en_US', sec_lang: 'zh_CN', page_path: '/' });
  assert.equal(request.headers['X-Server-Select'], 'declare');
  assert.equal(request.headers.secLang, 'zh_CN');
  assert.equal(request.headers.Referer, 'https://example.com/gw/');
  assert.match(request.url, /lang=en_US/);
  assert.deepEqual(preparePrdRequest('https://example.com', data).headers, { 'Content-Type': 'application/json' });
  for (const page_path of ['//other.example', '/a\r\nX-Token: x', '/?token=x', '/#/view/redirect/menu-order']) {
    assert.throws(() => preparePrdRequest('https://example.com', { ...data, page_path }));
  }
});

test('真实 HTTP 查询：子路径、业务条件、Token 头和证据权限正确，Token 不进入输出', async t => {
  const seen = [];
  const token = 'synthetic-prd-secret';
  const server = createServer(async (req, res) => {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    seen.push({ url: req.url, headers: req.headers, body: JSON.parse(Buffer.concat(chunks).toString()) });
    res.setHeader('Content-Type', 'application/json');
    res.end(JSON.stringify({ success: true, code: 200, result: { records: [{ orderNo: 'ORDER-123', remark: token }], total: 1 }, token, nested: { password: 'hidden' } }));
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => { server.closeAllConnections(); server.close(); });
  const connection = createPrdConnection();
  connection.connect(`http://127.0.0.1:${server.address().port}/gw`, token, owner);
  const result = await connection.query({ ...list, save_evidence: true }, owner);
  t.after(() => rmSync(dirname(result.evidence_path), { recursive: true, force: true }));
  assert.equal(result.status, 'ok');
  assert.equal(result.response.result.records[0].orderNo, 'ORDER-123');
  assert.equal(seen.length, 1);
  assert.match(seen[0].url, /^\/gw\/api\/eform\/engine\/viewEngine\/queryViewListPage/);
  assert.equal(seen[0].headers['x-access-token'], token);
  assert.deepEqual(seen[0].body, list.query_payload);
  assert(!JSON.stringify(connection.status(owner)).includes(token));
  assert(!JSON.stringify(result).includes(token));
  assert(!readFileSync(result.evidence_path, 'utf8').includes(token));
  assert(!readFileSync(result.evidence_path, 'utf8').includes('hidden'));
  assert.equal(statSync(result.evidence_path).mode & 0o777, 0o600);
  assert.equal(statSync(dirname(result.evidence_path)).mode & 0o777, 0o700);
});

test('HTTP 和业务码 401 清除 Token，403 保留连接但报告权限缺口，均不重登录', async () => {
  for (const [http, code, expected, connected] of [[401, undefined, 'expired', false], [200, 401, 'expired', false], [403, undefined, 'denied', true], [200, '403', 'denied', true]]) {
    let calls = 0;
    const connection = createPrdConnection(async () => { calls++; return jsonResponse({ code }, http); });
    connection.connect('https://example.com', 'synthetic-token', owner);
    assert.equal((await connection.query(data, owner)).status, expected);
    assert.equal(connection.status(owner).connected, connected);
    assert.equal(calls, 1);
  }
});

test('HTTP200业务失败及HTTP500不冒充成功，空结果只作为原始业务事实', async () => {
  for (const [http, body, expected] of [[200, { success: false }, 'error'], [500, { message: 'failure' }, 'error'],
    [200, { code: 500 }, 'error'], [200, { success: true, result: { records: [], total: 0 } }, 'ok']]) {
    const connection = createPrdConnection(async () => jsonResponse(body, http));
    connection.connect('https://example.com', 'token', owner);
    const result = await connection.query(data, owner);
    assert.equal(result.status, expected);
    assert.match(result.note, /仅证明本次业务账号可见的响应/);
  }
});

test('新项目、新会话、断开后不能复用连接；断开取消在途请求', async () => {
  for (const next of [{ ...owner, cwd: '/tmp/project-b' }, { ...owner, session: 'session-b' }]) {
    const connection = createPrdConnection(async () => { throw new Error('不得请求'); });
    connection.connect('https://example.com', 'token', owner);
    await assert.rejects(connection.query(data, next), /尚未连接/);
    assert.equal(connection.status(owner).connected, false);
  }
  let requestSignal;
  const connection = createPrdConnection(async (_url, options) => {
    requestSignal = options.signal;
    return new Promise((_resolve, reject) => options.signal.addEventListener('abort', () => reject(new Error('aborted'))));
  });
  connection.connect('https://example.com', 'token', owner);
  const pending = connection.query(data, owner);
  connection.disconnect();
  await assert.rejects(pending, /线上查询未完成/);
  assert.equal(requestSignal.aborted, true);
  await assert.rejects(connection.query(data, owner), /尚未连接/);
});

test('跨站重定向不跟随；网络错误、非JSON及超大响应不泄露秘密', async t => {
  for (const fetcher of [async (_url, options) => {
    assert.equal(options.redirect, 'manual');
    return new Response(null, { status: 302, headers: { Location: 'https://other.example' } });
  }, async () => { throw new Error('synthetic-secret'); }, async () => new Response('<html>synthetic-secret</html>'),
  async () => new Response('x', { headers: { 'content-length': '2000000' } }),
  async () => new Response('x'.repeat(1024 * 1024 + 1))]) {
    const connection = createPrdConnection(fetcher);
    connection.connect('https://example.com', 'synthetic-secret', owner);
    const result = await connection.query(data, owner);
    t.after(() => rmSync(dirname(result.evidence_path), { recursive: true, force: true }));
    assert.equal(result.status, 'error');
    assert(['redirect', 'network', 'invalid_json', 'response_too_large'].includes(result.error_kind));
    assert(!JSON.stringify(result).includes('synthetic-secret'));
  }
});

test('大响应只返回有界预览，完整证据自动落盘', async t => {
  const connection = createPrdConnection(async () => jsonResponse({ success: true, result: 'x'.repeat(30000) }));
  connection.connect('https://example.com', 'token', owner);
  const result = await connection.query({ ...data, save_evidence: true }, owner);
  t.after(() => rmSync(dirname(result.evidence_path), { recursive: true, force: true }));
  assert.equal(result.truncated, true);
  assert.equal(result.response, undefined);
  assert(Buffer.byteLength(result.response_preview) <= 12000);
  assert(Buffer.byteLength(JSON.stringify(result)) < 50000);
  assert.equal(JSON.parse(readFileSync(result.evidence_path)).response.result.length, 30000);
});

const copiedCurl = `curl 'https://customer.example/gw3${list.endpoint}&lang=en_US' \\
  -H 'X-Access-Token: synthetic-curl-secret' \\
  -H 'secLang: zh_CN' \\
  -H 'X-Server-Select: declare' \\
  -H 'Referer: https://customer.example/gw3/index.html#/view/orders' \\
  -H 'Cookie: session=synthetic-cookie' \\
  -b 'other=synthetic-cookie' \\
  --data-raw '${JSON.stringify(list.query_payload)}' --compressed`;

test('Copy as cURL 提取部署子路径、Token、JSON 和实际请求上下文，忽略 Cookie', () => {
  const parsed = parsePrdCurl(copiedCurl);
  assert.equal(parsed.base, 'https://customer.example/gw3');
  assert.equal(parsed.token, 'synthetic-curl-secret');
  assert.deepEqual(parsed.params, { endpoint: list.endpoint + '&lang=en_US', method: 'POST', query_payload: list.query_payload,
    sec_lang: 'zh_CN', server_select: 'declare', page_path: '/index.html' });
  assert(!JSON.stringify(parsed).includes('synthetic-cookie'));
  assert.deepEqual(parsePrdCurl('```bash\n' + copiedCurl + '\n```'), parsed);
  assert.deepEqual(parsePrdCurl('/prd-connect ' + copiedCurl), parsed);
});

// 用户失败请求的脱敏结构：--url、长浏览器头、Cookie、表头关联和字符串形式的 stores。
const bigListPayload = {
  queryValue: [], queryValueCamel: [], myInstanceClassify: 'all',
  fks: [{ colCode: 'head_id', queryValue: 'synthetic-head-id' }],
  parameterValue: [{ colCode: 'head_id', queryValue: 'synthetic-head-id' }],
  stores: JSON.stringify({ taxGuaranteeEstimateList: '', extFields: [], listRowIndex: 1, ieMark: 'I',
    bolIHead: { id: 'synthetic-head-id', orderType: 'ZOR3 RMA换货订单', sourceNo: 'SYNTHETIC-123',
      shipFrom: 'FBN Fabrinet C/O Fabrinet Pte. Ltd.', packingSize: '27*41*8 CM', apprStatus: '草单生成' },
    bolIHeadId: 'synthetic-head-id', businessType: 'bol_i', formCode: 'tGwBolIListBigForm',
    formStatus: { loadState: 'complete', mode: 'editable', independentFormState: 'pendding', loadingAsyncTaskCount: 0 },
    tabConfig: { children: { list: [{ code: 'vGwBolIBigList', viewDragLayoutCode: 'vGwBolIHeadBigTab',
      title: '进口预录入单表体信息_大提单', h: 40, w: 24, x: 0, y: 0 }],
      config: { percent: false, viewDragLayoutCode: 'vGwBolIHeadBigTab' } },
      primaryName: 'head_id', primary: 'synthetic-head-id', showRules: 'showAfterFks' },
    headId: 'synthetic-head-id', emsListNo: 'SYNTHETIC-123', firstload: false, bolIList: '' }),
};
const bigListCurl = [
  "curl --url 'https://customer.example:18888/api/eform/engine/viewEngine/queryViewListPage?viewCode=vGwBolIBigList&pageNo=1&pageSize=20&viewDragLayoutCode=vGwBolIHeadBigTab&lang=zh_CN'",
  "-H 'accept: application/json, text/plain, */*'",
  "-H 'accept-language: zh-CN,zh;q=0.9'",
  "-H 'cache-control: no-cache'",
  "-H 'content-type: application/json'",
  "-b 'session=synthetic-cookie; other=synthetic-cookie'",
  "-H 'origin: https://customer.example:18888'",
  "-H 'pragma: no-cache'",
  "-H 'priority: u=1, i'",
  "-H 'referer: https://customer.example:18888/view/redirect/menu-vGwBolIHeadBigList'",
  '-H \'sec-ch-ua: "Not-A.Brand";v="99", "Google Chrome";v="157", "Chromium";v="157"\'',
  "-H 'sec-ch-ua-mobile: ?0'",
  '-H \'sec-ch-ua-platform: "macOS"\'',
  "-H 'sec-fetch-dest: empty'",
  "-H 'sec-fetch-mode: cors'",
  "-H 'sec-fetch-site: same-origin'",
  "-H 'user-agent: Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/157.0.0.0 Safari/537.36'",
  "-H 'x-access-token: synthetic-curl-secret'",
  `--data-raw '${JSON.stringify(bigListPayload)}'`,
].join(' \\\n  ');

test('--url 长浏览器请求完整保留关联条件、嵌套 stores 与页面上下文', () => {
  for (const curl of [bigListCurl, bigListCurl.replaceAll('\n', '\r\n')]) {
    const parsed = parsePrdCurl(curl);
    assert.equal(parsed.base, 'https://customer.example:18888');
    assert.equal(parsed.params.method, 'POST');
    assert.equal(parsed.params.page_path, '/view/redirect/menu-vGwBolIHeadBigList');
    assert.equal(parsed.params.server_select, undefined);
    assert.deepEqual(parsed.params.query_payload, bigListPayload);
    const request = preparePrdRequest(parsed.base, parsed.params);
    assert.deepEqual(JSON.parse(request.body), bigListPayload);
    assert.match(request.url, /viewCode=vGwBolIBigList&pageNo=1&pageSize=20&viewDragLayoutCode=vGwBolIHeadBigTab&lang=zh_CN$/);
    assert.equal(request.headers.Cookie, undefined);
  }
});

test('GET、Bearer、双引号、Bash 单引号拼接与 ANSI 引号均按字面量解析', () => {
  const parsed = parsePrdCurl(`curl "https://customer.example${data.endpoint}" --header "Authorization: Bearer synthetic-bearer"`);
  assert.equal(parsed.token, 'synthetic-bearer');
  assert.deepEqual(parsed.params, { ...data, method: 'GET' });
  assert.deepEqual(preparePrdRequest(parsed.base, parsed.params).headers, { 'Content-Type': 'application/json' });
  const json = JSON.stringify({ name: "O'Brien", note: '中文\nnext' });
  const single = "'" + json.replaceAll("'", "'\\''") + "'";
  const ansi = "$'" + json.replaceAll('\\', '\\\\').replaceAll("'", "\\'") + "'";
  for (const literal of [single, ansi]) {
    const value = parsePrdCurl(`curl 'https://customer.example${list.endpoint}' -H 'X-Access-Token: synthetic-token' --data-raw ${literal}`);
    assert.deepEqual(value.params.query_payload, JSON.parse(json));
  }
});

test('带凭证的错误请求仍被识别；不执行 Shell，不接受多请求、写接口或无界分页', () => {
  assert.equal(isPrdRequestInput('普通问题'), false);
  for (const value of [copiedCurl, copiedCurl + " '", copiedCurl.replace('curl', 'curl.exe')]) assert.equal(isPrdRequestInput(value), true);
  for (const value of [copiedCurl + '; touch /tmp/never-execute', copiedCurl + ' https://other.example',
    copiedCurl.replace('--compressed', '--next'), copiedCurl.replace('--data-raw', '--upload-file'),
    copiedCurl.replace('queryViewListPage', 'saveData'), copiedCurl.replace('viewCode=orders', 'viewCode=orders&pageNo=0'),
    copiedCurl.replace('viewCode=orders', 'viewCode=orders&pageSize=101'), copiedCurl + " -H 'Authorization: Bearer other'",
    copiedCurl.replace('declare', 'other'), copiedCurl.replace('https://customer.example/gw3/index', 'https://other.example/index'),
    copiedCurl.replace('synthetic-curl-secret', '$(touch /tmp/never-execute)')]) {
    assert.throws(() => parsePrdCurl(value));
  }
});

// 使用实际 Pi loader 同时覆盖全局扩展入口、TypeBox 和隐藏输入组件。
const { loadExtensions } = await import('/Users/gali/.nvm/versions/node/v22.19.0/lib/node_modules/@earendil-works/pi-coding-agent/dist/core/extensions/loader.js');
test('实际 Pi 重载后读取更新的 mjs 依赖，不复用旧解析器', async t => {
  const root = mkdtempSync(join(tmpdir(), 'fuyun-prd-reload-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const entry = join(root, '.pi/agent/extensions/fuyun-prd.ts');
  const dependency = join(root, 'JobProjects/wx/agent-monitor/extensions/fuyun-prd.mjs');
  mkdirSync(dirname(entry), { recursive: true });
  mkdirSync(dirname(dependency), { recursive: true });
  writeFileSync(entry, readFileSync('/Users/gali/.pi/agent/extensions/fuyun-prd.ts', 'utf8'));
  const source = readFileSync(new URL('../extensions/fuyun-prd.mjs', import.meta.url), 'utf8');
  for (const version of ['reload-before', 'reload-after']) {
    writeFileSync(dependency, source.replace('连接浮云线上业务只读排障；命令后可粘贴完整查询 cURL', version));
    const { extensions, errors } = await loadExtensions([entry], owner.cwd);
    assert.deepEqual(errors, []);
    assert.match(extensions[0].commands.get('prd-connect').description, new RegExp(version));
  }
});

test('实际Pi扩展加载、隐藏输入、命令状态、生命周期和提示注入', async () => {
  const { extensions, errors } = await loadExtensions(['/Users/gali/.pi/agent/extensions/fuyun-prd.ts'], owner.cwd);
  assert.deepEqual(errors, []);
  const extension = extensions[0];
  const statuses = new Map(), notices = [];
  let inputs = 0;
  const ctx = { mode: 'tui', cwd: owner.cwd, isIdle: () => true, sessionManager: { getSessionId: () => owner.session }, ui: {
    setStatus: (key, value) => statuses.set(key, value), notify: (message) => notices.push(message),
    input: async () => { inputs++; return 'https://customer.example/gw'; },
    setEditorComponent() {},
    custom: async factory => {
      let value;
      const component = factory({ requestRender() {} }, {}, {}, result => { value = result; });
      component.handleInput('\x1b[200~synthetic-secret\x1b[201~');
      assert(!JSON.stringify(component.render(80)).includes('synthetic-secret'));
      assert(component.render(80).some(line => line.includes('*****')));
      component.handleInput('\r');
      component.dispose();
      return value;
    },
  } };
  assert(extension.commands.has('prd-connect'));
  assert(extension.commands.has('prd-status'));
  assert(extension.commands.has('prd-disconnect'));
  assert(extension.tools.has('fuyun_prd_query'));
  await extension.commands.get('prd-connect').handler('bad-argument', ctx);
  assert.equal(inputs, 0);
  await extension.commands.get('prd-connect').handler('', { ...ctx, mode: 'rpc' });
  assert.equal(inputs, 0);
  await extension.commands.get('prd-connect').handler('', ctx);
  assert.match(statuses.get('fuyun-prd'), /PRD 只读/);
  await extension.commands.get('prd-status').handler('', ctx);
  assert(!notices.join('').includes('synthetic-secret'));
  const handlers = extension.handlers.get('before_agent_start');
  const prompt = await handlers[0]({ systemPrompt: 'base' }, ctx);
  assert.match(prompt.systemPrompt, /已观察事实、推测原因、支持证据、缺失证据/);
  assert(!prompt.systemPrompt.includes('synthetic-secret'));
  await extension.commands.get('prd-disconnect').handler('', ctx);
  assert.equal(statuses.get('fuyun-prd'), undefined);
  for (const event of ['session_start', 'session_before_switch', 'session_shutdown']) {
    await extension.commands.get('prd-connect').handler('', ctx);
    for (const handler of extension.handlers.get(event)) await handler({}, ctx);
    assert.equal(statuses.get('fuyun-prd'), undefined);
  }
});

test('仅 /prd-connect 命令导入 cURL，无普通输入钩子，查询仍走只读工具', async () => {
  const { Type } = await import('/Users/gali/.nvm/versions/node/v22.19.0/lib/node_modules/@earendil-works/pi-coding-agent/node_modules/typebox/build/index.mjs');
  const hooks = new Map(), commands = new Map(), notices = [], messages = [], requests = [];
  let tool;
  const connection = createPrdConnection(async (url, options) => {
    requests.push({ url, options });
    return jsonResponse({ success: true, result: { records: [], total: 0 } });
  });
  registerFuyunPrd({ on(name, handler) { hooks.set(name, handler); },
    registerCommand(name, command) { commands.set(name, command); }, registerTool(value) { if (value.name === 'fuyun_prd_query') tool = value; },
    sendUserMessage(text) { messages.push(text); } }, Type, () => {}, connection);
  const ctx = { cwd: owner.cwd, isIdle: () => true, sessionManager: { getSessionId: () => owner.session },
    ui: { setStatus() {}, notify(text) { notices.push(text); } } };
  assert.equal(hooks.has('input'), false);
  assert.equal(connection.status(owner).connected, false);
  const command = commands.get('prd-connect');
  await command.handler(copiedCurl, ctx);
  assert.equal(messages.length, 1);
  assert(!messages[0].includes('synthetic-curl-secret'));
  assert(!messages[0].includes('synthetic-cookie'));
  assert(!notices.join('').includes('synthetic-curl-secret'));
  assert.equal(connection.status(owner).base_url, 'https://customer.example/gw3');
  assert.equal(requests.length, 0);
  const params = JSON.parse(messages[0].slice(messages[0].indexOf('\n') + 1));
  assert.deepEqual(params, parsePrdCurl(copiedCurl).params);
  assert.equal((await tool.execute('id', params, undefined, undefined, ctx)).isError, false);
  assert.equal(requests.length, 1);
  assert.equal(requests[0].options.headers['X-Access-Token'], 'synthetic-curl-secret');
  assert.equal(requests[0].options.headers.Referer, 'https://customer.example/gw3/index.html');
  assert.equal(requests[0].options.headers.Cookie, undefined);
  await command.handler(copiedCurl, { ...ctx, isIdle: () => false });
  for (const text of [copiedCurl + " '", copiedCurl.replace('queryViewListPage', 'saveData')]) {
    await command.handler(text, ctx);
    assert.equal(connection.status(owner).connected, true);
  }
  await command.handler(copiedCurl.replace(JSON.stringify(list.query_payload), '{"value":"synthetic-json-secret",}'), ctx);
  assert(notices.some(text => text.includes('引号未闭合')));
  assert(notices.some(text => text.includes('查询体不是完整有效的 JSON')));
  assert(!notices.join('').includes('synthetic-json-secret'));
  assert(!notices.join('').includes('synthetic-curl-secret'));
  assert(!notices.join('').includes('synthetic-cookie'));
  assert.equal(requests.length, 1);
  assert.equal(messages.length, 1);
});

test('cURL 文件路径和排查描述一次提交，支持相对路径、引号、转义空格及多行描述', async t => {
  const root = mkdtempSync(join(tmpdir(), 'fuyun-prd-file-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const path = join(root, 'request with spaces.txt');
  writeFileSync(path, copiedCurl);
  const { Type } = await import('/Users/gali/.nvm/versions/node/v22.19.0/lib/node_modules/@earendil-works/pi-coding-agent/node_modules/typebox/build/index.mjs');
  const commands = new Map(), messages = [], notices = [];
  registerFuyunPrd({ on() {}, registerCommand(name, command) { commands.set(name, command); }, registerTool() {},
    sendUserMessage(text) { messages.push(text); } }, Type, () => {});
  const ctx = { cwd: root, isIdle: () => true, sessionManager: { getSessionId: () => owner.session }, ui: {
    setStatus() {}, notify(text) { notices.push(text); },
  } };
  const command = commands.get('prd-connect');
  const task = '排查订单 ORDER-123 为什么为空\n结合本地代码分析';
  for (const value of [`"${path}" ${task}`, `'${path}' ${task}`, './request\\ with\\ spaces.txt ' + task,
    `"~/${relative(homedir(), path)}" ${task}`]) {
    await command.handler(value, ctx);
    assert.match(messages.at(-1), /排查任务：排查订单 ORDER-123 为什么为空\n结合本地代码分析/);
    const params = JSON.parse(messages.at(-1).split('按以下参数查询并分析响应：\n')[1]);
    assert.deepEqual(params, parsePrdCurl(copiedCurl).params);
  }
  await command.handler(`"${path}"`, ctx);
  assert.equal(messages.length, 5);
  assert(!messages.at(-1).includes('排查任务：'));
  await command.handler(`"${path}" 排查 synthetic-curl-secret`, ctx);
  assert.match(messages.at(-1), /排查 \[REDACTED\]/);
  assert(!messages.join('').includes(path));
  assert(!messages.join('').includes('synthetic-curl-secret'));
  assert(!messages.join('').includes('synthetic-cookie'));
  assert(!notices.join('').includes('synthetic-curl-secret'));
});

test('文件导入失败或任务忙碌时不启动排查、不泄露文件原文，保留已有连接', async t => {
  const root = mkdtempSync(join(tmpdir(), 'fuyun-prd-invalid-file-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const { Type } = await import('/Users/gali/.nvm/versions/node/v22.19.0/lib/node_modules/@earendil-works/pi-coding-agent/node_modules/typebox/build/index.mjs');
  const commands = new Map(), notices = [], messages = [];
  const connection = createPrdConnection(async () => { throw new Error('不得请求'); });
  connection.connect('https://existing.example', 'existing-secret', owner);
  registerFuyunPrd({ on() {}, registerCommand(name, command) { commands.set(name, command); }, registerTool() {},
    sendUserMessage(text) { messages.push(text); } }, Type, () => {}, connection);
  const ctx = { cwd: owner.cwd, isIdle: () => true, sessionManager: { getSessionId: () => owner.session }, ui: {
    setStatus() {}, notify(text) { notices.push(text); },
  } };
  const command = commands.get('prd-connect');
  for (const [name, contents] of [['bad.txt', 'synthetic-file-secret'], ['large.txt', 'x'.repeat(128 * 1024 + 1)],
    ['write.txt', copiedCurl.replace('queryViewListPage', 'saveData')], ['broken.txt', copiedCurl + " '"]]) {
    const path = join(root, name);
    writeFileSync(path, contents);
    await command.handler(`${path} 排查描述`, ctx);
  }
  for (const value of [root, join(root, 'missing.txt'), '"unclosed path']) await command.handler(value, ctx);
  await command.handler(join(root, 'missing.txt'), { ...ctx, isIdle: () => false });
  assert.equal(messages.length, 0);
  assert.equal(connection.status(owner).base_url, 'https://existing.example');
  assert(notices.some(text => text.includes('无法读取 cURL 文件')));
  assert(notices.some(text => text.includes('普通 cURL 文本文件')));
  assert(notices.some(text => text.includes('128 KiB')));
  assert(notices.some(text => text.includes('引号未闭合')));
  assert(notices.some(text => text.includes('路径格式无效')));
  assert.match(notices.at(-1), /等当前任务结束/);
  for (const secret of ['synthetic-file-secret', 'synthetic-curl-secret', 'synthetic-cookie', 'existing-secret']) {
    assert(!notices.join('').includes(secret));
  }
});

test('实际扩展编辑器仅过滤 /prd-connect 历史，普通消息不参与触发识别', async () => {
  const { extensions, errors } = await loadExtensions(['/Users/gali/.pi/agent/extensions/fuyun-prd.ts'], owner.cwd);
  assert.deepEqual(errors, []);
  let editor;
  const ctx = { mode: 'tui', cwd: owner.cwd, sessionManager: { getSessionId: () => owner.session }, ui: {
    setStatus() {}, setEditorComponent(factory) { editor = factory({ requestRender() {} }, {}, {}); },
  } };
  for (const handler of extensions[0].handlers.get('session_start')) await handler({}, ctx);
  assert.equal(extensions[0].handlers.has('input'), false);
  editor.addToHistory('正常问题');
  editor.addToHistory(copiedCurl);
  editor.addToHistory('/prd-connect ' + copiedCurl);
  editor.addToHistory('/prd-connect ' + copiedCurl + " '");
  editor.addToHistory('/prd-connect malformed-sensitive-argument');
  editor.addToHistory('/prd-connect "/tmp/request with spaces.txt" 排查列表为空');
  editor.setText('');
  editor.navigateHistory(-1);
  assert.equal(editor.getText(), copiedCurl);
  editor.navigateHistory(-1);
  assert.equal(editor.getText(), '正常问题');
});

test('实际编辑器展开大段 cURL 粘贴标记后提交，JSON 转义和关联条件不丢失', async () => {
  const { extensions, errors } = await loadExtensions(['/Users/gali/.pi/agent/extensions/fuyun-prd.ts'], owner.cwd);
  assert.deepEqual(errors, []);
  let editor, submitted;
  const ctx = { mode: 'tui', cwd: owner.cwd, sessionManager: { getSessionId: () => owner.session }, ui: {
    setStatus() {}, setEditorComponent(factory) {
      editor = factory({ requestRender() {} }, {}, { matches: () => false });
    },
  } };
  for (const handler of extensions[0].handlers.get('session_start')) await handler({}, ctx);
  editor.setText('/prd-connect ');
  editor.handleInput('\x1b[200~' + bigListCurl + '\x1b[201~');
  assert.match(editor.getText(), /\[paste #1/);
  editor.onSubmit = text => { submitted = text; };
  editor.handleInput('\r');
  assert.equal(submitted, '/prd-connect ' + bigListCurl);
  assert.deepEqual(parsePrdCurl(submitted).params.query_payload, bigListPayload);
  editor.addToHistory(submitted);
  editor.navigateHistory(-1);
  assert.equal(editor.getText(), '');
});

test('注册工具透传真实查询错误状态及证据，认证失效同步清除页脚', async () => {
  // 工具注册隔离于 UI，可直接验证执行返回契约。
  const { Type } = await import('/Users/gali/.nvm/versions/node/v22.19.0/lib/node_modules/@earendil-works/pi-coding-agent/node_modules/typebox/build/index.mjs');
  const connection = createPrdConnection(async () => jsonResponse({ code: 401 }));
  connection.connect('https://example.com', 'token', owner);
  let tool, footer;
  registerFuyunPrd({ on() {}, registerCommand() {}, registerTool(value) { if (value.name === 'fuyun_prd_query') tool = value; } }, Type, () => {}, connection);
  const result = await tool.execute('id', data, undefined, undefined, { cwd: owner.cwd,
    sessionManager: { getSessionId: () => owner.session }, ui: { setStatus: (_key, value) => { footer = value; } } });
  assert.equal(result.isError, true);
  assert.equal(result.details.fuyun_prd.status, 'expired');
  assert.equal(footer, undefined);
});
