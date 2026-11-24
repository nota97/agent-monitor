import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, writeFileSync, readFileSync, rmSync, symlinkSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { registerRaceRisk, verifyRegisteredRaces, detectRaceRisk } from '../extensions/fuyun-race.mjs';

const execute = async (script, request) => {
  try {
    const run = await promisify(execFile)(process.execPath, [script, request]);
    return { code: 0, ...run };
  } catch (error) { return { code: error.code, stdout: error.stdout, stderr: error.stderr }; }
};

function setup(t, mode = 'fixed') {
  const dir = mkdtempSync(join(tmpdir(), 'fuyun-race-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const options = { evidenceDir: dir, target: 'form:123', baseUrl: 'http://test', behaviorRevision: 1,
    before: { result: { id: '123', formModel: JSON.stringify({ afterLoad: 'old' }) } },
    after: { id: '123', formModel: JSON.stringify({ afterLoad: 'new' }) } };
  const risk = registerRaceRisk(options);
  writeFileSync(join(dir, 'fixture.json'), JSON.stringify({ mode }));
  writeFileSync(join(dir, 'order.json'), JSON.stringify(['supplier', 'client', 'supplier-response']));
  writeFileSync(join(dir, 'runner.cjs'), `
    const fs = require('node:fs');
    const q = JSON.parse(fs.readFileSync(process.argv[2]));
    const fixture = JSON.parse(fs.readFileSync(q.fixture_path));
    const snapshot = JSON.parse(fs.readFileSync(q.snapshot_path));
    if (fixture.mode === 'empty') process.exit(0);
    if (fixture.mode === 'dependency') require('./missing-dependency');
    const ok = fixture.mode === 'no-repro' || (fixture.mode !== 'broken' && snapshot.formModel.includes('new'));
    console.log(JSON.stringify({ protocol: 1, phase: q.phase, target: q.target,
      behavior_revision: q.behavior_revision, snapshot_sha256: q.snapshot_sha256,
      fixture_sha256: q.fixture_sha256, order_sha256: q.order_sha256,
      request_order: fixture.mode === 'wrong-order' ? [] : JSON.parse(fs.readFileSync(q.order_path)),
      observations: { selected: ok ? 'client' : 'supplier' } }));
  `);
  const manifest = { version: 1, cases: [{ requirement_id: risk.id, target: risk.target,
    behavior_revision: 1, before_sha256: risk.before_sha256, after_sha256: risk.after_sha256,
    script_path: 'runner.cjs', fixture_path: 'fixture.json', order_path: 'order.json', dependency_paths: [],
    assertions: [{ path: 'selected', expected: 'client' }] }] };
  writeFileSync(join(dir, 'fuyun-race-cases.json'), JSON.stringify(manifest));
  return { dir, risk, options, manifest, verify: () => verifyRegisteredRaces({ evidenceDir: dir, behaviorRevision: 1, execute }) };
}

test('exit0但没有观测不能通过，必须真实运行旧新版', async t => {
  const env = setup(t, 'empty');
  assert.equal((await env.verify())[0].status, 'pending');
});

for (const [mode, expected] of [['fixed','passed'], ['broken','failed'], ['no-repro','pending'], ['dependency','pending'], ['wrong-order','pending']]) {
  test(`结构化成对回放 ${mode}: ${expected}`, async t => {
    const env = setup(t, mode);
    const [row] = await env.verify();
    assert.equal(row.status, expected);
    if (mode === 'fixed') {
      const report = JSON.parse(readFileSync(row.evidence));
      assert.equal(report.before.checks[0].passed, false);
      assert.equal(report.after.checks[0].passed, true);
    }
  });
}

test('仅精确目标与实际变更命中风险；JSON、数组删除可识别', () => {
  assert.equal(detectRaceRisk({ afterLoad: 'same', label: 'old' }, { afterLoad: 'same', label: 'new' }).risky, false);
  assert.equal(detectRaceRisk({ formModel: '{"afterLoad":"same","label":"old"}' }, { formModel: '{"afterLoad":"same","label":"new"}' }).risky, false);
  assert.equal(detectRaceRisk({ config: [{ watch: 'old' }] }, { config: [] }).risky, true);
  assert.equal(detectRaceRisk({ config: { watch: 'old' } }, { config: {} }).risky, true);
  assert.equal(detectRaceRisk({ label: 'race afterLoad' }, { label: 'watch' }).risky, false);
});

test('无登记脚本是pending，不能靠文件名自动执行', async t => {
  const env = setup(t);
  rmSync(join(env.dir, 'fuyun-race-cases.json'));
  assert.equal((await env.verify())[0].status, 'pending');
});

test('缓存需所有绑定及证据一致，变动后失效；无关写入不会添加风险', async t => {
  const env = setup(t);
  assert.equal((await env.verify())[0].status, 'passed');
  assert.equal((await env.verify())[0].cached, true);
  writeFileSync(join(env.dir, 'order.json'), JSON.stringify(['client', 'supplier']));
  const changed = await env.verify();
  assert.equal(changed[0].cached, false);
  const next = registerRaceRisk({ ...env.options, after: { id: '123', label: 'new' } });
  assert(next, '已登记对象的后续写入也必须使旧缓存失效');
  assert.notEqual(next.id, env.risk.id);
  assert.equal((await env.verify())[0].status, 'pending');
  assert.equal(registerRaceRisk({ ...env.options, target: 'form:456', before: { id: '456', label: 'old' }, after: { id: '456', label: 'new' } }), undefined);
});

test('已知失败不能被缺依赖、缺登记或修订号变化降为pending', async t => {
  const env = setup(t, 'broken');
  assert.equal((await env.verify())[0].status, 'failed');
  rmSync(join(env.dir, 'fixture.json'));
  assert.equal((await env.verify())[0].status, 'failed');
  registerRaceRisk({ ...env.options, after: { ...env.options.after, label: 'retry' } });
  assert.equal((await env.verify())[0].status, 'failed');
});

test('manifest绑定错误与符号链接越出当前任务均不得执行', async t => {
  const env = setup(t);
  env.manifest.cases[0].target = 'form:another';
  writeFileSync(join(env.dir, 'fuyun-race-cases.json'), JSON.stringify(env.manifest));
  assert.equal((await env.verify())[0].status, 'pending');
  env.manifest.cases[0].target = env.risk.target;
  writeFileSync(join(env.dir, 'fuyun-race-cases.json'), JSON.stringify(env.manifest));
  rmSync(join(env.dir, 'runner.cjs'));
  symlinkSync('/etc/hosts', join(env.dir, 'runner.cjs'));
  assert.equal((await env.verify())[0].status, 'pending');
});

test('旧版本缓存不能复用，更新manifest后可在新版本重新验证', async t => {
  const env = setup(t);
  assert.equal((await env.verify())[0].status, 'passed');
  const verify = () => verifyRegisteredRaces({ evidenceDir: env.dir, behaviorRevision: 2, execute });
  assert.equal((await verify())[0].status, 'pending');
  env.manifest.cases[0].behavior_revision = 2;
  writeFileSync(join(env.dir, 'fuyun-race-cases.json'), JSON.stringify(env.manifest));
  const [row] = await verify();
  assert.equal(row.status, 'passed');
  assert.equal(row.behavior_revision, 2);
  assert.equal(row.cached, false);
});

test('基础检查失败后停止子进程，已登记运行时依赖和证据变化使缓存失效', async t => {
  const env = setup(t);
  writeFileSync(join(env.dir, 'runtime.cjs'), 'exports.version=1;');
  env.manifest.cases[0].dependency_paths = ['runtime.cjs'];
  writeFileSync(join(env.dir, 'fuyun-race-cases.json'), JSON.stringify(env.manifest));
  let calls = 0;
  const verify = blocked => verifyRegisteredRaces({ evidenceDir: env.dir, behaviorRevision: 1,
    blocked, execute: async (...args) => { calls++; return execute(...args); } });
  assert.equal((await verify(true))[0].status, 'pending');
  assert.equal(calls, 0);
  const [passed] = await verify(false);
  assert.equal(passed.status, 'passed');
  assert.equal(calls, 2);
  assert.equal((await verify(false))[0].cached, true);
  assert.equal(calls, 2);
  writeFileSync(join(env.dir, 'runtime.cjs'), 'exports.version=2;');
  assert.equal((await verify(false))[0].cached, false);
  assert.equal(calls, 4);
  writeFileSync(passed.evidence, '{}');
  // 修改当前证据才会失效，旧证据文件的变化不影响新一次通过。
  assert.equal((await verify(false))[0].cached, true);
  const state = JSON.parse(readFileSync(join(env.dir, 'fuyun-race-requirements.json')));
  writeFileSync(state.requirements[0].result.evidence, '{}');
  assert.equal((await verify(false))[0].cached, false);
  assert.equal(calls, 6);
  const current = JSON.parse(readFileSync(join(env.dir, 'fuyun-race-requirements.json')));
  rmSync(current.requirements[0].result.evidence);
  assert.equal((await verify(false))[0].status, 'passed');
  assert.equal(calls, 8);
});

test('验证期间新写入登记不会被旧验证覆盖', async t => {
  const env = setup(t);
  let changed = false;
  await assert.rejects(verifyRegisteredRaces({ evidenceDir: env.dir, behaviorRevision: 1,
    execute: async (...args) => {
      const result = await execute(...args);
      if (!changed) {
        changed = true;
        registerRaceRisk({ ...env.options, after: { ...env.options.after, label: 'concurrent' } });
      }
      return result;
    } }), /登记已变化/);
  const current = JSON.parse(readFileSync(join(env.dir, 'fuyun-race-requirements.json')));
  assert.notEqual(current.requirements[0].id, env.risk.id);
  assert.equal(current.requirements[0].result.status, 'pending');
});
