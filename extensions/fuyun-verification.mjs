import { createHash } from 'node:crypto';
import { existsSync, mkdirSync, writeFileSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { isDeepStrictEqual } from 'node:util';

function at(value, path) {
  return path ? path.split('.').reduce((v, key) => v?.[key], value) : value;
}

export function assertResponse(body, assertions) {
  return assertions.map(({ path, op = 'eq', expected, field }) => {
    const actual = at(body, path);
    let passed = false;
    if (op === 'eq') passed = actual !== undefined && isDeepStrictEqual(actual, expected);
    if (op === 'min') passed = typeof actual === 'number' && actual >= expected;
    if (op === 'contains') passed = typeof actual === 'string' ? actual.includes(expected) : Array.isArray(actual) && actual.some(v => isDeepStrictEqual(v, expected));
    if (op === 'all_contains') passed = Array.isArray(actual) && actual.length > 0 && actual.every(v => typeof at(v, field) === 'string' && at(v, field).toLowerCase().includes(String(expected).toLowerCase()));
    if (op === 'all_eq') passed = Array.isArray(actual) && actual.length > 0 && actual.every(v => isDeepStrictEqual(at(v, field), expected));
    if (op === 'sorted') {
      // 同一排序类型比较，空数组/单行无法证明顺序，缺失或混合类型也不算通过。
      const values = Array.isArray(actual) ? actual.map(v => at(v, field)) : [];
      passed = values.length >= 2 && values.every(v => typeof v === typeof values[0] && ['string', 'number'].includes(typeof v))
        && values.slice(1).every((v, i) => expected === 'desc' ? values[i] >= v : values[i] <= v);
    }
    return { path, op, expected, field, passed, actual: Array.isArray(actual) ? { count: actual.length } : actual };
  });
}

export function responseSucceeded(response) {
  const body = response.json;
  if (response.status < 200 || response.status >= 300 || !body || typeof body !== 'object') return false;
  if (body.success === false) return false;
  if (Object.hasOwn(body, 'code') && ![0, 200, '0', '200'].includes(body.code)) return false;
  return true;
}

export async function verifyCases(cases, request, save) {
  const results = [];
  for (const item of cases) {
    const start = Date.now();
    try {
      const response = await request(item);
      const checks = assertResponse(response.json, item.assertions);
      const denied = [401, 403, '401', '403'].includes(response.status) || [401, 403, '401', '403'].includes(response.json?.code);
      const status = denied ? 'pending' : responseSucceeded(response) && checks.every(c => c.passed) ? 'passed' : 'failed';
      const evidence = save(item, response.json ?? { http_status: response.status });
      results.push({ name: item.name, scope: item.scope, status, endpoint: item.endpoint,
        duration_ms: Date.now() - start, checks, evidence });
    } catch {
      // 认证/连接异常不回显原始响应或凭证，也不能冒充功能失败/通过。
      results.push({ name: item.name, scope: item.scope, status: 'pending', duration_ms: Date.now() - start,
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

export function registerFuyunVerify(pi, Type, deps) {
  pi.registerTool({
    name: 'fuyun_verify', label: 'Fuyun 定向验证',
    description: '统一验证入口。backend 按项目 AGENTS.md 的 fuyun-verify 配置运行指定测试；platform 对明确对象和样本批量做只读验证与断言。仅保存当前工作包 evidence/，不写平台或业务数据。',
    promptGuidelines: [
      '后端先读项目 AGENTS.md，传 target、tests；javac 必须 sources，编译本次源码。环境失败先修环境，不临时切换构建路线。',
      '列表包含查询优先传 query={view_code,field,value,no_match_value,expected_total?,baseline_total?}，生成命中/无匹配/清除/有足量样本的翻页检查。其他平台验证传 cases，每项包含 scope=configuration|runtime、真实只读端点、样本请求及非空断言。请求成功不等于业务通过；查询列检查 viewSql/countSql，至少包含命中、无匹配、翻页和清除条件；排序比较字段须符合实际排序语义。',
      '配置写入已通过的快照/回读证据直接复用；仅补运行时检查。业务写入仍走 fuyun_execute，不在此工具中执行。',
      '结果输出各检查的状态、范围和证据；runtime 仅表示本次传入真实运行时检查，页面交互、部署及未覆盖需求仍需明确列出。复核引用此结果，不重复跑。',
    ],
    parameters: Type.Object({
      kind: Type.Union([Type.Literal('backend'), Type.Literal('platform')]),
      target: Type.Optional(Type.String()),
      tests: Type.Optional(Type.Array(Type.String(), { minItems: 1 })),
      sources: Type.Optional(Type.Array(Type.String())),
      retry_reason: Type.Optional(Type.String()),
      query: Type.Optional(Type.Object({ view_code: Type.String(), field: Type.String(), value: Type.String({ minLength: 1 }),
        no_match_value: Type.String({ minLength: 1 }), result_field: Type.Optional(Type.String()), query_op: Type.Optional(Type.String()),
        expected_total: Type.Optional(Type.Integer({ minimum: 1 })), baseline_total: Type.Optional(Type.Integer({ minimum: 1 })) })),
      cases: Type.Optional(Type.Array(Type.Object({
        name: Type.String(), scope: Type.Union([Type.Literal('configuration'), Type.Literal('runtime')]),
        endpoint: Type.String(), query_payload: Type.Optional(Type.Any()),
        assertions: Type.Array(Type.Object({ path: Type.String(),
          op: Type.Optional(Type.Union(['eq','min','contains','all_eq','all_contains','sorted'].map(v => Type.Literal(v)))),
          expected: Type.Any(), field: Type.Optional(Type.String()) }), { minItems: 1 }),
      }), { minItems: 1, maxItems: 12 })),
    }),
    async execute(_id, params, signal, _update, ctx) {
      const started = Date.now();
      const cwd = ctx?.cwd || process.cwd();
      const token = createHash('sha256').update(JSON.stringify(params)).digest('hex').slice(0, 12);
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
        if (params.query && params.cases) throw new Error('query 与 cases 二选一');
        const cases = params.query ? queryCases(params.query) : params.cases;
        if (!cases?.length) throw new Error('platform 需要 query 或 cases');
        for (const item of cases) {
          deps.validate(item);
          if (!item.assertions?.length) throw new Error('每项验证需要非空断言');
          for (const check of item.assertions) {
            if (!check.path || (['all_eq','all_contains','sorted'].includes(check.op) && !check.field)) throw new Error('断言需要明确 path，all_eq/sorted 还需 field');
            if (check.op === 'sorted' && !['asc','desc'].includes(check.expected)) throw new Error('sorted expected 只能是 asc/desc');
            if (check.op === 'min' && typeof check.expected !== 'number') throw new Error('min expected 必须是数值');
          }
        }
        const checks = await verifyCases(cases, item => deps.request(item, cwd), (item, body) => {
          const index = cases.indexOf(item);
          const path = deps.outputPath(`fuyun-verification-${token}-${index}.json`, cwd);
          writeFileSync(path, JSON.stringify(body, null, 2) + '\n', { mode: 0o600 });
          return path;
        });
        const runtimeChecks = checks.filter(c => c.scope === 'runtime');
        result = { status: checks.some(c => c.status === 'failed') ? 'failed' : checks.every(c => c.status === 'passed') ? 'passed' : 'pending',
          runtime: !runtimeChecks.length ? 'pending' : runtimeChecks.some(c => c.status === 'failed') ? 'failed' : runtimeChecks.every(c => c.status === 'passed') ? 'passed' : 'pending',
          checks, ...(params.query ? { unverified: [...(params.query.expected_total > 5 ? [] : ['无足量样本证明翻页']), ...(params.query.baseline_total === undefined ? ['未提供写前总数，未断言清除后数量不变'] : [])] } : {}), scope: '仅本次指定只读请求和断言；不代表页面交互、业务写入或全部需求通过' };
      }
      const summary = { ...result, kind: params.kind, duration_ms: Date.now() - started, summary_path: summaryPath };
      writeFileSync(summaryPath, JSON.stringify(summary, null, 2) + '\n', { mode: 0o600 });
      return { content: [{ type: 'text', text: JSON.stringify(summary) }], details: { fuyun_verification: summary }, isError: summary.status === 'failed' || summary.status === 'timeout' };
    },
  });
}
