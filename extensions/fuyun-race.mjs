import { createHash, randomUUID } from 'node:crypto';
import { existsSync, readFileSync, writeFileSync, renameSync, realpathSync, mkdirSync } from 'node:fs';
import { join, resolve, relative, isAbsolute } from 'node:path';
import { isDeepStrictEqual } from 'node:util';

export const RACE_REGISTRY = 'fuyun-race-requirements.json';
const RISK_KEYS = ['afterLoad', 'watch', 'watcher', 'sqlCode', 'enterBackOptions', 'refreshDictData', 'initDictData', 'updateBySqlCode'];
const sha = value => createHash('sha256').update(value).digest('hex');
const at = (value, path) => path ? path.split('.').reduce((v, key) => v?.[key], value) : value;
const json = value => JSON.stringify(value, null, 2) + '\n';

function decode(value) {
  if (typeof value !== 'string' || !/^[\s]*[\[{]/.test(value)) return value;
  try { return JSON.parse(value); } catch { return value; }
}

function differences(before, after, path = '', changes = []) {
  before = decode(before); after = decode(after);
  if (isDeepStrictEqual(before, after)) return changes;
  if (before && typeof before === 'object' || after && typeof after === 'object') {
    for (const key of new Set([...Object.keys(before || {}), ...Object.keys(after || {})])) {
      differences(before?.[key], after?.[key], path ? `${path}.${key}` : key, changes);
    }
  } else changes.push({ path, before, after });
  return changes;
}

// 顶层是 PATCH 字段集合；已提交 JSON/数组内部则比较完整内容（包括删除）。
export function detectRaceRisk(before, after) {
  const changes = Object.entries(after || {}).flatMap(([key, value]) => differences(before?.[key], value, key));
  const signals = RISK_KEYS.filter(key => changes.some(change => change.path.split('.').includes(key)
    || /(?:script|event|code|js)$/i.test(change.path.split('.').at(-1))
      && new RegExp(`\\b${key}\\b`).test(`${change.before || ''}\n${change.after || ''}`)));
  return { risky: signals.length > 0, signals, changed_paths: changes.map(change => change.path) };
}

function targetSnapshot(body, target, verifyPath) {
  const id = target.slice(target.indexOf(':') + 1);
  const paths = verifyPath ? [verifyPath] : ['id', 'data.id', 'result.id', 'result.0.id', 'result.records.0.id'];
  for (const path of paths) {
    if (String(at(body, path)) === id) return at(body, path.split('.').slice(0, -1).join('.'));
  }
  throw new Error('竞态登记无法精确定位目标快照');
}

function localFile(directory, filename) {
  const root = realpathSync(directory);
  const file = realpathSync(resolve(directory, filename));
  const path = relative(root, file);
  if (!path || path === '..' || path.startsWith('../') || isAbsolute(path)) throw new Error('竞态物料必须位于当前任务 evidence 内');
  return file;
}

function load(directory) {
  const path = join(directory, RACE_REGISTRY);
  if (!existsSync(path)) return { version: 1, requirements: [] };
  const state = JSON.parse(readFileSync(localFile(directory, path), 'utf8'));
  if (state.version !== 1 || !Array.isArray(state.requirements)) throw new Error('竞态风险登记格式无效');
  return state;
}

function persist(directory, state) {
  const path = join(directory, RACE_REGISTRY);
  const temporary = `${path}.${randomUUID()}.tmp`;
  writeFileSync(temporary, json(state), { mode: 0o600 });
  renameSync(temporary, path);
}

export function registerRaceRisk({ evidenceDir, target, baseUrl, behaviorRevision, before, after, verifyPath }) {
  const previous = targetSnapshot(before, target, verifyPath);
  const risk = detectRaceRisk(previous, after);
  const state = load(evidenceDir);
  const key = `${baseUrl.replace(/\/$/, '')}|${target}`;
  const existing = state.requirements.find(row => row.key === key);
  if (!risk.risky && !existing) return undefined;
  // 后续写入保留最早的旧版，确保继续修配置后仍能复现原始问题。
  const id = randomUUID();
  mkdirSync(evidenceDir, { recursive: true });
  const beforePath = existing?.before_path || join(evidenceDir, `fuyun-race-${id}-before.json`);
  const afterPath = join(evidenceDir, `fuyun-race-${id}-after.json`);
  if (!existing) writeFileSync(beforePath, json(previous), { mode: 0o600 });
  const candidate = { ...previous, ...after };
  writeFileSync(afterPath, json(candidate), { mode: 0o600 });
  const row = { id, key, target, behavior_revision: behaviorRevision, ...risk,
    before_path: beforePath, before_sha256: existing?.before_sha256 || sha(readFileSync(beforePath)),
    after_path: afterPath, after_sha256: sha(readFileSync(afterPath)),
    known_failed: existing?.known_failed || existing?.result?.status === 'failed' || false,
    created_at: Date.now(), result: { status: 'pending' } };
  state.requirements = [...state.requirements.filter(item => item.key !== key), row];
  persist(evidenceDir, state);
  return row;
}

export function recordRaceReadback(evidenceDir, requirement, body, verifyPath) {
  if (!requirement) return;
  const value = targetSnapshot(body, requirement.target, verifyPath);
  const state = load(evidenceDir);
  const row = state.requirements.find(item => item.id === requirement.id);
  if (!row) throw new Error('竞态风险登记已变化');
  if (sha(json(value)) === row.after_sha256) return;
  row.id = randomUUID();
  row.after_path = join(evidenceDir, `fuyun-race-${row.id}-after.json`);
  row.known_failed ||= row.result?.status === 'failed';
  row.result = { status: 'pending' };
  writeFileSync(row.after_path, json(value), { mode: 0o600 });
  row.after_sha256 = sha(readFileSync(row.after_path));
  persist(evidenceDir, state);
  Object.assign(requirement, row);
}

export function recordPendingRaceReadback(evidenceDir, target, baseUrl, body, verifyPath) {
  const key = `${baseUrl.replace(/\/$/, '')}|${target}`;
  const row = load(evidenceDir).requirements.find(item => item.key === key);
  recordRaceReadback(evidenceDir, row, body, verifyPath);
}

function prepare(directory, row, manifestPaths, revision) {
  let manifest, manifestPath;
  for (const path of manifestPaths) {
    const file = localFile(directory, path);
    const value = JSON.parse(readFileSync(file, 'utf8'));
    if (value.version !== 1 || !Array.isArray(value.cases)) throw new Error('竞态 manifest 需要 version=1 和 cases');
    const matches = value.cases.filter(item => item.requirement_id === row.id);
    if (matches.length > 1 || matches.length && manifest) throw new Error('竞态登记重复');
    if (matches.length) { manifest = matches[0]; manifestPath = file; }
  }
  if (!manifest) throw new Error('缺少本风险的明确复现配置；登记 fuyun-race-cases.json');
  for (const key of ['target', 'before_sha256', 'after_sha256']) {
    if (manifest[key] !== row[key]) throw new Error(`竞态 manifest 绑定不一致：${key}`);
  }
  if (manifest.behavior_revision !== revision) throw new Error('竞态 manifest 对应旧行为版本；请更新版本并重新验证');
  if (!Array.isArray(manifest.assertions) || !manifest.assertions.length
    || manifest.assertions.some(check => !check.path || !Object.hasOwn(check, 'expected'))
    || new Set(manifest.assertions.map(check => check.path)).size !== manifest.assertions.length) throw new Error('竞态断言必须非空且路径唯一');
  if (!Array.isArray(manifest.dependency_paths)) throw new Error('请显式登记 dependency_paths（无依赖时为空数组）');
  const paths = { script: manifest.script_path, fixture: manifest.fixture_path, order: manifest.order_path,
    before: row.before_path, after: row.after_path, manifest: manifestPath,
    ...Object.fromEntries(manifest.dependency_paths.map((path, i) => [`dependency_${i}`, path])) };
  const files = Object.fromEntries(Object.entries(paths).map(([key, path]) => {
    if (typeof path !== 'string' || !path) throw new Error('缺少竞态物料路径');
    const file = localFile(directory, path);
    return [key, { path: file, sha256: sha(readFileSync(file)) }];
  }));
  if (files.before.sha256 !== row.before_sha256 || files.after.sha256 !== row.after_sha256) throw new Error('竞态快照已变化');
  const order = JSON.parse(readFileSync(files.order.path, 'utf8'));
  if (!Array.isArray(order) || !order.length) throw new Error('请求顺序必须是非空数组');
  return { manifest, files, order, binding: sha(JSON.stringify([row.id, revision, files])) };
}

function observed(run, request, order, assertions) {
  if (run.code !== 0) throw new Error('复现环境或依赖不可用，未取得完整观测');
  let report;
  try { report = JSON.parse(run.stdout.trim()); } catch { throw new Error('复现脚本缺少结构化观测报告，退出码不能证明修复'); }
  if (report.protocol !== 1) throw new Error('复现报告协议无效');
  for (const key of ['phase', 'target', 'behavior_revision', 'snapshot_sha256', 'fixture_sha256', 'order_sha256']) {
    if (report[key] !== request[key]) throw new Error(`复现报告绑定不一致：${key}`);
  }
  if (!isDeepStrictEqual(report.request_order, order)) throw new Error('实际请求顺序与登记顺序不一致');
  const checks = assertions.map(({ path, expected }) => {
    const actual = at(report.observations, path);
    if (actual === undefined) throw new Error(`复现观测缺少 ${path}`);
    return { path, expected, actual, passed: isDeepStrictEqual(actual, expected) };
  });
  return { ...report, checks };
}

function evidenceUnchanged(directory, result) {
  try { return sha(readFileSync(localFile(directory, result.evidence))) === result.evidence_sha256; }
  catch { return false; }
}

export async function verifyRegisteredRaces({ evidenceDir, behaviorRevision, execute, manifestPaths = [], signal, blocked = false }) {
  const state = load(evidenceDir);
  const generation = sha(JSON.stringify(state));
  const results = [];
  for (const row of state.requirements) {
    const started = Date.now();
    let result;
    try {
      const paths = manifestPaths.length ? manifestPaths : row.manifest_paths || [join(evidenceDir, 'fuyun-race-cases.json')];
      const prepared = prepare(evidenceDir, row, paths, behaviorRevision);
      const { manifest, files, order, binding } = prepared;
      const prior = row.result;
      if (prior?.status === 'passed' && prior.binding === binding && evidenceUnchanged(evidenceDir, prior)) {
        result = { ...prior, cached: true };
      } else {
        if (blocked) throw new Error('基础检查未通过，停止后续竞态执行');
        const outcomes = {};
        for (const phase of ['before', 'after']) {
          const request = { protocol: 1, phase, target: row.target, behavior_revision: behaviorRevision,
            snapshot_path: files[phase].path, snapshot_sha256: files[phase].sha256,
            fixture_path: files.fixture.path, fixture_sha256: files.fixture.sha256,
            order_path: files.order.path, order_sha256: files.order.sha256 };
          const path = join(evidenceDir, `fuyun-race-request-${randomUUID()}.json`);
          writeFileSync(path, json(request), { mode: 0o600 });
          const run = await execute(files.script.path, path, signal);
          outcomes[phase] = observed(run, request, order, manifest.assertions);
        }
        // 执行期间物料变化也使结果失效，防止前后使用不同输入。
        for (const file of Object.values(files)) {
          if (sha(readFileSync(localFile(evidenceDir, file.path))) !== file.sha256) throw new Error('执行期间竞态物料已变化');
        }
        const status = outcomes.after.checks.some(c => !c.passed) ? 'failed'
          : outcomes.before.checks.some(c => !c.passed) ? 'passed' : 'pending';
        const evidence = join(evidenceDir, `fuyun-race-result-${randomUUID()}.json`);
        writeFileSync(evidence, json({ requirement_id: row.id, binding, files, assertions: manifest.assertions, ...outcomes }), { mode: 0o600 });
        result = { status, binding, files, evidence, evidence_sha256: sha(readFileSync(evidence)), cached: false,
          ...(status === 'pending' ? { reason: '旧版未复现问题，不能认定修复成功' } : {}) };
        row.manifest_paths = paths;
      }
    } catch (error) {
      result = { status: 'pending', reason: error.code === 'ENOENT' ? '缺少竞态配置、脚本或依赖；请补齐当前任务 evidence 物料' : error.message };
    }
    if (result.status === 'failed') row.known_failed = true;
    if (result.status === 'passed') row.known_failed = false;
    if (result.status === 'pending' && row.known_failed) result = { ...result, status: 'failed', pending_reason: result.reason,
      reason: '先前竞态失败尚未被有效的新旧成对验证解除' };
    row.result = { ...result, completed_at: Date.now() };
    results.push({ ...row.result, requirement_id: row.id, check_id: `race:${row.key}`, name: `竞态：${row.target}`,
      scope: 'runtime', phase: 'race', target: row.target, behavior_revision: behaviorRevision,
      duration_ms: Date.now() - started,
      registration: { manifest_path: join(evidenceDir, 'fuyun-race-cases.json'), version: 1,
        case: { requirement_id: row.id, target: row.target, behavior_revision: behaviorRevision,
          before_sha256: row.before_sha256, after_sha256: row.after_sha256,
          script_path: '<runner.cjs>', fixture_path: '<fixture.json>', order_path: '<order.json>',
          dependency_paths: [], assertions: [{ path: '<observation>', expected: '<expected>' }] } } });
  }
  if (state.requirements.length) {
    if (sha(JSON.stringify(load(evidenceDir))) !== generation) throw new Error('执行期间竞态登记已变化，未覆盖新登记；请重新验证');
    persist(evidenceDir, state);
  }
  return results;
}
