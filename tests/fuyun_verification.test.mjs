import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { assertResponse, responseSucceeded, verifyCases, queryCases, platformCases, registerFuyunVerify, detectRaceRisk } from '../extensions/fuyun-verification.mjs';

test('只在写入差异命中异步数据源字段时触发竞态风险', () => {
  assert.equal(detectRaceRisk({ config: { afterLoad: 'same' } }, { config: { afterLoad: 'same' } }).risky, false);
  const risk = detectRaceRisk({ config: { afterLoad: 'old' } }, { config: { afterLoad: 'new', sqlCode: 'gw-i-client' } });
  assert.equal(risk.risky, true);
  assert.deepEqual(risk.signals.sort(), ['afterLoad', 'sqlCode']);
  assert.equal(detectRaceRisk({ label: 'old' }, { label: 'new' }).risky, false);
});

test('HTTP200错误与空/单条排序样本不冒充通过', () => {
  assert.equal(responseSucceeded({ status: 200, json: { success: false, code: 500 } }), false);
  assert.equal(responseSucceeded({ status: 200, json: { success: true, code: 200 } }), true);
  for (const rows of [[], [{ a: 1 }], [{ a: 2 }, { a: 1 }], [{ a: 1 }, {}]]) {
    assert.equal(assertResponse({ rows }, [{ path: 'rows', op: 'sorted', field: 'a', expected: 'asc' }])[0].passed, false);
  }
  assert.equal(assertResponse({ rows: [{ a: 1 }, { a: 2 }] }, [{ path: 'rows', op: 'sorted', field: 'a', expected: 'asc' }])[0].passed, true);
});

test('数组误用min时指出类型和修正路径，明确的非空断言拒绝空数组及其他类型', () => {
  const wrong = assertResponse({ result: ['client'] }, [{ path: 'result', op: 'min', expected: 1 }])[0];
  assert.equal(wrong.passed, false);
  assert.equal(wrong.actual_type, 'array');
  assert.match(wrong.error, /min.*number.*array/);
  assert.match(wrong.error, /result\.length/);
  for (const [result, passed] of [[['client'], true], [[], false], [null, false], [{ length: 1 }, false], ['client', false]]) {
    assert.equal(assertResponse({ result }, [{ path: 'result', op: 'non_empty', expected: true }])[0].passed, passed);
  }
});

test('检查身份保留断言，另存请求身份供严格纠错核对', async () => {
  const item = { name: '客户', scope: 'runtime', endpoint: '/api/query?b=2&a=1', query_payload: { code: '002' } };
  const rows = await verifyCases([
    { ...item, assertions: [{ path: 'result', op: 'min', expected: 1 }] },
    { ...item, assertions: [{ path: 'result.length', op: 'min', expected: 1 }] },
    { ...item, query_payload: { code: '003' }, assertions: [{ path: 'result.length', op: 'min', expected: 1 }] },
  ], async () => ({ status: 200, json: { success: true, result: ['client'] } }), () => 'evidence/test.json');
  assert(rows[0].request_id);
  assert.equal(rows[0].request_id, rows[1].request_id);
  assert.notEqual(rows[0].check_id, rows[1].check_id);
  assert.notEqual(rows[0].request_id, rows[2].request_id);
});

test('查询预设验证命中记录和总数，有足量样本才验第二页', () => {
  const cases = queryCases({ view_code: 'view', field: 'mawb', value: '123', no_match_value: 'not-found', expected_total: 227, baseline_total: 81860 });
  assert.equal(cases.length, 4);
  assert(cases[3].endpoint.endsWith('pageNo=2'));
  assert(assertResponse({ result: { total: 227, records: [{ mawb: 'ABC123' }] } }, cases[0].assertions).every(c => c.passed));
  assert(assertResponse({ result: { total: 227, records: [{ mawb: 'unrelated' }] } }, cases[0].assertions).some(c => !c.passed));
  assert.equal(queryCases({ view_code: 'view', field: 'mawb', value: '123', no_match_value: 'none', expected_total: 1 }).length, 3);
});

test('环境失败与功能失败分开且不回显凭证，每项单独保留结果', async () => {
  const cases = ['network','business-error','ok'].map(name => ({ name, scope: 'runtime', assertions: [{ path: 'result.total', expected: 1 }] }));
  let requests = 0;
  const rows = await verifyCases(cases, async item => {
    requests++;
    if (item.name === 'network') throw new Error('secret-password');
    return { status: 200, json: { success: item.name === 'ok', result: { total: 1 } } };
  }, () => 'evidence/result.json');
  assert.deepEqual(rows.map(r => r.status), ['pending','failed','passed']);
  assert.equal(requests, 3);
  assert(!JSON.stringify(rows).includes('secret-password'));
});

