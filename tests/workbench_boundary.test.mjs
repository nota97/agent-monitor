import assert from "node:assert/strict";
import { once } from "node:events";
import { mkdtempSync, mkdirSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import contract, { FUYUN_PENDING_ENTRY, REVIEWER_RUN_ENTRY } from "../extensions/workbench-contract.mjs";

const repo = fileURLToPath(new URL("..", import.meta.url));
const globalPath = "/Users/gali/.pi/agent/extensions/gali-workflow.ts";
const gatePath = join(repo, "extensions/workbench-gate.ts");
const dist = join(dirname(process.execPath), "../lib/node_modules/@earendil-works/pi-coding-agent/dist");
const { loadExtensions, createExtensionRuntime } = await import(pathToFileURL(join(dist, "core/extensions/loader.js")));
const { ExtensionRunner } = await import(pathToFileURL(join(dist, "core/extensions/runner.js")));
const { buildSystemPrompt } = await import(pathToFileURL(join(dist, "core/system-prompt.js")));

async function fixture(t, { mode = "change", enabled = true, paths = [globalPath, gatePath] } = {}) {
  const root = realpathSync(mkdtempSync(join(tmpdir(), "workbench-boundary-")));
  mkdirSync(join(root, ".git"));
  const pkg = join(root, "work", "task");
  mkdirSync(join(pkg, "evidence"), { recursive: true });
  writeFileSync(join(pkg, "任务结果.json"), '{"behavior_revision":1}');
  const requests = [], branch = [], confirmations = [];
  const api = { valid: true, contextAvailable: true };
  const server = createServer(async (req, res) => {
    let body = "";
    for await (const chunk of req) body += chunk;
    requests.push({ path: req.url, body: body ? JSON.parse(body) : null });
    const context = req.url.endsWith("/review/context");
    res.writeHead(context && !api.contextAvailable ? 503 : 200, { "Content-Type": "application/json" });
    res.end(JSON.stringify(context ? { work_item_id: "item", description: "原始需求" } : { valid: api.valid, issues: api.valid ? [] : ["真实验证失败"] }));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const env = {
    GALI_WORKBENCH: "1", GALI_WORK_ITEM_ID: "item", GALI_WORK_MODE: mode,
    GALI_REVIEWER_ENABLED: enabled ? "1" : "0", GALI_PROJECT_ROOT: root,
    GALI_WORK_PACKAGE: mode === "investigate" ? undefined : pkg,
    GALI_WORK_PACKAGE_CANDIDATE: pkg, GALI_WORKFLOW_STATE_DIR: join(root, "state"),
    GALI_WORKBENCH_API: `http://127.0.0.1:${server.address().port}`,
    GALI_CONTRACT_PATH: join(repo, "contracts/workbench-contract.json"), PI_SUBAGENT: undefined,
  };
  const previous = Object.fromEntries(Object.keys(env).map(key => [key, process.env[key]]));
  for (const [key, value] of Object.entries(env)) {
    if (value === undefined) delete process.env[key]; else process.env[key] = value;
  }
  t.after(() => {
    for (const [key, value] of Object.entries(previous)) {
      if (value === undefined) delete process.env[key]; else process.env[key] = value;
    }
    server.closeAllConnections(); server.close();
    rmSync(root, { recursive: true, force: true });
  });
  const runtime = createExtensionRuntime();
  runtime.appendEntry = (customType, data) => branch.push({ type: "custom", customType, data: structuredClone(data) });
  const { extensions, errors } = await loadExtensions(paths, root, undefined, runtime);
  assert.deepEqual(errors, []);
  const ctx = { cwd: root, hasUI: true, sessionManager: { getBranch: () => branch },
    ui: { confirm: async title => { confirmations.push(title); return true; }, notify() {}, setStatus() {} } };
  const runner = { extensions, createContext: () => ctx, assertActive() {}, emitError(error) { throw new Error(JSON.stringify(error)); } };
  const call = (toolName, input, toolCallId = "call") => ExtensionRunner.prototype.emitToolCall.call(runner, { type: "tool_call", toolName, input, toolCallId });
  const prompt = async () => {
    const customPrompt = readFileSync("/Users/gali/.pi/agent/APPEND_SYSTEM.md", "utf8");
    const result = await ExtensionRunner.prototype.emitBeforeAgentStart.call(runner, { messageType: "user", prompt: "继续" }, { customPrompt, cwd: root, selectedTools: [] });
    return buildSystemPrompt(result.systemPromptOptions);
  };
  const finish = async (id, failed = false) => {
    let event = { toolName: "subagent", toolCallId: id, input: { agent: "reviewer" }, isError: failed,
      content: [{ type: "text", text: failed ? "connection error" : "STANDARDS_STATUS=pass\nSPEC_STATUS=pass\nRUNTIME_STATUS=pending\nBLOCKERS=无\nREVIEW_STATUS=completed" }] };
    for (const ext of extensions) for (const handler of ext.handlers.get("tool_result") || []) event = { ...event, ...await handler(event, ctx) };
    return event;
  };
  return { root, pkg, branch, confirmations, requests, api, call, prompt, finish, ctx, extensions };
}

test("模式升级后只有工作台提供当前业务规则，重载会话后仍恢复为变更", async t => {
  for (const paths of [[globalPath, gatePath], [gatePath, globalPath]]) {
    await t.test(paths[0] === globalPath ? "全局扩展先加载" : "工作台扩展先加载", async t => {
      const f = await fixture(t, { mode: "investigate", paths });
      assert.match(await f.prompt(), /【当前模式：探索排查】/);
      assert.equal((await f.call("write", { path: join(f.root, "example.txt"), content: "example" }))?.block, true);
      const prompt = await f.prompt();
      assert.doesNotMatch(prompt, /【当前模式：探索排查】|模式=investigate|扩展最多放行一次初审/);
      assert.match(prompt, /模式=change/);
      assert.equal(prompt.split("## 验证\n").length - 1, 1);
      assert.equal(await f.prompt(), prompt);
      const { extensions, errors } = await loadExtensions([gatePath], f.root);
      assert.deepEqual(errors, []);
      const restored = await extensions[0].handlers.get("before_agent_start")[0]({ systemPrompt: "基础提示" }, f.ctx);
      assert.match(restored.systemPrompt, /模式=change/);
    });
  }
});

test("通用安全由全局扩展独立执行，组合加载只确认一次", async t => {
  for (const paths of [[globalPath], [globalPath, gatePath], [gatePath, globalPath]]) {
    await t.test(paths.join(","), async t => {
      const f = await fixture(t, { paths });
      for (const command of ["sudo docker ps", "git push origin main", "rsync -av --delete src/ host:/data/"]) {
        f.confirmations.length = 0;
        assert.notEqual((await f.call("bash", { command }))?.block, true);
        assert.equal(f.confirmations.length, 1, command);
      }
      f.confirmations.length = 0;
      await f.call("write", { path: join(dirname(f.root), "outside.txt"), content: "example" });
      assert.equal(f.confirmations.length, 1);
      assert.equal((await f.call("read", { path: "/Users/gali/.pi/agent/auth.json" }))?.block, true);
      assert.equal((await f.call("write", { path: "/Users/gali/GALIXXX/_local/凭证.md", content: "example" }))?.block, true);
      assert.equal((await f.call("write", { path: "/Users/gali/GALIXXX/raw/secret.md", content: "password=real-secret-value" }))?.block, true);
      f.ctx.hasUI = false;
      assert.equal((await f.call("bash", { command: "sudo docker ps" }))?.block, true);
    });
  }
});

test("关闭 Reviewer 或业务预检失败时不产生运行中复核记录", async t => {
  const f = await fixture(t, { enabled: false });
  assert.equal((await f.call("subagent", { agent: "reviewer", task: "复核" }))?.block, true);
  assert.equal(f.requests.length, 0);
  assert.equal(f.branch.length, 0);
});

test("工作台掌握复核准入，全局扩展只适配结果协议", async t => {
  const f = await fixture(t);
  f.api.valid = false;
  assert.match((await f.call("subagent", { agent: "reviewer", task: "复核" }))?.reason, /真实验证失败/);
  assert.equal(f.branch.length, 0);
  f.api.valid = true;
  f.api.contextAvailable = false;
  assert.equal((await f.call("subagent", { agent: "reviewer", task: "复核" }))?.block, true);
  assert.equal(f.branch.length, 0);
  f.api.contextAvailable = true;
  const input = { agent: "reviewer", task: "复核" };
  assert.notEqual((await f.call("subagent", input, "first"))?.block, true);
  assert.equal(input.task.split("## 验证与复核").length - 1, 1);
  assert.match(input.task, /原始需求/);
  assert.match(input.task, /STANDARDS_STATUS=/);
  assert(f.requests.filter(row => row.path.endsWith("/delivery/prepare")).every(row => row.body.check_only === true));
  const result = await f.finish("first");
  assert.match(result.content.at(-1).text, /WORKBENCH_REVIEW_RESULT=/);
  assert.equal(f.branch.at(-1).data.status, "completed");
  assert.equal((await f.call("subagent", { agent: "reviewer", task: "再复核" }))?.block, true);
  for (const id of ["second", "third"]) {
    assert.notEqual((await f.call("subagent", { agent: "reviewer", task: "阻断问题已修复，仅复核修复点" }, id))?.block, true);
    await f.finish(id);
  }
  for (const id of ["failed", "retry"]) {
    assert.notEqual((await f.call("subagent", { agent: "reviewer", task: "阻断问题已修复，仅复核修复点" }, id))?.block, true);
    await f.finish(id, true);
  }
  assert.match((await f.call("subagent", { agent: "reviewer", task: "阻断问题已修复" }))?.reason, /主 Agent 完成 Standards \/ Spec 自检/);
});

test("并发申请复核时只创建一个运行记录", async t => {
  const f = await fixture(t);
  const results = await Promise.all(["one", "two"].map(id => f.call("subagent", { agent: "reviewer", task: "复核" }, id)));
  assert.equal(results.filter(result => result?.block).length, 1);
  assert.equal(f.branch.filter(entry => entry.customType === REVIEWER_RUN_ENTRY).length, 1);
});

test("正式交付仍检查浮云待回读和审计证据", async t => {
  const f = await fixture(t, { mode: "delivery" });
  f.branch.push({ type: "custom", customType: FUYUN_PENDING_ENTRY, data: { target: "form:123" } });
  assert.match((await f.call("subagent", { agent: "reviewer", task: "复核" }))?.reason, /仍待同对象回读验证/);
  f.branch.push({ type: "custom", customType: FUYUN_PENDING_ENTRY, data: null });
  assert.match((await f.call("subagent", { agent: "reviewer", task: "复核" }))?.reason, /缺少 Fuyun 门禁执行审计标记/);
  writeFileSync(join(f.pkg, "evidence", "audit.md"), contract.fuyun_audit_markers.join("\n"));
  assert.notEqual((await f.call("subagent", { agent: "reviewer", task: "复核" }))?.block, true);
});

test("独立 Pi 会话保留原复核次数限制", async t => {
  const f = await fixture(t, { paths: [globalPath] });
  delete process.env.GALI_WORKBENCH;
  for (const id of ["first", "second"]) {
    assert.notEqual((await f.call("subagent", { agent: "reviewer", task: "阻断问题已修复" }, id))?.block, true);
    await f.finish(id);
  }
  assert.equal((await f.call("subagent", { agent: "reviewer", task: "阻断问题已修复" }, "third"))?.block, true);
});
