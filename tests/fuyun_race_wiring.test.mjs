import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createServer } from 'node:http';
import { loadExtensions, createExtensionRuntime } from '/Users/gali/.nvm/versions/node/v22.19.0/lib/node_modules/@earendil-works/pi-coding-agent/dist/core/extensions/loader.js';

test('真实Pi：单次/批量只登记；验证自动消费；竞态失败后仍可修配置，pending不能消除失败', async t => {
  const root = fs.realpathSync(fs.mkdtempSync(join(tmpdir(), 'race-pi-')));
  const pkg = join(root, 'work', 'task');
  const evidence = join(pkg, 'evidence');
  fs.mkdirSync(evidence, { recursive: true });
  fs.mkdirSync(join(root, '_local'));
  fs.writeFileSync(join(pkg, '任务结果.json'), '{"behavior_revision":1}');
  const models = new Map(['12345', '67890'].map(id => [id, { id, afterLoad: 'old' }]));
  const server = createServer(async (req, res) => {
    const url = new URL(req.url, 'http://local');
    if (req.method === 'POST') {
      let body = '';
      for await (const chunk of req) body += chunk;
      const value = JSON.parse(body);
      models.set(value.id, { ...models.get(value.id), ...value });
      res.end('{"success":true,"code":200}');
    } else res.end(JSON.stringify({ success: true, code: 200, result: models.get(url.searchParams.get('id')) }));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  fs.writeFileSync(join(root, '_local/凭证.md'), base);
  const env = { GALI_WORKBENCH: '1', GALI_PROJECT_ROOT: root, GALI_WORK_PACKAGE: pkg,
    GALI_WORKFLOW_STATE_DIR: join(root, 'state'), FUYUN_TOKEN: 'synthetic-test-token' };
  const previous = Object.fromEntries(Object.keys(env).map(k => [k, process.env[k]]));
  Object.assign(process.env, env);
  t.after(() => {
    for (const [key, value] of Object.entries(previous)) {
      if (value === undefined) delete process.env[key]; else process.env[key] = value;
    }
    server.close();
    fs.rmSync(root, { recursive: true, force: true });
  });
  const runtime = createExtensionRuntime();
  const entries = [];
  runtime.appendEntry = (key, value) => entries.push([key, value]);
  const { extensions, errors } = await loadExtensions(['/Users/gali/.pi/agent/extensions/gali-workflow.ts'], root, undefined, runtime);
  assert.deepEqual(errors, []);
  const tools = extensions[0].tools;
  const notifications = [];
  const run = (name, params) => tools.get(name).definition.execute('test', params, undefined, undefined, {
    cwd: root, ui: { notify: message => notifications.push(message), setStatus() {} },
  });
  const pairs = () => fs.readdirSync(evidence).filter(name => name.endsWith('.snapshots.json'))
    .map(name => JSON.parse(fs.readFileSync(join(evidence, name), 'utf8')));
  const item = id => ({ target: `form:${id}`, snapshot_endpoint: `/api/eform/manage/actAppForm/queryById?id=${id}`,
    write_endpoint: '/api/eform/manage/actAppForm/edit', payload: JSON.stringify({ id, afterLoad: 'new' }),
    verify_assertions: '{"result.afterLoad":"new"}' });
  const single = await run('fuyun_write', { base_url: base, ...item('12345') });
  assert.equal(single.details.fuyun_race_requirements.length, 1);
  fs.writeFileSync(join(evidence, 'batch.json'), JSON.stringify({ version: 1, base_url: base, items: [item('67890')] }));
  const batch = await run('fuyun_batch_apply', { manifest_path: join(evidence, 'batch.json') });
  assert.equal(batch.details.fuyun_race_requirements.length, 1);
  assert.deepEqual(pairs().map(({ target, before, after }) => [target, before.afterLoad, after.afterLoad]).sort(),
    [['form:12345', 'old', 'new'], ['form:67890', 'old', 'new']]);
  assert.equal(notifications.filter(message => /^\[Fuyun 写入完成\].*；审计：/.test(message)).length, 2);
  const registry = () => JSON.parse(fs.readFileSync(join(evidence, 'fuyun-race-requirements.json')));
  assert.equal(registry().requirements.length, 2);
  assert(registry().requirements.every(row => row.result.status === 'pending'));
  const unconfigured = await run('fuyun_verify', { kind: 'platform' });
  assert.equal(unconfigured.details.fuyun_verification.runtime, 'pending');
  fs.writeFileSync(join(evidence, 'runner.cjs'), `
    const fs = require('node:fs');
    const q = JSON.parse(fs.readFileSync(process.argv[2]));
    const model = JSON.parse(fs.readFileSync(q.snapshot_path));
    console.log(JSON.stringify({ protocol:1, phase:q.phase, target:q.target, behavior_revision:q.behavior_revision,
      snapshot_sha256:q.snapshot_sha256, fixture_sha256:q.fixture_sha256, order_sha256:q.order_sha256,
      request_order:JSON.parse(fs.readFileSync(q.order_path)), observations:{ selected:model.afterLoad === 'fixed' ? 'client' : 'supplier' } }));
  `);
  fs.writeFileSync(join(evidence, 'input.json'), '{}');
  fs.writeFileSync(join(evidence, 'order.json'), '["supplier","client","supplier-response"]');
  const configure = () => fs.writeFileSync(join(evidence, 'fuyun-race-cases.json'), JSON.stringify({ version:1,
    cases:registry().requirements.map(row => ({ requirement_id:row.id, target:row.target, behavior_revision:1,
      before_sha256:row.before_sha256, after_sha256:row.after_sha256, script_path:'runner.cjs', fixture_path:'input.json',
      order_path:'order.json', dependency_paths:[], assertions:[{path:'selected',expected:'client'}] })) }));
  configure();
  const failed = await run('fuyun_verify', { kind:'platform' });
  assert.equal(failed.details.fuyun_verification.runtime, 'failed');
  assert.equal(failed.details.fuyun_verification.checks.filter(c => c.phase === 'race').length, 2);
  // 竞态失败不持有配置锁：下一次配置修复能执行，故意使字段断言失败制造回读 pending。
  const repair = { ...item('12345'), payload:'{"id":"12345","afterLoad":"fixed"}', verify_assertions:'{"result.afterLoad":"wrong"}' };
  await run('fuyun_write', { base_url:base, ...repair });
  assert.equal(pairs().length, 2);
  const pending = await run('fuyun_verify_pending', { base_url:base, ...repair, verify_assertions:'{"result.afterLoad":"fixed"}' });
  assert.match(pending.content[0].text, /回读通过/);
  assert.deepEqual(pairs().filter(pair => pair.after.afterLoad === 'fixed').map(pair => pair.before.afterLoad), ['new']);
  assert(notifications.some(message => /^\[Fuyun 回读通过\].*；审计：/.test(message)));
  assert.equal(registry().requirements.find(r => r.target === 'form:12345').known_failed, true);
  assert.equal(entries.at(-1)[1], null, '配置pending已解除');
  configure();
  const repaired = await run('fuyun_verify', { kind:'platform' });
  assert.deepEqual(repaired.details.fuyun_verification.race.map(c => c.status).sort(), ['failed','passed']);
  const passed = repaired.details.fuyun_verification.race.find(c => c.status === 'passed');
  assert.equal(passed.target, 'form:12345');
  assert.equal(JSON.parse(fs.readFileSync(registry().requirements.find(r => r.target === passed.target).before_path)).afterLoad, 'old');
  assert.equal(tools.has('fuyun_race_check'), false);
});