test('认证拒绝作为环境待验，真实500保持失败', async () => {
  const rows = await verifyCases([{name:'auth', assertions:[{path:'result',expected:1}]},{name:'server',assertions:[{path:'result',expected:1}]}],
    async item => ({status:item.name==='auth'?403:500,json:{code:item.name==='auth'?403:500}}),()=> 'evidence');
  assert.deepEqual(rows.map(row=>row.status),['pending','failed']);
});

test('样本定位缺数据保留待验并继续独立检查，功能或接口错误仍失败', async t => {
  const lookup = { name: '原单定位', purpose: 'sample_lookup', scope: 'runtime',
    endpoint: '/api/eform/engine/viewEngine/queryViewListPage?viewCode=orders',
    assertions: [{ path: 'result.records', op: 'all_eq', field: 'code', expected: '002' }] };
  const empty = { status: 200, json: { success: true, code: 200, result: { total: 0, records: [] } } };
  const response = await runPlatform(t, { cases: [lookup, { name: '独立字典检查', scope: 'runtime',
    endpoint: '/api/eform/engine/sqlDictEngine/getDictItems?sqlCode=clients', assertions: [{ path: 'success', expected: true }] }] }, async () => empty);
  assert.deepEqual(response.details.fuyun_verification.checks.map(row => row.status), ['pending', 'passed']);
  assert.equal(response.details.fuyun_verification.runtime, 'pending');
  assert.equal(response.isError, false);
  for (const [item, reply] of [
    [{ ...lookup, purpose: undefined }, empty],
    [lookup, { status: 500, json: { success: false, result: { total: 0, records: [] } } }],
    [lookup, { status: 200, json: { success: true, code: 200, result: { total: 1, records: [{ code: 'wrong' }] } } }],
  ]) {
    const [row] = await verifyCases([item], async () => reply, () => 'evidence/result.json');
    assert.equal(row.status, 'failed');
  }
});

test('列表基础查询先于筛选，保留真实父子关系与页面参数并合并相同入口', () => {
  const cases = platformCases({ cases: [{ name: '筛选', scope: 'runtime',
    endpoint: '/api/eform/engine/viewEngine/queryViewListPage?viewCode=orders&pageNo=2&pageSize=5&viewDragLayoutCode=parent',
    query_payload: { queryValue: [{ colCode: 'no', queryValue: '123' }], fks: [{ id: 'parent-id' }], parameterValue: [{ value: 'tenant' }] },
    assertions: [{ path: 'result.total', expected: 1 }],
  }], view_codes: ['orders', 'empty'] });
  assert.equal(cases.length, 3);
  assert.equal(cases[0].phase, 'basic');
  assert.match(cases[0].endpoint, /pageNo=1&pageSize=20&viewDragLayoutCode=parent/);
  assert.deepEqual(cases[0].query_payload, { queryValue: [], fks: [{ id: 'parent-id' }], parameterValue: [{ value: 'tenant' }] });
  assert.equal(cases[1].view_code, 'empty');
  assert.equal(cases[2].name, '筛选');
  const query = platformCases({ query: { view_code: 'orders', field: 'no', value: '1', no_match_value: 'none', expected_total: 20, baseline_total: 30 } });
  assert.equal(query.filter(row => row.phase === 'basic').length, 1);
  assert.equal(query.length, 4);
  assert(query[0].assertions.some(check => check.path === 'result.total' && check.expected === 30));
  assert.throws(() => platformCases({ cases: [{ scope: 'configuration', endpoint: '/api/eform/manage/actAppView/list?id=1' }] }), /先验证列表基本可用性/);
});

test('同一查询的参数顺序变化不阻止复验，其他筛选不能覆盖原失败', async () => {
  const rows = await verifyCases([
    { scope: 'runtime', endpoint: '/api/query?a=1&b=2', query_payload: { x: 1, y: 2 }, assertions: [] },
    { scope: 'runtime', endpoint: '/api/query?b=2&a=1', query_payload: { y: 2, x: 1 }, assertions: [] },
    { scope: 'runtime', endpoint: '/api/query?a=1&b=2', query_payload: { x: 3, y: 2 }, assertions: [] },
  ], async () => ({ status: 200, json: { success: true } }), () => 'evidence/test.json');
  assert.equal(rows[0].check_id, rows[1].check_id);
  assert.notEqual(rows[0].check_id, rows[2].check_id);
});

