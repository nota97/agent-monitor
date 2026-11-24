import { createHash, randomUUID } from 'node:crypto';
import { existsSync, mkdirSync, writeFileSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { isDeepStrictEqual } from 'node:util';

export { detectRaceRisk } from './fuyun-race.mjs';

function at(value, path) {
  return path ? path.split('.').reduce((v, key) => v?.[key], value) : value;
}

export function assertResponse(body, assertions) {
  return assertions.map(({ path, op = 'eq', expected, field }) => {
    const actual = at(body, path);
    const actualType = Array.isArray(actual) ? 'array' : actual === null ? 'null' : typeof actual;
    let passed = false;
    let error;
    if (op === 'eq') passed = actual !== undefined && isDeepStrictEqual(actual, expected);
    if (op === 'min') {
      passed = typeof actual === 'number' && actual >= expected;
      if (typeof actual !== 'number') error = `min 要求 number，${path} 实际为 ${actualType}`
        + (Array.isArray(actual) ? `；比较条数请用 ${path}.length min ${expected}，数组非空可用 non_empty expected=true` : '');
    }
    if (op === 'non_empty') {
      passed = Array.isArray(actual) && actual.length > 0 && expected === true;
      if (!Array.isArray(actual)) error = `non_empty 要求 array，${path} 实际为 ${actualType}`;
    }
    if (op === 'contains') passed = typeof actual === 'string' ? actual.includes(expected) : Array.isArray(actual) && actual.some(v => isDeepStrictEqual(v, expected));
    if (op === 'all_contains') passed = Array.isArray(actual) && actual.length > 0 && actual.every(v => typeof at(v, field) === 'string' && at(v, field).toLowerCase().includes(String(expected).toLowerCase()));
    if (op === 'all_eq') passed = Array.isArray(actual) && actual.length > 0 && actual.every(v => isDeepStrictEqual(at(v, field), expected));
    if (op === 'sorted') {
      // 同一排序类型比较，空数组/单行无法证明顺序，缺失或混合类型也不算通过。
      const values = Array.isArray(actual) ? actual.map(v => at(v, field)) : [];
      passed = values.length >= 2 && values.every(v => typeof v === typeof values[0] && ['string', 'number'].includes(typeof v))
        && values.slice(1).every((v, i) => expected === 'desc' ? values[i] >= v : values[i] <= v);
    }
    return { path, op, expected, field, passed, actual_type: actualType, ...(error ? { error } : {}),
      actual: Array.isArray(actual) ? { count: actual.length } : actual };
  });
}

export function responseSucceeded(response) {
  const body = response.json;
  if (response.status < 200 || response.status >= 300 || !body || typeof body !== 'object') return false;
  if (body.success === false) return false;
  if (Object.hasOwn(body, 'code') && ![0, 200, '0', '200'].includes(body.code)) return false;
  return true;
}

function requestKey(item, withAssertions = true) {
  const url = new URL(item.endpoint, 'http://fuyun.local');
  url.searchParams.sort();
  const value = JSON.stringify([item.scope, url.pathname + url.search, item.query_payload, item.phase || 'specific', ...(withAssertions ? [item.assertions, ...(item.purpose ? [item.purpose] : [])] : [])], (_key, entry) =>
    entry && typeof entry === 'object' && !Array.isArray(entry)
      ? Object.fromEntries(Object.keys(entry).sort().map(key => [key, entry[key]])) : entry);
  return createHash('sha256').update(value).digest('hex');
}

export async function verifyCases(cases, request, save, { stopOnFailure = false } = {}) {
  const results = [];
  for (const item of cases) {
    const identity = { name: item.name, scope: item.scope, endpoint: item.endpoint, phase: item.phase, purpose: item.purpose,
      view_code: item.view_code, check_id: requestKey(item), request_id: requestKey(item, false) };
    if (stopOnFailure && results.some(row => ['failed', 'pending'].includes(row.status) && row.reason_code !== 'sample_unavailable')) {
      results.push({ ...identity, status: 'skipped', reason: '前置检查未通过，停止后续验证' });
      continue;
    }
    const start = Date.now();
    try {
      const response = await request(item);
      const checks = assertResponse(response.json, item.assertions);
      if (item.phase === 'basic') {
        const page = response.json?.result;
        checks.push({ path: 'result', op: 'page', passed: Number.isInteger(page?.total) && page.total >= 0
          && Array.isArray(page.records) && page.records.length <= 20
          && (page.total === 0 ? page.records.length === 0 : page.records.length > 0)
          && page.records.length <= page.total });
      }
      const denied = [401, 403, '401', '403'].includes(response.status) || [401, 403, '401', '403'].includes(response.json?.code);
      const page = response.json?.result;
      const missingSample = item.purpose === 'sample_lookup' && item.scope === 'runtime'
        && new URL(item.endpoint, 'http://fuyun.local').pathname === '/api/eform/engine/viewEngine/queryViewListPage'
        && responseSucceeded(response) && page?.total === 0 && Array.isArray(page.records) && page.records.length === 0
        && checks.filter(check => !check.passed).every(check => /^result\.(records(?:\.length)?|total)$/.test(check.path));
      const status = denied || missingSample ? 'pending' : responseSucceeded(response) && checks.every(c => c.passed) ? 'passed' : 'failed';
      const evidence = save(item, response.json ?? { http_status: response.status });
      results.push({ ...identity, status, http_status: response.status, response_code: response.json?.code,
        ...(missingSample ? { reason_code: 'sample_unavailable', reason: '样本定位请求成功但无可用记录；保留待验，无需人工批准放行' } : {}),
        duration_ms: Date.now() - start, checks, evidence });
    } catch {
      // 认证/连接异常不回显原始响应或凭证，也不能冒充功能失败/通过。
      results.push({ ...identity, status: 'pending', duration_ms: Date.now() - start,
        reason: '账号、连接或环境不可用；检查项目本地配置后再试' });
    }
  }
  return results;
}

export function queryCases(query) {
  const endpoint = `/api/eform/engine/viewEngine/queryViewListPage?viewCode=${encodeURIComponent(query.view_code)}&pageSize=5`;
  const payload = value => ({ queryValue: value === null ? [] : [{ colCode: query.field, queryOp: query.query_op || 'custom', queryValue: value }], parameterValue: [], fks: [], myInstanceClassify: 'all' });
  const item = (name, value, assertions, page = 1) => ({ name, scope: 'runtime', endpoint: `${endpoint}&pageNo=${page}`, query_payload: payload(value), assertions });
  const count = query.expected_total === undefined ? { path: 'result.total', op: 'min', expected: 1 } : { path: 'result.total', expected: query.expected_total };
  const matches = { path: 'result.records', op: 'all_contains', field: query.result_field || query.field.replace(/_([a-z])/g, (_, c) => c.toUpperCase()), expected: query.value };
  const cases = [item('命中查询', query.value, [count, matches]), item('无匹配', query.no_match_value, [{ path: 'result.total', expected: 0 }]),
    item('清除条件', null, [query.baseline_total === undefined ? { path: 'result.total', op: 'min', expected: 1 } : { path: 'result.total', expected: query.baseline_total }])];
  if (query.expected_total > 5) cases.push(item('第二页', query.value, [count, matches], 2));
  return cases;
}

export function platformCases(params) {
  if (params.query && params.cases) throw new Error('query 与 cases 二选一');
  const cases = params.query ? queryCases(params.query) : params.cases || [];
  const views = new Map();
  // 先沿实际请求保留父子关系、参数和页面标识，再补只有编码的简单入口。
  for (const item of cases) {
    const url = new URL(item.endpoint, 'http://fuyun.local');
    if (item.scope !== 'runtime' || item.purpose === 'sample_lookup' || url.pathname !== '/api/eform/engine/viewEngine/queryViewListPage') continue;
    const code = url.searchParams.get('viewCode');
    if (!code) throw new Error('列表验证需要明确 viewCode');
    url.searchParams.set('pageNo', '1');
    url.searchParams.set('pageSize', '20');
    const query_payload = { ...item.query_payload, queryValue: [] };
    const endpoint = url.pathname + url.search;
    views.set(requestKey({ scope: 'runtime', endpoint, query_payload }), { code, endpoint, query_payload });
  }
  for (const code of params.view_codes || []) {
    if (!code.trim()) throw new Error('view_codes 不能包含空编码');
    if ([...views.values()].some(view => view.code === code)) continue;
    views.set(code, { code, endpoint: `/api/eform/engine/viewEngine/queryViewListPage?viewCode=${encodeURIComponent(code)}&pageNo=1&pageSize=20`,
      query_payload: { queryValue: [], myInstanceClassify: 'all', fks: [], parameterValue: [] } });
  }
  const basic = [...views.values()].map(({ code, endpoint, query_payload }) => ({
    name: `列表基础查询：${code}`, scope: 'runtime', phase: 'basic', view_code: code, endpoint, query_payload,
    assertions: [{ path: 'success', expected: true }, { path: 'code', expected: 200 }, { path: 'result.total', op: 'min', expected: 0 }],
  }));
  if (!basic.length && cases.some(item => /\/api\/eform\/manage\/actAppView(?:Col|Button)?\//.test(item.endpoint))) {
    throw new Error('列表配置验证需要提供 view_codes 或真实分页查询 cases，先验证列表基本可用性');
  }
  if (!basic.length && !cases.length && !params.race_cases?.length && !params.registered_races) throw new Error('platform 需要 view_codes、query、cases 或已登记竞态风险');
  if (params.query) {
    // 基础请求同时证明清除条件，复用该次查询的总数，避免再发一次空查询。
    basic[0].assertions.push(...cases.find(item => item.name === '清除条件').assertions);
    return [...basic, ...cases.filter(item => item.name !== '清除条件')];
  }
  return [...basic, ...cases];
}

export function registerFuyunVerify(pi, Type, deps) {
  pi.registerTool({
    name: 'fuyun_verify', label: 'Fuyun 定向验证', executionMode: 'sequential',
    description: '浮云验证：platform 先用业务账号执行受影响列表基础查询，失败即停止，再验证本次改动；只传 view_codes 即可查基本可用性。backend 按项目配置运行指定测试。仅保存 evidence/，不写业务数据。',
    promptGuidelines: [
      '后端先读项目 AGENTS.md，传 target、tests；javac 必须 sources，编译本次源码。环境失败先修环境，不临时切换构建路线。',
      'fuyun_verify 列表改动先传 kind=platform,view_codes=[受影响的viewCode]；工具先查业务账号空条件第一页，500/结构错误即失败，401/403/连接不可用为pending，均停止后续用例。query 或分页列表 runtime cases 自动追加基础查询；有真实页面上下文时用 cases 保留参数和父子关系。',
      'fuyun_verify 只补本次改动的专项验证：筛选用 query={view_code,field,value,no_match_value,expected_total?,baseline_total?}；排序等用 cases。已有配置回读直接引用，不为凑检查数量重查；未提供足量样本的翻页明确待验。',
      '配置写入已通过的快照/回读证据直接复用；仅补运行时检查。业务写入仍走 fuyun_execute，不在此工具中执行。',
      '结果输出各检查的状态、范围和证据；runtime 仅表示本次传入真实运行时检查，页面交互、部署及未覆盖需求仍需明确列出。复核引用此结果，不重复跑。',
      'min 只比较数值；数组条数用 path.length min N，数组非空用 op=non_empty,expected=true。类型错误按返回提示修正后重跑同一请求，保留其余断言和阈值；工作台仅在同轮同版本且响应一致时自动审计等价纠错。',
      '仅为定位既有验收单据的 cases 标记 purpose=sample_lookup；成功分页请求返回零条时自动保留 pending，不追加基础查询、不停止其他检查、不请求用户批准。验证筛选、排序、回填等功能使用默认行为检查，真实失败仍阻断。',
    ],
    parameters: Type.Object({
      kind: Type.Union([Type.Literal('backend'), Type.Literal('platform')]),
      target: Type.Optional(Type.String()),
      tests: Type.Optional(Type.Array(Type.String(), { minItems: 1 })),
      sources: Type.Optional(Type.Array(Type.String())),
      retry_reason: Type.Optional(Type.String()),
      view_codes: Type.Optional(Type.Array(Type.String({ minLength: 1 }), { minItems: 1, maxItems: 20, description: '本次受影响列表的 viewCode；自动先跑业务账号空条件分页查询' })),
      query: Type.Optional(Type.Object({ view_code: Type.String(), field: Type.String(), value: Type.String({ minLength: 1 }),
        no_match_value: Type.String({ minLength: 1 }), result_field: Type.Optional(Type.String()), query_op: Type.Optional(Type.String()),
        expected_total: Type.Optional(Type.Integer({ minimum: 1 })), baseline_total: Type.Optional(Type.Integer({ minimum: 1 })) })),
      cases: Type.Optional(Type.Array(Type.Object({
        name: Type.String(), scope: Type.Union([Type.Literal('configuration'), Type.Literal('runtime')]),
        purpose: Type.Optional(Type.Literal('sample_lookup', { description: '仅定位既有验收单据；不用于验证功能行为' })),
        endpoint: Type.String(), query_payload: Type.Optional(Type.Any()),
        assertions: Type.Array(Type.Object({ path: Type.String(),
          op: Type.Optional(Type.Union(['eq','min','non_empty','contains','all_eq','all_contains','sorted'].map(v => Type.Literal(v)))),
          expected: Type.Any(), field: Type.Optional(Type.String()) }), { minItems: 1 }),
      }), { minItems: 1, maxItems: 12 })),
      race_cases: Type.Optional(Type.Array(Type.Object({
        name: Type.String({ minLength: 1 }), manifest_path: Type.String({ minLength: 1 }),
      }), { minItems: 1, maxItems: 4, description: '当前任务 evidence/ 下显式绑定对象、版本、快照、输入、顺序和断言的竞态 manifest' })),
    }),
    async execute(_id, params, signal, _update, ctx) {
      const started = Date.now();
      const cwd = ctx?.cwd || process.cwd();
      const token = createHash('sha256').update(JSON.stringify(params)).digest('hex').slice(0, 12) + '-' + randomUUID();
      const summaryPath = deps.outputPath(`fuyun-verification-${token}.json`, cwd);
      let result;
      if (params.kind === 'backend') {
        if (!params.target || !params.tests?.length) throw new Error('backend 需要 AGENTS.md 中的 target 和 tests');
        const directory = join(dirname(summaryPath), `fuyun-tests-${createHash('sha256').update(JSON.stringify([params.target, params.tests])).digest('hex').slice(0, 12)}`);
        mkdirSync(directory, { recursive: true });
        deps.outputPath(join(directory, 'verification-run.json'), cwd);
        const args = [deps.backendScript, '--project-root', cwd, '--target', params.target, '--output', directory];
        for (const test of params.tests) args.push('--test', test);
        for (const source of params.sources || []) args.push('--source', source);
        if (params.retry_reason) args.push('--retry-reason', params.retry_reason);
        const run = await pi.exec('python3', args, { timeout: 240_000, signal });
        try { result = JSON.parse(run.stdout.trim()); }
        catch { result = { status: 'pending', reason: '固定验证执行器未返回有效结果；检查工具链', runtime: 'pending' }; }
        if (['environment_unavailable','unchanged_failure'].includes(result.status)) result = { ...result, status: 'pending' };
        if (existsSync(join(directory, 'verification-run.json'))) result.evidence = join(directory, 'verification-run.json');
      } else {
        const cases = platformCases({ ...params, registered_races: Boolean(deps.raceVerify) });
        for (const item of cases) {
          deps.validate(item);
          if (!item.assertions?.length) throw new Error('每项验证需要非空断言');
          for (const check of item.assertions) {
            if (!check.path || (['all_eq','all_contains','sorted'].includes(check.op) && !check.field)) throw new Error('断言需要明确 path，all_eq/sorted 还需 field');
            if (check.op === 'sorted' && !['asc','desc'].includes(check.expected)) throw new Error('sorted expected 只能是 asc/desc');
            if (check.op === 'min' && typeof check.expected !== 'number') throw new Error('min expected 必须是数值');
            if (check.op === 'non_empty' && check.expected !== true) throw new Error('non_empty expected 必须是 true');
          }
        }
        const checks = await verifyCases(cases, item => deps.request(item, cwd), (item, body) => {
          const index = cases.indexOf(item);
          const path = deps.outputPath(`fuyun-verification-${token}-${index}.json`, cwd);
          writeFileSync(path, JSON.stringify(body, null, 2) + '\n', { mode: 0o600 });
          return path;
        }, { stopOnFailure: true });
        const race = deps.raceVerify
          ? await deps.raceVerify(params.race_cases || [], cwd, signal, checks.some(c => c.status !== 'passed' && c.reason_code !== 'sample_unavailable'))
          : params.race_cases?.length ? [{ check_id: 'race:unavailable', name: '竞态复现', scope: 'runtime', phase: 'race', status: 'pending', reason: '未配置竞态复现执行器' }] : [];
        checks.push(...race);
        if (!checks.length) throw new Error('本任务无已登记竞态风险，请提供实际验证对象');
        const runtimeChecks = checks.filter(c => c.scope === 'runtime');
        result = { status: checks.some(c => c.status === 'failed') ? 'failed' : checks.every(c => c.status === 'passed') ? 'passed' : 'pending',
          runtime: !runtimeChecks.length ? 'pending' : runtimeChecks.some(c => c.status === 'failed') ? 'failed' : runtimeChecks.every(c => c.status === 'passed') ? 'passed' : 'pending',
          checks, ...(race.length ? { race } : {}), ...(params.query ? { unverified: [...(params.query.expected_total > 5 ? [] : ['无足量样本证明翻页']), ...(params.query.baseline_total === undefined ? ['未提供写前总数，未断言清除后数量不变'] : [])] } : {}), scope: '仅本次指定只读请求和断言；不代表页面交互、业务写入或全部需求通过' };
      }
      const summary = { ...result, kind: params.kind, ...(params.kind === 'backend' ? { target: params.target } : {}),
        completed_at: Date.now(), duration_ms: Date.now() - started, summary_path: summaryPath };
      writeFileSync(summaryPath, JSON.stringify(summary, null, 2) + '\n', { mode: 0o600 });
      return { content: [{ type: 'text', text: JSON.stringify(summary) }], details: { fuyun_verification: summary }, isError: summary.status === 'failed' || summary.status === 'timeout' };
    },
  });
}
