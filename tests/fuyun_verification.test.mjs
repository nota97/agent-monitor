import test from 'node:test';
import assert from 'node:assert/strict';
import { assertResponse, responseSucceeded, verifyCases, queryCases } from '../extensions/fuyun-verification.mjs';

test('HTTP200错误与空/单条排序样本不冒充通过', () => {
  assert.equal(responseSucceeded({ status: 200, json: { success: false, code: 500 } }), false);
  assert.equal(responseSucceeded({ status: 200, json: { success: true, code: 200 } }), true);
  for (const rows of [[], [{ a: 1 }], [{ a: 2 }, { a: 1 }], [{ a: 1 }, {}]]) {
    assert.equal(assertResponse({ rows }, [{ path: 'rows', op: 'sorted', field: 'a', expected: 'asc' }])[0].passed, false);
  }
  assert.equal(assertResponse({ rows: [{ a: 1 }, { a: 2 }] }, [{ path: 'rows', op: 'sorted', field: 'a', expected: 'asc' }])[0].passed, true);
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