async function runPlatform(t, params, request) {
  const directory = mkdtempSync(join(tmpdir(), 'fuyun-verify-test-'));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  let tool;
  const Type = new Proxy({}, { get: () => () => ({}) });
  registerFuyunVerify({ registerTool: value => { tool = value; } }, Type, {
    outputPath: name => join(directory, name), validate: () => {}, request,
  });
  return tool.execute('test', { kind: 'platform', ...params }, undefined, undefined, { cwd: directory });
}

test('现有 fuyun_verify 可只执行竞态复现，不新增工具入口', async t => {
  const directory = mkdtempSync(join(tmpdir(), 'fuyun-race-verify-test-'));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  let tool;
  const Type = new Proxy({}, { get: () => () => ({}) });
  registerFuyunVerify({ registerTool: value => { tool = value; } }, Type, {
    outputPath: name => join(directory, name), validate: () => {}, request: async () => ({ status: 200, json: { success: true } }),
    raceVerify: async () => [{ check_id: 'race:test', scope: 'runtime', phase: 'race', status: 'passed' }],
  });
  const response = await tool.execute('test', { kind: 'platform', race_cases: [{ name: '同请求顺序', manifest_path: 'evidence/fuyun-race-cases.json' }] }, undefined, undefined, { cwd: directory });
  assert.equal(response.details.fuyun_verification.status, 'passed');
  assert.equal(response.details.fuyun_verification.race[0].status, 'passed');
  assert.equal(response.details.fuyun_verification.runtime, 'passed');
  assert.equal(response.details.fuyun_verification.checks[0].phase, 'race');
});

test('配置回读成功不能掩盖列表500，基础失败后不再浪费请求', async t => {
  const requested = [];
  const response = await runPlatform(t, { view_codes: ['orders'], cases: [{ name: '配置回读', scope: 'configuration',
    endpoint: '/api/eform/manage/actAppView/list?id=1', assertions: [{ path: 'success', expected: true }],
  }] }, async item => {
    requested.push(item.scope);
    return item.scope === 'runtime' ? { status: 500, json: { code: 500, success: false } } : { status: 200, json: { success: true } };
  });
  assert.deepEqual(requested, ['runtime']);
  assert.equal(response.isError, true);
  assert.equal(response.details.fuyun_verification.status, 'failed');
  assert.equal(response.details.fuyun_verification.runtime, 'failed');
  assert.deepEqual(response.details.fuyun_verification.checks.map(row => row.status), ['failed', 'skipped']);
});

test('专项检查失败后，只重跑基础查询不会消除该失败', async t => {
  const request = async () => ({ status: 200, json: { success: true, code: 200, result: { total: 1, records: [{ status: 'wrong' }] } } });
  const first = await runPlatform(t, { cases: [{ name: '状态筛选', scope: 'runtime',
    endpoint: '/api/eform/engine/viewEngine/queryViewListPage?viewCode=orders&pageNo=1&pageSize=20',
    query_payload: { queryValue: [], myInstanceClassify: 'all', fks: [], parameterValue: [] },
    assertions: [{ path: 'result.records', op: 'all_eq', field: 'status', expected: 'good' }],
  }] }, request);
  assert.deepEqual(first.details.fuyun_verification.checks.map(row => row.status), ['passed', 'failed']);
  const second = await runPlatform(t, { view_codes: ['orders'] }, request);
  const checks = first.details.fuyun_verification.checks;
  const basic = second.details.fuyun_verification.checks[0];
  assert.equal(basic.check_id, checks[0].check_id);
  assert.notEqual(basic.check_id, checks[1].check_id);
});

for (const [name, status, body, expected] of [
  ['空库', 200, { success: true, code: 200, result: { total: 0, records: [] } }, 'passed'],
  ['HTTP200内含500', 200, { success: false, code: 500 }, 'failed'],
  ['缺少records', 200, { success: true, code: 200, result: { total: 0 } }, 'failed'],
  ['第一页有总数无记录', 200, { success: true, code: 200, result: { total: 2, records: [] } }, 'failed'],
  ['无业务权限', 403, { code: 403 }, 'pending'],
]) {
  test(`基础查询：${name}`, async t => {
    const response = await runPlatform(t, { view_codes: ['orders'] }, async () => ({ status, json: body }));
    assert.equal(response.details.fuyun_verification.status, expected);
    assert.equal(response.details.fuyun_verification.runtime, expected);
  });
}
