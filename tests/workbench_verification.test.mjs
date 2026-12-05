import assert from "node:assert/strict";
import { once } from "node:events";
import { mkdtempSync, mkdirSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import vm from "node:vm";

import { addVerificationReviewContext } from "../extensions/workbench-verification.mjs";

test("工作台门禁允许阻断修复后的第三次复核，执行失败两次后引导自检收尾", async t => {
  const root = realpathSync(mkdtempSync(join(tmpdir(), "review-gates-")));
  const pkg = join(root, "work", "task");
  mkdirSync(pkg, { recursive: true });
  writeFileSync(join(pkg, "任务结果.json"), '{"behavior_revision":1}');
  const server = createServer((req, res) => {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify(req.url.endsWith("/review/context") ? { work_item_id: "item" } : { valid: true }));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const env = {
    GALI_WORKBENCH: "1", GALI_WORK_ITEM_ID: "item", GALI_WORK_MODE: "change",
    GALI_PROJECT_ROOT: root, GALI_WORK_PACKAGE: pkg, GALI_WORKFLOW_STATE_DIR: join(root, "state"),
    GALI_WORKBENCH_API: `http://127.0.0.1:${server.address().port}`,
    GALI_CONTRACT_PATH: fileURLToPath(new URL("../contracts/workbench-contract.json", import.meta.url)),
  };
  const previous = Object.fromEntries(Object.keys(env).map(key => [key, process.env[key]]));
  Object.assign(process.env, env);
  t.after(() => {
    for (const [key, value] of Object.entries(previous)) {
      if (value === undefined) delete process.env[key]; else process.env[key] = value;
    }
    server.closeAllConnections();
    server.close();
    rmSync(root, { recursive: true, force: true });
  });
  const loaderPath = join(dirname(process.execPath), "../lib/node_modules/@earendil-works/pi-coding-agent/dist/core/extensions/loader.js");
  const { loadExtensions, createExtensionRuntime } = await import(pathToFileURL(loaderPath));
  const runtime = createExtensionRuntime();
  const appended = [];
  runtime.appendEntry = (key, value) => appended.push([key, value]);
  const gatePath = fileURLToPath(new URL("../extensions/workbench-gate.ts", import.meta.url));
  const { extensions, errors } = await loadExtensions([gatePath], root, undefined, runtime);
  assert.deepEqual(errors, []);
  let branch = [];
  const ctx = { cwd: root, hasUI: false, ui: { setStatus() {} }, sessionManager: { getBranch: () => branch } };
  const restore = async statuses => {
    branch = statuses.map((status, i) => ({ type: "custom", customType: "gali-reviewer-run/v1",
      data: { id: String(i), scope: "WB-item:r1", revision: 1, status, createdAt: new Date().toISOString() } }));
  };
  const check = async task => {
    const event = { type: "tool_call", toolName: "subagent", toolCallId: "third", input: { agent: "reviewer", task } };
    for (const handler of extensions[0].handlers.get("tool_call")) {
      const result = await handler(event, ctx);
      if (result?.block) return result;
    }
  };
  await restore(["completed", "completed"]);
  assert.equal((await check("再做一次完整复核")).block, true);
  assert.equal(await check("阻断问题已修复，仅复核修复点"), undefined);
  assert.equal(appended.at(-1)[1].status, "started");
  assert.equal(appended.at(-1)[1].retry, true);
  await restore(["failed", "timeout"]);
  const stopped = await check("恢复复核");
  assert.equal(stopped.block, true);
  assert.match(stopped.reason, /主 Agent 完成 Standards \/ Spec 自检/);
  assert.match(stopped.reason, /无需请求用户追加次数/);
});

test("Reviewer 经 HTTP 取得用户记录，单次/并行/链式均注入，读取失败时不带错误上下文启动", async t => {
  const requests = [];
  let unavailable = false;
  const server = createServer((req, res) => {
    requests.push(req.url);
    res.writeHead(unavailable ? 503 : 200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ work_item_id: "item", description: "原单联系人应显示", current_feedback: "刷新后仍为空",
      behavior_revision: 4, failure_evidence: [{ observed: "旧保存路径失败", source: "evidence/before.json" }],
      implementation: { change_summary: "改动摘要待核对", runtime: { status: "pending", evidence: "真实链路未验证" } } }));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => { server.closeAllConnections(); server.close(); });
  const baseUrl = `http://127.0.0.1:${server.address().port}`;
  const scout = { agent: "code-scout", task: "定位入口" };
  const direct = { agent: "reviewer", task: "我已补了测试，请复核" };
  const parallel = { tasks: [scout, { ...direct }] };
  const chained = { chain: [{ ...direct }] };
  for (const input of [direct, parallel, chained]) {
    assert.equal(await addVerificationReviewContext("subagent", input, baseUrl, "item"), undefined);
    const review = input.agent ? input : (input.tasks || input.chain).find(row => row.agent === "reviewer");
    assert(review.task.indexOf("原单联系人应显示") < review.task.indexOf("我已补了测试"));
    assert(review.task.includes("刷新后仍为空"));
    assert(review.task.indexOf("旧保存路径失败") < review.task.indexOf("改动摘要待核对"));
    assert(review.task.indexOf("改动摘要待核对") < review.task.indexOf("我已补了测试"));
    assert(review.task.includes('"behavior_revision":4'));
    assert(review.task.includes("真实链路未验证"));
    assert(!review.task.includes("连接探针最多 5 秒"));
  }
  assert.deepEqual(scout, { agent: "code-scout", task: "定位入口" });
  assert.deepEqual(requests, Array(3).fill("/api/workbench/items/item/review/context"));
  await addVerificationReviewContext("subagent", scout, baseUrl, "item");
  assert.equal(requests.length, 3);
  unavailable = true;
  const blocked = { agent: "reviewer", task: "保留原任务" };
  assert.equal((await addVerificationReviewContext("subagent", blocked, baseUrl, "item")).block, true);
  assert.equal(blocked.task, "保留原任务");
});

test("局部检查通过时，详情仍显示业务待验、Mock 边界及原失败来源，并转义证据内容", () => {
  const context = vm.createContext({
    document: { querySelector: () => ({ addEventListener() {} }), querySelectorAll: () => [], addEventListener() {} },
    fetch: () => new Promise(() => {}), setInterval() {},
  });
  vm.runInContext(readFileSync(new URL("../static/workbench.js", import.meta.url), "utf8"), context);
  context.result = {
    requirements: [], issues: [],
    runtime: { status: "pending", evidence: "真实刷新尚未执行" },
    acceptance: [{ id: "code", status: "passed", evidence: "单元测试通过，Mock 未覆盖加载时序" }],
    failure_evidence: [{ symptom: "联系人为空", observed: "刷新后仍为空", source: "evidence/before.json", decision: "<script>继续取证</script>" }],
    report: { verification: "局部测试通过，原失败复验待执行", todo: "使用原单据刷新验证" },
  };
  const html = vm.runInContext("taskResultHtml(result)", context);
  assert(html.includes("Mock 未覆盖加载时序"));
  assert(html.includes("真实接口 / 业务验证：待验证"));
  assert(html.includes("原失败复验待执行"));
  assert(html.includes("evidence/before.json"));
  assert(html.includes("使用原单据刷新验证"));
  assert(!html.includes("<script>"));
  delete context.result.report;
  assert(vm.runInContext("taskResultHtml(result)", context).includes("原失败复验结果与验证范围尚未概括"));
});

test("完成报告突出改动与可读成果，旧版验证移出主体且只展示一个折叠验证区", () => {
  const context = vm.createContext({
    document: { querySelector: () => ({ addEventListener() {} }), querySelectorAll: () => [], addEventListener() {} },
    fetch: () => new Promise(() => {}), setInterval() {},
  });
  vm.runInContext(readFileSync(new URL("../static/workbench.js", import.meta.url), "utf8"), context);
  context.item = {
    id: "task-1",
    result_summary: "**改动：** 完成来源梳理\n\n**验证：** 已核对SQL，Standards：通过；Spec：通过\n\n**证据：** [原始记录](evidence/)",
    deliverables: [{ title: "单损耗数据来源说明", path: "evidence/单损耗 来源说明.md" }],
    task_result: {
      requirements: [{ status: "covered", change: "表头合并手册与账册，单损耗按 head_id 读取独立明细" }],
      runtime: { status: "passed", evidence: "runtime: 只读查询，表头1条、明细0条" },
      report: { change: "已梳理表头与明细来源", verification: "只读查询通过", todo: "" },
      issues: [], acceptance: [],
    },
  };
  const primary = vm.runInContext("completionReportHtml(item)", context);
  assert(primary.includes("表头合并手册与账册"));
  assert(primary.includes("单损耗数据来源说明"));
  assert(primary.includes("/api/workbench/items/task-1/files?path=evidence%2F"));
  assert(!primary.includes("Standards") && !primary.includes("只读查询通过") && !primary.includes("已核对SQL"));
  const verification = vm.runInContext("taskResultHtml(item.task_result)", context);
  assert(verification.includes("<details><summary>验证结论与覆盖范围</summary>"));
  assert(verification.includes("表头1条、明细0条"));
  const legacy = vm.runInContext("reportHtml(item.result_summary, item.id)", context);
  assert(legacy.includes("完成来源梳理") && !legacy.includes("已核对SQL"));
  context.item.task_result.runtime.status = "failed";
  assert(vm.runInContext("completionReportHtml(item)", context).includes("业务验证失败"));
  assert(vm.runInContext('inlineMarkdown("[说明](evidence/readme.md)", "task-1")', context).includes('<a href="/api/'));
  assert(!vm.runInContext('inlineMarkdown("[危险](javascript:alert)", "task-1")', context).includes("<a"));
});

test("浮云变更按轮展示，最新轮在前，旧轮修改内容保留并转义", () => {
  const context = vm.createContext({
    document: { querySelector: () => ({ addEventListener() {} }), querySelectorAll: () => [], addEventListener() {} },
    fetch: () => new Promise(() => {}), setInterval() {},
  });
  vm.runInContext(readFileSync(new URL("../static/workbench.js", import.meta.url), "utf8"), context);
  const change = { name: "来源表单", target: "form:1", code: "sourceForm", status: "已变更", properties: [], evidence: [] };
  context.item = { fuyun_change_rounds: [
    { round: 3, changes: [] },
    { round: 2, changes: [{ ...change, description: "异步加载后回填", code_after: "<script>fixed</script>" }] },
    { round: 1, changes: [{ ...change, description: "初次补齐配置", code_after: "first" }] },
  ] };
  const html = vm.runInContext("platformChangesHtml(item)", context);
  assert(html.indexOf("第 3 轮改动") < html.indexOf("第 2 轮改动"));
  assert(html.indexOf("第 2 轮改动") < html.indexOf("第 1 轮改动"));
  assert(html.includes("本轮未记录新增浮云变更"));
  assert(html.includes("异步加载后回填") && html.includes("初次补齐配置"));
  assert(html.includes("&lt;script&gt;fixed&lt;/script&gt;") && !html.includes("<script>"));
  context.item = { fuyun_change_rounds: [{ round: 1, changes: [], summary: "旧版报告的列表修改" }] };
  assert(vm.runInContext("platformChangesHtml(item)", context).includes("旧版报告的列表修改"));
  context.item = { fuyun_change_rounds: [{ round: 1, changes: [{ ...change, code_after: "旧摘要片段",
    snapshot_diffs: [{ instance: "test.invalid", lines: ["-before", "+<script>after</script>"], truncated: false }] }] }] };
  const snapshotHtml = vm.runInContext("platformChangesHtml(item)", context);
  assert(snapshotHtml.includes("配置快照差异") && snapshotHtml.includes("snapshot-removed") && snapshotHtml.includes("snapshot-added"));
  assert.match(snapshotHtml, /<details class="platform-code-change"[^>]*data-snapshot-key="[^"]+"[^>]* open>/);
  assert(snapshotHtml.includes("+&lt;script&gt;after&lt;/script&gt;") && !snapshotHtml.includes("旧摘要片段"));
});

test("快照差异默认展开，耗时刷新不触发详情重建", () => {
  const source = readFileSync(new URL("../static/workbench.js", import.meta.url), "utf8");
  const detailSignature = source.slice(source.indexOf("const detailSignature"), source.indexOf("if (quiet && detailSignature", source.indexOf("const detailSignature")));
  assert(!detailSignature.includes("item.timing"));
  assert(source.includes('const timing = $("#taskTiming");'));
  const context = vm.createContext({
    document: { querySelector: () => ({ addEventListener() {} }), querySelectorAll: () => [], addEventListener() {} },
    fetch: () => new Promise(() => {}), setInterval() {},
  });
  vm.runInContext(source, context);
  const html = vm.runInContext(`platformSnapshotHtml({ instance: "review", lines: ["-old", "+new"] }, [3, "form:1", 0, 0])`, context);
  assert.match(html, /<details class="platform-code-change"[^>]* open>/);
  assert.match(html, /data-snapshot-key=/);
});

test("打开任务时知识查询轨迹默认折叠，后台刷新保留手动展开", async () => {
  const classList = { add() {}, remove() {} };
  const sheet = { classList, scrollTop: 0, setAttribute() {} };
  const detail = { innerHTML: "", querySelectorAll: () => [], addEventListener() {} };
  const knowledge = { open: false };
  const nodes = { taskSheet: sheet, taskDetail: detail, sheetBackdrop: { classList }, taskKnowledge: knowledge };
  const item = { id: "task-1", mode: "change", status: "review", knowledge_usage: { metrics: { main_query_count: 1 } } };
  const context = vm.createContext({
    document: { querySelector: selector => nodes[selector.slice(1)] || { addEventListener() {} }, querySelectorAll: () => [], addEventListener() {} },
    fetch: url => url === "/api/workbench/items/task-1" ? Promise.resolve({ ok: true, json: async () => item }) : new Promise(() => {}),
    setInterval() {},
  });
  vm.runInContext(readFileSync(new URL("../static/workbench.js", import.meta.url), "utf8"), context);
  await vm.runInContext('openItem("task-1")', context);
  assert.match(detail.innerHTML, /<details id="taskKnowledge"><summary>知识查询轨迹<\/summary>/);
  assert.match(detail.innerHTML, /主代理查询 1 次/);

  knowledge.open = true;
  item.knowledge_usage.metrics.main_query_count = 2;
  await vm.runInContext('openItem("task-1", true)', context);
  assert.match(detail.innerHTML, /<details id="taskKnowledge" open><summary>知识查询轨迹<\/summary>/);
  assert.match(detail.innerHTML, /主代理查询 2 次/);

  await vm.runInContext('openItem("task-1")', context);
  assert.match(detail.innerHTML, /<details id="taskKnowledge"><summary>知识查询轨迹<\/summary>/);
});
