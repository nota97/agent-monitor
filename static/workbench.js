const columns = [
  { key: "queued", label: "待执行", color: "#8e8e93" },
  { key: "running", label: "执行中", color: "#007aff" },
  { key: "blocked", label: "需要处理", color: "#ff9f0a" },
  { key: "review", label: "待复核", color: "#30b46e" },
  { key: "done", label: "已完成", color: "#5e5ce6" },
];

const projectOrderStorageKey = "workbench-project-order";
const state = {
  snapshot: { projects: [], items: [], counts: {} },
  projectId: null,
  view: "all",
  currentItemId: null,
  boardSignature: null,
  boardRendered: false,
  expandedColumns: new Set(),
  detailSignature: null,
  conversation: null,
};
let toastTimer;
let reviewImages = [];
let draggedProjectId = null;

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];

function escapeHtml(value = "") {
  return String(value).replace(/[&<>"]/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[char]);
}

function inlineMarkdown(value, itemId) {
  const format = (text) => escapeHtml(text)
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/__([^_]+)__/g, "<strong>$1</strong>");
  return String(value).split(/(\[[^\]\n]+\]\([^\s)]+\))/g).map(part => {
    const link = part.match(/^\[([^\]]+)\]\(([^)]+)\)$/);
    if (!link) return format(part);
    const [, label, path] = link;
    let href = /^https?:\/\//i.test(path) ? path : "";
    if (itemId && !/^[\/\\]|[:\\]/.test(path) && !path.split("/").includes("..") && !path.endsWith("/")) {
      let localPath = path;
      try { localPath = decodeURIComponent(path); } catch { /* 保留文件名中的字面百分号。 */ }
      href = `/api/workbench/items/${encodeURIComponent(itemId)}/files?path=${encodeURIComponent(localPath)}`;
    }
    return href ? `<a href="${escapeHtml(href)}" target="_blank" rel="noopener noreferrer">${format(label)}</a>` : format(part);
  }).join("");
}
function reportMarkdown(text, itemId) {
  const lines = String(text || "").replace(/\r/g, "").split("\n"); const output = []; let paragraph = []; let list = null; let code = null;
  const flushParagraph = () => { if (paragraph.length) output.push(`<p>${paragraph.map(line => inlineMarkdown(line, itemId)).join("<br>")}</p>`); paragraph = []; };
  const flushList = () => { if (!list) return; output.push(`<${list.type}>${list.items.map((item) => `<li>${inlineMarkdown(item, itemId)}</li>`).join("")}</${list.type}>`); list = null; };
  for (const line of lines) {
    if (/^\s*```/.test(line)) { flushParagraph(); flushList(); if (code) { output.push(`<pre><code>${escapeHtml(code.join("\n"))}</code></pre>`); code = null; } else code = []; continue; }
    if (code) { code.push(line); continue; }
    if (/^<!-- workbench:/.test(line.trim())) continue;
    const summary = line.trim().match(/^<summary>(.*?)<\/summary>$/);
    if (line.trim() === "<details>" || line.trim() === "</details>" || summary) {
      flushParagraph(); flushList(); output.push(summary ? `<summary>${inlineMarkdown(summary[1], itemId)}</summary>` : line.trim()); continue;
    }
    const heading = line.match(/^\s{0,3}(#{1,4})\s+(.+?)\s*#*\s*$/); const bullet = line.match(/^\s*[-*+]\s+(.+)$/); const ordered = line.match(/^\s*\d+[.)]\s+(.+)$/);
    if (!line.trim()) { flushParagraph(); flushList(); continue; }
    if (heading) { flushParagraph(); flushList(); const level = Math.min(heading[1].length + 1, 5); output.push(`<h${level}>${inlineMarkdown(heading[2], itemId)}</h${level}>`); continue; }
    if (bullet || ordered) { flushParagraph(); const type = bullet ? "ul" : "ol"; if (!list || list.type !== type) { flushList(); list = { type, items: [] }; } list.items.push((bullet || ordered)[1]); continue; }
    flushList(); paragraph.push(line);
  }
  flushParagraph(); flushList(); if (code) output.push(`<pre><code>${escapeHtml(code.join("\n"))}</code></pre>`); return output.join("");
}
function reportParts(text) {
  const lines = String(text || "").replace(/\r/g, "").split("\n");
  const sectionHeading = /^\s*(#{1,6})\s+(.+?)\s*#*\s*$/;
  const secondaryHeading = /(验收矩阵|验证记录|验证结果|验证结论|待人工验证|^验证$|^证据$)/;
  const kept = []; const secondary = []; let target = kept;
  for (let index = 0; index < lines.length; index++) {
    const line = lines[index];
    if (line.trim() === "<details>" && /<summary>验证结论/.test(lines[index + 1] || "")) { target = secondary; index++; continue; }
    if (line.trim() === "</details>" && target === secondary) { target = kept; continue; }
    const match = line.match(sectionHeading) || line.match(/^\s*\*\*([^*：:]+)[：:]?\*\*/);
    if (match) {
      const title = (match[2] || match[1]).replace(/[：:]$/, "").trim();
      if (/浮云平台变更|平台变更|本轮追加的平台变更/.test(title)) { target = null; continue; }
      target = secondaryHeading.test(title) ? secondary : kept;
    }
    if (target) target.push(line);
  }
  return { primary: kept.join("\n").trim(), secondary: secondary.join("\n").trim() };
}
function reportHtml(text, itemId) {
  const parts = reportParts(text);
  return `<div class="report-markdown">${reportMarkdown(parts.primary, itemId)}</div>`;
}
function reportSecondaryHtml(text, itemId) {
  const secondary = reportParts(text).secondary;
  return secondary ? `<section class="detail-section"><details><summary>验证结论与覆盖范围</summary><div class="summary-box report-markdown">${reportMarkdown(secondary, itemId)}</div></details></section>` : "";
}

function completionReportHtml(item) {
  const result = item.task_result;
  let body = reportHtml(item.result_summary, item.id);
  if (result && !result.issues?.length) {
    const summary = result.report?.change || "";
    const changes = [...new Set(result.requirements.filter(row => row.status !== "n/a").map(row => row.change?.trim()).filter(Boolean))];
    body = `<div class="report-markdown">${summary ? `<p>${inlineMarkdown(summary, item.id)}</p>` : ""}${changes.filter(change => change !== summary).length ? `<ul>${changes.filter(change => change !== summary).map(change => `<li>${inlineMarkdown(change, item.id)}</li>`).join("")}</ul>` : ""}${!summary && !changes.length ? reportHtml(item.result_summary, item.id) : ""}</div>`;
    if (result.report?.todo) body += `<p><strong>待办：</strong>${inlineMarkdown(result.report.todo, item.id)}</p>`;
  }
  const artifacts = item.deliverables || [];
  if (artifacts.length) body += `<div class="report-deliverables"><strong>成果文件</strong><ul>${artifacts.map(row => `<li><a href="/api/workbench/items/${encodeURIComponent(item.id)}/files?path=${encodeURIComponent(row.path)}" target="_blank" rel="noopener noreferrer">${escapeHtml(row.title)}</a></li>`).join("")}</ul></div>`;
  const alerts = [...(result?.issues || []), ...(result?.runtime?.status === "failed" ? ["业务验证失败，需处理后再确认。"] : [])];
  if (alerts.length) body += `<p class="knowledge-warning">${escapeHtml(alerts.join("；"))}</p>`;
  return `<section class="detail-section"><h3>Agent 完成报告</h3><div class="summary-box">${body}</div></section>`;
}

function renderReviewImages() {
  const preview = $("#reviewImagePreview");
  if (!preview) return;
  preview.innerHTML = reviewImages.map((image, index) => `<div class="review-image-preview"><img src="${image.url}" alt="${escapeHtml(image.file.name)}"><button type="button" data-review-image-remove="${index}" aria-label="移除图片">×</button></div>`).join("");
}

function addReviewImages(files) {
  const images = [...files].filter((file) => file.type.startsWith("image/"));
  if (!images.length) return showToast("请粘贴或选择图片文件", true);
  const accepted = images.filter((file) => file.size <= 4 * 1024 * 1024).slice(0, 5 - reviewImages.length);
  if (accepted.length !== images.length) showToast("最多 5 张图片，且单张不能超过 4 MB", true);
  reviewImages.push(...accepted.map((file) => ({ file, url: URL.createObjectURL(file) })));
  renderReviewImages();
}

function reviewImagePayloads() {
  return Promise.all(reviewImages.map(({ file }) => new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve({ filename: file.name, data_url: reader.result });
    reader.onerror = () => reject(new Error("读取复核图片失败"));
    reader.readAsDataURL(file);
  })));
}

async function request(url, options = {}) {
  const response = await fetch(url, {
    ...options,
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(formatRequestError(data.detail) || `请求失败 (${response.status})`);
  return data;
}

function formatRequestError(detail) {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail.map((item) => {
      if (typeof item === "string") return item;
      const location = Array.isArray(item?.loc) ? `（${item.loc.join(".")}）` : "";
      return `${item?.msg || item?.message || JSON.stringify(item)}${location}`;
    }).join("；");
  }
  if (detail && typeof detail === "object") return detail.message || detail.msg || JSON.stringify(detail);
  return "";
}

async function refresh({ quiet = false } = {}) {
  try {
    state.snapshot = await request("/api/workbench");
    render();
    const editingDetail = $("#taskSheet")?.contains(document.activeElement)
      && document.activeElement.matches("input, textarea, select");
    if (state.currentItemId && !editingDetail) await openItem(state.currentItemId, true);
    else if (editingDetail && state.conversation?.itemId === state.currentItemId) {
      await refreshConversation(state.currentItemId);
    }
  } catch (error) {
    if (!quiet) showToast(error.message, true);
  }
}

function filteredItems() {
  return state.snapshot.items.filter((item) => {
    if (state.projectId && item.project_id !== state.projectId) return false;
    if (state.view !== "all" && item.board_status !== state.view) return false;
    return true;
  });
}

function render() {
  const { projects, counts } = state.snapshot;
  $("#emptyState").classList.toggle("hidden", projects.length > 0);
  $("#board").classList.toggle("hidden", projects.length === 0);
  $("#metricRunning").textContent = counts.running || 0;
  $("#metricBlocked").textContent = counts.blocked || 0;
  $("#metricReview").textContent = counts.review || 0;
  $("#blockedBadge").textContent = counts.blocked || 0;
  $("#reviewBadge").textContent = counts.review || 0;
  renderSelectedProject();
  renderProjects();
  renderProjectSelect();
  renderBoard();
}

function renderSelectedProject() {
  const project = state.snapshot.projects.find((item) => item.id === state.projectId);
  $("#selectedProjectName").textContent = project?.name || "所有项目";
  $("#selectedProjectDot").style.background = project?.color || "#636366";
}

function renderProjects() {
  const items = state.snapshot.items;
  const allActive = state.projectId === null;
  const all = `<button class="project-item ${allActive ? "active" : ""}" data-project="all"><span class="project-dot" style="background:#636366"></span>所有项目<small>${items.length}</small></button>`;
  $("#projectList").innerHTML = all + orderedProjects().map((project) => {
    const count = items.filter((item) => item.project_id === project.id).length;
    return `<button class="project-item ${state.projectId === project.id ? "active" : ""}" data-project="${project.id}" draggable="true"><span class="project-dot" style="background:${escapeHtml(project.color)}"></span>${escapeHtml(project.name)}<small>${count}</small></button>`;
  }).join("");
}

function orderedProjects() {
  const savedOrder = JSON.parse(localStorage.getItem(projectOrderStorageKey) || "[]");
  const positions = new Map(savedOrder.map((id, index) => [Number(id), index]));
  return [...state.snapshot.projects].sort((left, right) => {
    const leftPosition = positions.get(left.id) ?? Number.MAX_SAFE_INTEGER;
    const rightPosition = positions.get(right.id) ?? Number.MAX_SAFE_INTEGER;
    return leftPosition - rightPosition || left.name.localeCompare(right.name, "zh-CN");
  });
}

function clearProjectDragState() {
  draggedProjectId = null;
  $$(".project-item").forEach((item) => item.classList.remove("dragging", "drag-before", "drag-after"));
}

function renderProjectSelect() {
  const select = $("#taskProject");
  const selectedProject = state.snapshot.projects.find((project) => project.id === state.projectId);
  const selectedProjectInput = $("#selectedTaskProject");
  const current = select.value;
  select.innerHTML = state.snapshot.projects.map((project) => `<option value="${project.id}">${escapeHtml(project.name)}</option>`).join("");
  if (selectedProject) {
    select.value = String(selectedProject.id);
    selectedProjectInput.value = selectedProject.name;
    selectedProjectInput.classList.remove("hidden");
    select.classList.add("hidden");
    return;
  }
  if (current && [...select.options].some((option) => option.value === current)) select.value = current;
  selectedProjectInput.classList.add("hidden");
  select.classList.remove("hidden");
}

function renderBoard() {
  const items = filteredItems();
  const signature = JSON.stringify({
    projectId: state.projectId,
    view: state.view,
    items: items.map((item) => [
      item.id,
      item.board_status,
      item.priority,
      item.module_key,
      item.mode,
      item.executor,
      item.updated_at,
      item.project_name,
      item.title,
      item.description,
      item.session_id,
      item.result_summary,
      item.error,
    ]),
    expandedColumns: [...state.expandedColumns],
  });
  if (signature === state.boardSignature) return;

  const board = $("#board");
  const animate = !state.boardRendered;
  board.classList.toggle("animate-cards", animate);
  board.innerHTML = columns.map((column) => {
    const cards = items.filter((item) => item.board_status === column.key);
    const expanded = state.expandedColumns.has(column.key);
    const visibleCards = expanded ? cards : cards.slice(0, 3);
    const toggle = cards.length > 3
      ? `<button class="column-toggle" data-column-toggle="${column.key}">${expanded ? "收起任务" : `展开其余 ${cards.length - 3} 项`}</button>`
      : "";
    return `<section class="board-column${expanded ? " expanded" : ""}" style="--column-color:${column.color}">
      <header class="column-head"><span></span><h2>${column.label}</h2><em>${cards.length}</em></header>
      <div class="card-stack">${cards.length ? visibleCards.map(taskCard).join("") : '<div class="empty-column">暂无任务</div>'}</div>${toggle}
    </section>`;
  }).join("");
  state.boardSignature = signature;
  state.boardRendered = true;
  if (animate) setTimeout(() => board.classList.remove("animate-cards"), 500);
}

function taskCard(item, index) {
  const source = item.external_id ? `Redmine #${item.external_id}` : "本地任务";
  const sourceClass = item.external_id ? "" : "local";
  const executor = item.executor || "pi";
  const live = item.status === "running" ? '<span class="live-dot"></span>' : "";
  const description = item.error || item.description || item.result_summary || "等待 Agent 处理";
  const sessionId = item.session_id || "待分配";
  const reportRefresh = executor === "pi" && ["review", "done"].includes(item.status) && item.session_id
    ? `<button type="button" class="card-refresh" data-report-refresh="${item.id}" aria-label="刷新 Agent 报告" title="刷新 Agent 报告"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 11a8 8 0 1 1-2.34-5.66L20 8"/><path d="M20 3v5h-5"/></svg></button>`
    : "";
  return `<article class="task-card" data-item="${item.id}" style="--order:${index || 0}">
    <div class="task-meta">
      <span class="source-pill ${sourceClass}">${source}</span>
      <span class="source-pill local">${escapeHtml(item.mode_label || item.mode)}</span>
      <span class="source-pill local" data-executor="${escapeHtml(executor)}">${escapeHtml(item.executor_label || item.executor || "Pi")}</span>
      <i class="priority-mark ${item.priority >= 80 ? "high" : ""}"></i>
    </div>
    <h3>${escapeHtml(item.title)}</h3><p>${escapeHtml(description)}</p>
    <div class="card-session"><span>session</span><code title="${escapeHtml(sessionId)}">${escapeHtml(sessionId)}</code></div>
    <footer class="card-foot">${live}<b>${escapeHtml(item.project_name)}</b><time>${relativeTime(item.updated_at)}</time>${reportRefresh}</footer>
  </article>`;
}

function relativeTime(value) {
  const seconds = Math.max(0, (Date.now() - new Date(value).getTime()) / 1000);
  if (seconds < 60) return "刚刚";
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟前`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)} 小时前`;
  return `${Math.floor(seconds / 86400)} 天前`;
}

async function openItem(itemId, quiet = false) {
  try {
    const item = await request(`/api/workbench/items/${itemId}`);
    const detailSignature = JSON.stringify([
      item.id,
      item.status,
      item.mode,
      item.executor,
      item.module_key,
      item.work_package_path,
      item.session_id,
      item.updated_at,
      item.error,
      item.result_summary,
      item.acceptance_matrix,
      item.task_result,
      item.fuyun_change_rounds,
      item.deliverables,
      item.knowledge_usage,
      item.blocker?.id,
      item.review?.id,
      item.events?.[0]?.id,
    ]);
    if (quiet && detailSignature === state.detailSignature) {
      if (item.mode === "conversation") await refreshConversation(itemId);
      else {
        const timing = $("#taskTiming");
        if (timing) timing.innerHTML = timingHtml(item.timing);
      }
      return;
    }
    const sheet = $("#taskSheet");
    const scrollTop = quiet ? sheet.scrollTop : 0;
    const knowledgeOpen = quiet && state.currentItemId === itemId && $("#taskKnowledge")?.open;
    state.currentItemId = itemId;
    state.detailSignature = detailSignature;
    const draft = state.conversation?.itemId === itemId ? $("#conversationInput")?.value : "";
    const detail = $("#taskDetail");
    const snapshotState = new Map();
    if (quiet) {
      detail.querySelectorAll("[data-snapshot-key]").forEach((block) => {
        const pre = block.querySelector(".platform-snapshot");
        snapshotState.set(block.dataset.snapshotKey, {
          open: block.open,
          scrollTop: pre?.scrollTop || 0,
          scrollLeft: pre?.scrollLeft || 0,
        });
      });
    }
    detail.innerHTML = detailHtml(item, knowledgeOpen);
    snapshotState.forEach((previous, key) => {
      const block = [...detail.querySelectorAll("[data-snapshot-key]")]
        .find((candidate) => candidate.dataset.snapshotKey === key);
      if (!block) return;
      block.open = previous.open;
      const pre = block.querySelector(".platform-snapshot");
      if (pre) {
        pre.scrollTop = previous.scrollTop;
        pre.scrollLeft = previous.scrollLeft;
      }
    });
    if (item.mode === "conversation") {
      if (state.conversation?.itemId !== itemId) {
        state.conversation = { itemId, latest: [], older: [], cursor: null, loadedOlder: false, inFlight: false };
      }
      const input = $("#conversationInput");
      if (input && draft) input.value = draft;
      renderConversation();
    } else {
      state.conversation = null;
    }
    sheet.classList.add("open");
    sheet.setAttribute("aria-hidden", "false");
    sheet.scrollTop = scrollTop;
    $("#sheetBackdrop").classList.remove("hidden");
    if (item.mode === "conversation") await refreshConversation(itemId);
  } catch (error) {
    if (!quiet) showToast(error.message, true);
  }
}

function platformChangesHtml(item) {
  const rounds = item.fuyun_change_rounds?.length ? item.fuyun_change_rounds
    : [{ round: null, changes: item.fuyun_changes || [], summary: item.fuyun_change_summary }];
  if (!rounds.some(group => group.changes.length || group.summary)) return "";
  return `<section class="detail-section"><h3>浮云平台变更</h3>${rounds.map(group => `<div class="platform-change-round">
    <h4>${group.round ? `第 ${escapeHtml(group.round)} 轮改动` : "历史变更（轮次未记录）"}${group.changes.length ? `<small>${group.changes.length} 项</small>` : ""}</h4>
    ${group.changes.length ? `<div class="platform-changes">${group.changes.map((change, index) => platformChangeHtml(change, group.round, index)).join("")}</div>`
      : `<div class="summary-box">${escapeHtml(group.summary || "本轮未记录新增浮云变更。")}</div>`}
  </div>`).join("")}</section>`;
}

function platformChangeHtml(change, round, changeIndex) {
  const snapshots = change.snapshot_diffs || [];
  return `<article class="platform-change">
    <div class="platform-change-head"><strong>${escapeHtml(change.name)}</strong><span>${escapeHtml(change.status)}</span></div>
    <p>平台编码：<code>${escapeHtml(change.code || "未记录")}</code></p>
    ${change.description || !snapshots.length ? `<p>本轮改动：${escapeHtml(change.description || change.properties.find(property => property.label === "本轮改动")?.value || "未单独记录，展开查看详情")}</p>` : ""}
    ${change.code_path ? `<p>修改位置：<code>${escapeHtml(change.code_path)}</code></p>` : ""}
    ${snapshots.length ? snapshots.map((snapshot, index) => platformSnapshotHtml(snapshot, [round, change.target, changeIndex, index])).join("") : change.code_before || change.code_after ? `<div class="platform-code-change"><p>修改前</p><pre><code>${escapeHtml(change.code_before || "（空）")}</code></pre><p>修改后</p><pre><code>${escapeHtml(change.code_after || "（空）")}</code></pre></div>` : ""}
    <details><summary>查看详情</summary>
    <div class="platform-change-target">${escapeHtml(change.target)}</div>
    ${change.properties.length ? `<dl>${change.properties.map(property => `<dt>${escapeHtml(property.label)}</dt><dd>${escapeHtml(property.value)}</dd>`).join("")}</dl>` : ""}
    ${change.version ? `<p class="platform-change-version">版本：${escapeHtml(change.version)}</p>` : ""}
    ${change.version_basis ? `<p class="platform-change-version">${escapeHtml(change.version_basis)}</p>` : ""}
    ${change.evidence.length ? `<p>证据（${change.evidence.length} 份）</p><ul>${change.evidence.map(path => `<li>${escapeHtml(path)}</li>`).join("")}</ul>` : ""}
    </details>
  </article>`;
}

function platformSnapshotHtml(snapshot, key) {
  const label = `配置快照差异 · ${snapshot.instance}`;
  if (!snapshot.lines.length) return `<p>快照无配置差异 · ${escapeHtml(snapshot.instance)}</p>`;
  const lines = snapshot.lines.map(line => {
    const kind = line.startsWith("+") ? "added" : line.startsWith("-") ? "removed" : "context";
    return `<span class="snapshot-${kind}">${escapeHtml(line)}</span>`;
  });
  return `<details class="platform-code-change" data-snapshot-key="${escapeHtml(JSON.stringify(key))}" open><summary>${escapeHtml(label)}</summary>
    <pre class="platform-snapshot"><code>${lines.join("\n")}</code></pre>${snapshot.truncated ? "<p>差异预览已截断</p>" : ""}</details>`;
}

function conversationDetailHtml(item) {
  const active = ["queued", "running"].includes(item.status);
  const approval = item.status === "review"
    ? `<button class="button secondary" type="button" data-conversation-complete="${escapeHtml(item.id)}" data-review-updated-at="${escapeHtml(item.updated_at)}">确认完成</button>`
    : "";
  return `<header class="detail-head">
    <div class="detail-head-copy"><small>${escapeHtml(item.executor_label)} · ${escapeHtml(item.project_name)}</small><h2>${escapeHtml(item.title)}</h2><p>${statusLabel(item.status)}</p></div>
    <button class="icon-button" data-sheet-close>×</button>
  </header>
  <section class="detail-section">
    <h3>对话</h3>
    ${item.session_id ? `<p class="conversation-session">Codex 会话 <code>${escapeHtml(item.session_id)}</code></p>` : ""}
    <div id="conversationHistory"></div>
    ${item.error ? `<p class="knowledge-warning" role="status">${escapeHtml(item.error)}</p>` : ""}
    ${active ? '<p class="conversation-session" role="status">当前轮次正在排队或执行。</p>' : `<form id="conversationForm" data-item-id="${escapeHtml(item.id)}">
      <label for="conversationInput">继续对话</label>
      <textarea id="conversationInput" rows="4" maxlength="20000" required></textarea>
      <div class="action-row"><button class="button primary" type="submit">发送</button>${approval}</div>
    </form>`}
  </section>
  ${moduleHtml(item)}`;
}

async function refreshConversation(itemId, older = false) {
  const conversation = state.conversation;
  if (conversation?.itemId !== itemId || conversation.inFlight || (older && !conversation.cursor)) return;
  conversation.inFlight = true;
  try {
    const cursor = older ? `?cursor=${encodeURIComponent(conversation.cursor)}` : "";
    const data = await request(`/api/workbench/items/${itemId}/conversation${cursor}`);
    if (state.conversation !== conversation || state.currentItemId !== itemId) return;
    if (older) {
      conversation.older.push(...data.turns);
      conversation.loadedOlder = true;
      conversation.cursor = data.next_cursor;
    } else {
      if (conversation.loadedOlder) conversation.older.unshift(...conversation.latest);
      conversation.latest = data.turns;
      if (!conversation.loadedOlder) conversation.cursor = data.next_cursor;
    }
    conversation.error = "";
  } catch (error) {
    conversation.error = error.message;
  } finally {
    conversation.inFlight = false;
    if (state.conversation === conversation && state.currentItemId === itemId) renderConversation();
  }
}

function renderConversation() {
  const container = $("#conversationHistory");
  const conversation = state.conversation;
  if (!container || !conversation) return;
  const turns = new Map();
  for (const turn of [...conversation.older].reverse()) turns.set(turn.id, turn);
  for (const turn of [...conversation.latest].reverse()) {
    turns.delete(turn.id);
    turns.set(turn.id, turn);
  }
  if (conversation.loadedOlder) {
    const latestIds = new Set(conversation.latest.map(turn => turn.id));
    conversation.older = [...turns.values()].reverse().filter(turn => !latestIds.has(turn.id));
  }
  const messages = [...turns.values()].flatMap(turn => turn.messages);
  const markup = `${conversation.cursor ? '<button type="button" class="runtime-button" data-conversation-older>加载更早消息</button>' : ""}
    ${conversation.error ? `<p class="knowledge-warning" role="status">${escapeHtml(conversation.error)}</p>` : ""}
    ${messages.map(message => `<article class="conversation-message">
      <strong>${message.role === "user" ? "你" : "Codex"}</strong>
      <div class="summary-box">${escapeHtml(message.text)}</div>
    </article>`).join("")}`;
  if (container.dataset.rendered === markup) return;
  container.innerHTML = markup;
  container.dataset.rendered = markup;
}

async function sendConversationMessage(form) {
  const itemId = form.dataset.itemId;
  const input = $("#conversationInput");
  const button = form.querySelector("button");
  button.disabled = true;
  try {
    await request(`/api/workbench/items/${itemId}/conversation`, {
      method: "POST", body: JSON.stringify({ message: input.value }),
    });
    input.value = "";
    await openItem(itemId, true);
    await refresh();
  } catch (error) {
    showToast(error.message, true);
    button.disabled = false;
  }
}

function detailHtml(item, knowledgeOpen = false) {
  if (item.mode === "conversation") return conversationDetailHtml(item);
  const source = item.external_id ? `REDMINE #${item.external_id}` : "LOCAL TASK";
  const events = (item.events || []).filter(event => !["model_response", "tool_finished"].includes(event.kind));
  const visibleEvents = events.slice(0, 8);
  const olderEvents = events.slice(8);
  return `<header class="detail-head">
    <div class="detail-head-copy"><small>${source} · ${escapeHtml(item.mode_label || item.mode)} · ${escapeHtml(item.executor_label || item.executor || "Pi")} · Reviewer ${item.reviewer_enabled === false ? "关闭" : "启用"} · ${escapeHtml(item.project_name)}</small><h2>${escapeHtml(item.title)}</h2><p>${statusLabel(item.status)}${item.task_result && item.task_result.runtime.status === "pending" ? " · 待开发环境业务验证（不阻塞）" : ""} · 更新于 ${relativeTime(item.updated_at)}</p></div>
    <button class="icon-button" data-sheet-close>×</button>
  </header>
  ${actionHtml(item)}
  ${item.result_summary || item.deliverables?.length ? completionReportHtml(item) : ""}
  ${platformChangesHtml(item)}
  <section class="detail-section"><h3>任务说明</h3><div class="detail-description">${renderDescription(item)}</div></section>
  ${item.supplemental_description ? `<section class="detail-section"><h3>用户补充说明</h3><div class="detail-description">${escapeHtml(item.supplemental_description)}</div></section>` : ""}
  ${item.work_package_path ? `<section class="detail-section"><h3>工作包</h3><div class="detail-description">${escapeHtml(item.work_package_path)}</div></section>` : ""}
  ${item.task_result ? taskResultHtml(item.task_result) : reportSecondaryHtml(item.result_summary, item.id)}
  ${acceptanceMatrixHtml(item.acceptance_matrix)}
  ${knowledgeUsageHtml(item.knowledge_usage, knowledgeOpen)}
  <section class="detail-section"><h3>执行记录</h3><div class="timeline">${visibleEvents.map(eventHtml).join("") || '<div class="timeline-item">等待调度</div>'}</div>${olderEvents.length ? `<details class="timeline-more"><summary>查看更早的 ${olderEvents.length} 条记录</summary><div class="timeline">${olderEvents.map(eventHtml).join("")}</div></details>` : ""}</section>
  ${sessionHtml(item)}
  ${moduleHtml(item)}
  <div id="taskTiming">${timingHtml(item.timing)}</div>`;
}

function timingHtml(timing) {
  if (!timing) return "";
  const duration = (seconds) => `${Math.floor(seconds / 60)}分${Math.floor(seconds % 60)}秒`;
  return `<section class="detail-section"><h3>执行耗时</h3><div class="detail-description">
    Agent 执行：${duration(timing.execution_seconds)} · 人工等待：${duration(timing.human_wait_seconds)}<br>
    其中模型响应：${duration(timing.model_seconds)}（${timing.model_turns}轮） · 代码探查：${duration(timing.code_scout_seconds)} · Reviewer：${duration(timing.reviewer_seconds)}<br>
    定向验证：${duration(timing.verification_seconds || 0)}（${timing.verification_calls || 0}次） · 交付文件生成：${duration(timing.delivery_generation_seconds)}<br>
    自动沉淀：${duration(timing.knowledge_capture_seconds)}<br>
    <small>执行时间已扣除人工阻塞；并行工具按时间区间合并。${timing.missing_runs.length ? "部分运行缺少细分计时记录。" : ""}${timing.delivery_generation_incomplete_runs?.length ? "部分历史运行缺少会话日志，交付文件生成耗时可能偏低。" : ""}</small>
  </div></section>`;
}

function taskResultHtml(result) {
  if (!result) return "";
  const statuses = { pending: "待补充", covered: "已覆盖", passed: "已验证", failed: "未通过", "n/a": "不适用" };
  const runtimeStatuses = { pending: "待验证（软约束）", passed: "已验证", failed: "未通过", "n/a": "不适用（软约束）" };
  const rows = result.requirements.map((row) => `<li><strong>${escapeHtml(row.id)} · ${escapeHtml(row.requirement)}</strong><br>${escapeHtml(statuses[row.status])} · ${escapeHtml(row.entry || "入口待定位")} → ${escapeHtml(row.target || "对象待定位")}<br>${escapeHtml(row.change)}<br>验证：${escapeHtml(statuses[row.verification])}${row.evidence ? ` · ${escapeHtml(row.evidence)}` : ""}</li>`).join("");
  const softWarnings = result.soft_warnings || [];
  const checks = result.acceptance || [];
  const scopes = [["code", "局部测试 / 静态检查"], ["platform", "配置回读"]].map(([id, label]) => {
    const check = checks.find(row => row.id === id);
    return `<p>${label}：${escapeHtml(check ? statuses[check.status] || check.status : "未记录")} · ${escapeHtml(check?.evidence || "覆盖范围未记录")}</p>`;
  }).join("");
  const failures = (result.failure_evidence || []).map(row => `<li>${escapeHtml(row.symptom)}<br>原观察：${escapeHtml(row.observed)}<br>来源：${escapeHtml(row.source)}<br>决策：${escapeHtml(row.decision)}</li>`).join("");
  return `<section class="detail-section"><details><summary>验证结论与覆盖范围</summary><div class="summary-box"><p>${escapeHtml(result.report?.verification || "原失败复验结果与验证范围尚未概括，不能据测试数量判断修复。")}</p>${scopes}<p>真实接口 / 业务验证：${escapeHtml(runtimeStatuses[result.runtime.status] || result.runtime.status)} · ${escapeHtml(result.runtime.evidence || "尚无业务执行证据")}</p>${result.report?.todo ? `<p>未验证范围 / 待办：${escapeHtml(result.report.todo)}</p>` : ""}${softWarnings.length ? `<p>软提醒：${escapeHtml(softWarnings.join("；"))}</p>` : ""}${result.issues.length ? `<p>${escapeHtml(result.issues.join("；"))}</p>` : ""}<details><summary>需求入口与失败证据</summary><ul>${rows}</ul>${failures ? `<p>原失败记录（修复后结果以对应验证证据为准）：</p><ul>${failures}</ul>` : "<p>未记录原失败复现证据。</p>"}</details></div></details></section>`;
}

function acceptanceMatrixHtml(matrix) {
  if (!Array.isArray(matrix) || !matrix.length) return "";
  const rows = matrix.map((row) => `<tr><td>${escapeHtml(row.layer || row.id)}</td><td>${row.required ? "任务相关" : "按实际改动"}</td><td>${escapeHtml(row.requirement || "")}</td><td>${escapeHtml(row.verification || "")}</td><td>${escapeHtml(row.status || "pending")}</td></tr>`).join("");
  return `<section class="detail-section"><details><summary>跨层验收矩阵</summary><div class="matrix-scroll"><table class="acceptance-matrix"><thead><tr><th>层</th><th>范围</th><th>验收要求</th><th>验证方式</th><th>状态</th></tr></thead><tbody>${rows}</tbody></table></div></details></section>`;
}

function knowledgeUsageHtml(record, open = false) {
  if (!record) return "";
  const scouts = record.scouts || [];
  const queries = (record.queries || []).filter((query) => query.actor !== "scout");
  const reads = (record.reads || []).filter((entry) => entry.actor !== "scout");
  const adopted = record.adopted || [];
  const metrics = record.metrics || {};
  const metricsHtml = `<p class="knowledge-metrics">主代理查询 ${metrics.main_query_count || 0} 次 · 回读 ${metrics.main_read_count || 0} 页 · 采用 ${metrics.adopted_count || 0} 页 · 未采用类比 ${metrics.analogy_unadopted_count || 0} 页</p>`;
  const unclosedHtml = (record.unclosed_scout_runs || []).length
    ? `<p class="knowledge-warning">探查未闭合：${record.unclosed_scout_runs.length} 轮有 scout 查询但没有结果记录</p>`
    : "";
  const scoutHtml = scouts.length
    ? `<ul>${scouts.map((scout) => {
        const evidence = (scout.evidence || []).map((item) => `<li><code>${escapeHtml(item.path || "")}</code>${item.section ? ` #${escapeHtml(item.section)}` : ""}${item.relevance === "analogy" ? " <em>[类比]</em>" : ""} <small>${escapeHtml(item.point || "")}</small></li>`).join("");
        const body = scout.status !== "ok"
          ? `<small>失败：${escapeHtml(scout.status || "")}</small>`
          : scout.not_found
            ? `<small>未找到；查证：${escapeHtml((scout.searched || []).join("；"))}</small>`
            : `<div>${escapeHtml(scout.conclusion || "")}</div><ul>${evidence}</ul>`;
        return `<li>探查：${escapeHtml(scout.question || "")}${body}</li>`;
      }).join("")}</ul>`
    : "";
  const queryHtml = queries.length
    ? `<ul>${queries.map((query) => `<li>查询：${escapeHtml(query.question || "")} <small>返回 ${(query.sources || []).length} 条</small><ul>${(query.sources || []).map((source) => `<li><code>${escapeHtml(source.path || "")}</code> <small>${escapeHtml(source.match_reason || "")}</small></li>`).join("")}</ul></li>`).join("")}</ul>`
    : scouts.length ? "" : "<p>本任务尚未查询知识库。</p>";
  const readHtml = reads.length ? `<p>已读：${reads.map((entry) => `<code>${escapeHtml(entry.path || "")}</code>${entry.section ? ` #${escapeHtml(entry.section)}` : ""}`).join("、")}</p>` : "";
  const adoptedHtml = adopted.length ? `<p>已采用：${adopted.map((entry) => `<code>${escapeHtml(entry.path || "")}</code>${entry.section ? ` #${escapeHtml(entry.section)}` : ""}（${escapeHtml(entry.reason || "")}）`).join("、")}</p>` : "";
  return `<section class="detail-section"><details id="taskKnowledge"${open ? " open" : ""}><summary>知识查询轨迹</summary><div class="summary-box">${metricsHtml}${unclosedHtml}${scoutHtml}${queryHtml}${readHtml}${adoptedHtml}</div></details></section>`;
}

function moduleHtml(item) {
  const moduleKey = item.module_key || "";
  return `<section class="module-panel"><div><span>MODULE LOCK</span><p>相同模块串行；留空时独占整个项目。</p></div>
    <div class="module-edit"><input id="moduleKey" maxlength="160" value="${escapeHtml(moduleKey)}"><button class="runtime-button" data-module="save" data-id="${item.id}">保存模块</button></div></section>`;
}

function sessionHtml(item) {
  const sessionId = item.session_id;
  const profile = item.execution_profile;
  const escalation = profile?.level ? `<small>升级目标：${escapeHtml(profile.model || "原模型")} / xhigh；生效结果见执行记录。</small>` : "";
  const command = sessionId ? `pi --session ${sessionId}` : "任务开始后自动分配";
  const actions = item.status === "running"
    ? `<div class="session-actions"><button class="runtime-button" data-pi-action="reload" data-id="${item.id}">重新加载配置</button><button class="runtime-button danger" data-pi-action="restart" data-id="${item.id}">安全重启 Pi</button><button class="runtime-button danger" data-pi-action="new-session" data-id="${item.id}">继承经验，开启新会话</button></div>`
    : item.status === "blocked"
    ? `<div class="session-actions"><button class="runtime-button danger" data-pi-action="restart" data-id="${item.id}">安全重启 Pi</button><button class="runtime-button danger" data-pi-action="new-session" data-id="${item.id}">继承经验，开启新会话</button></div>`
    : ["review", "failed"].includes(item.status)
      ? `<div class="session-actions"><button class="runtime-button danger" data-pi-action="new-session" data-id="${item.id}">继承经验，开启新会话</button></div>`
      : "";
  return `<section class="session-panel"><div><span>SESSION ID</span><code title="${escapeHtml(command)}">${escapeHtml(sessionId || "待分配")}</code>${sessionId ? `<small>终端查看：${escapeHtml(command)}</small>` : ""}${escalation}</div>${actions}</section>`;
}

function eventHtml(event) {
  const payload = event.payload || {};
  const reviewStatus = event.kind?.startsWith("reviewer_") && payload.standards_status
    ? `<small>Standards ${escapeHtml(payload.standards_status)} · Spec ${escapeHtml(payload.spec_status || "-")} · 运行时 ${escapeHtml(payload.runtime_status || "-")} · 阻断 ${escapeHtml(payload.blockers || "none")}</small>`
    : "";
  return `<div class="timeline-item">${escapeHtml(event.message)}${reviewStatus}<time>${new Date(event.created_at).toLocaleString("zh-CN", { hour12: false })}</time></div>`;
}

function renderDescription(item) {
  const description = item.description || "暂无说明";
  const attachments = new Map((item.attachments || []).map((attachment) => [attachment.filename, attachment]));
  const imagePattern = /!([^!\r\n]+\.(?:png|jpe?g|gif|webp|bmp))!/gi;
  let html = "";
  let cursor = 0;
  for (const match of description.matchAll(imagePattern)) {
    html += escapeHtml(description.slice(cursor, match.index));
    const filename = match[1].trim();
    const attachment = attachments.get(filename);
    const isImage = attachment?.content_type?.startsWith("image/");
    if (!attachment || !isImage) {
      html += escapeHtml(match[0]);
    } else {
      const src = `/api/workbench/items/${encodeURIComponent(item.id)}/attachments/${attachment.id}`;
      html += `<figure class="issue-image"><a href="${src}" target="_blank" rel="noreferrer" title="查看原图"><img src="${src}" alt="${escapeHtml(filename)}" loading="lazy"></a><figcaption>${escapeHtml(filename)}</figcaption></figure>`;
    }
    cursor = match.index + match[0].length;
  }
  return html + escapeHtml(description.slice(cursor));
}

function actionHtml(item) {
  if (item.status === "running") {
    return `<section class="action-panel"><h3>补充任务信息</h3><p>补充内容会发送给当前 Pi 会话，不会重启任务或改变任务状态。</p><textarea id="workItemSupplement" rows="3"></textarea><div class="action-row"><button class="button primary" data-supplement="${item.id}">发送给 Pi</button></div></section>`;
  }
  if (item.status === "blocked" && item.blocker) {
    if (item.blocker.kind === "tooling_defect") {
      const repair = item.tooling_repair;
      const repairStatus = repair?.status || "queued";
      const canResume = repairStatus === "done";
      return `<section class="action-panel warning"><h3>${escapeHtml(item.blocker.title)}</h3>
        <p>${escapeHtml(item.blocker.message || "Fuyun 工具链需要修复。")}</p>
        <p class="summary-box">修复任务：<button class="runtime-button" data-open-item="${escapeHtml(repair?.id || "")}">${escapeHtml(repair?.id || "未创建")}</button><br>状态：${escapeHtml(statusLabel(repairStatus))}<br>恢复方式：${escapeHtml(item.blocker.resume_strategy || "readback_only")}</p>
        <div class="action-row">${canResume ? `<button class="button primary" data-tooling-resume="${item.id}" data-repair-task-id="${escapeHtml(repair.id)}">修复完成，安全恢复原任务</button>` : '<span class="action-hint">工具修复任务完成并复核后才能恢复。</span>'}</div></section>`;
    }
    const needsValue = ["input", "editor", "select"].includes(item.blocker.method);
    return `<section class="action-panel warning"><h3>${escapeHtml(item.blocker.title)}</h3><p>${escapeHtml(item.blocker.message || "Pi 正在等待你的决定。")}</p>
      ${needsValue ? `<textarea id="blockerValue" rows="3" maxlength="500000"></textarea>` : ""}
      <div class="action-row"><button class="button secondary" data-blocker="reject" data-id="${item.blocker.id}">拒绝</button><button class="button primary" data-blocker="approve" data-id="${item.blocker.id}">允许并继续</button></div></section>`;
  }
  if (["review", "sync_failed"].includes(item.status)) {
    const notes = item.review?.resolution_notes || "";
    const failureNotice = item.error || item.gateway_failure_count
      ? `<div class="summary-box">${item.gateway_failure_count ? `本轮检测到 ${item.gateway_failure_count} 次网关连接失败。` : "连接/执行失败原因："}${item.error ? `<br>${escapeHtml(item.error)}` : ""}</div>`
      : "";
    if (item.status === "sync_failed") {
      return `<section class="action-panel"><h3>Redmine 同步失败</h3><p>${escapeHtml(item.error || "修改已复核通过，请重试 Redmine 同步。")}</p>
        <textarea id="resolutionNotes" rows="4">${escapeHtml(notes)}</textarea>
        ${item.external_id ? '<input id="resolutionHours" type="number" min="0.1" max="24" step="0.1">' : ""}
        <div class="action-row"><button class="button secondary" data-review="approve" data-skip-redmine="true" data-id="${item.id}">完成任务，保留 Redmine 状态</button><button class="button primary" data-redmine-retry="${item.id}">重试同步</button></div></section>`;
    }
    return `<section class="action-panel review-panel"><h3>等待你的复核</h3>${failureNotice}<p>根据实际验证结果选择下一步。首次功能驳回提高思考等级，同一问题再次驳回切换主执行模型。</p>
      <div class="review-choice reject-choice">
        <div class="review-choice-head"><strong>验证不通过</strong><span>填写实际现象、期望结果、复现步骤或需要补充的内容。</span></div>
        <textarea id="reviewFeedback" rows="3"></textarea>
        <select id="rejectionKind" aria-label="驳回原因">
          <option value="failure">功能未通过：同一问题继续修复</option>
          <option value="new_failure">功能未通过：另一个新问题</option>
          <option value="adjustment">需求补充 / 文案调整（不计失败）</option>
          <option value="rollback">仅回退本轮改动（不计失败）</option>
        </select>
        <div class="review-image-tools"><input id="reviewImageInput" type="file" accept="image/png,image/jpeg,image/webp" multiple><button type="button" class="runtime-button" data-review-image-select>粘贴截图或选择图片</button><span>最多 5 张，单张不超过 4 MB</span></div>
        <div id="reviewImagePreview" class="review-image-preview-list"></div>
        <div class="action-row"><button class="button secondary" data-review="reject" data-id="${item.id}">提交意见并继续修改</button></div>
      </div>
      <div class="review-divider"><span>或</span></div>
      <div class="review-choice approve-choice">
        <div class="review-choice-head"><strong>验证通过</strong><span>可选补充一句 Redmine 说明；留空自动使用简短完成说明。</span></div>
        <textarea id="resolutionNotes" rows="2">${escapeHtml(notes)}</textarea>
        ${item.external_id ? '<label class="redmine-sync-option"><input id="resolveRedmine" type="checkbox" checked><span><strong>同步 Redmine 为已解决</strong></span></label><input id="resolutionHours" type="number" min="0.1" max="24" step="0.1">' : ""}
        <label class="redmine-sync-option"><input id="commitAndPush" type="checkbox"><span><strong>提交并推送代码</strong><small>${item.external_id ? `提交信息包含 #${item.external_id}` : "提交信息使用任务标题"}</small></span></label>
        <div class="action-row"><button class="button primary" data-review="approve" data-id="${item.id}" data-redmine="${item.external_id || ""}">通过并完成</button></div>
      </div>
    </section>`;
  }
  if (item.status === "failed") {
    return `<section class="action-panel warning"><h3>执行失败</h3><p>${escapeHtml(item.error || "Pi 未能完成任务")}</p><div class="action-row"><button class="button primary" data-retry="${item.id}">重新执行</button><button class="button secondary" data-pi-action="new-session" data-id="${item.id}">继承经验，开启新会话</button></div></section>`;
  }
  return "";
}

function statusLabel(status) {
  return { queued: "待执行", running: "执行中", blocked: "需要处理", review: "待复核", done: "已完成", failed: "执行失败", sync_failed: "同步失败" }[status] || status;
}

function closeSheet() {
  state.currentItemId = null;
  state.detailSignature = null;
  $("#taskSheet").classList.remove("open");
  $("#taskSheet").setAttribute("aria-hidden", "true");
  $("#sheetBackdrop").classList.add("hidden");
}

function openDialog(id) {
  if (id === "taskDialog" && !state.snapshot.projects.length) {
    showToast("请先添加项目", true);
    $("#projectDialog").showModal();
    return;
  }
  const dialog = $("#" + id);
  if (id === "projectDialog") updateProjectFormMode();
  if (id === "taskDialog") {
    const mode = $("#taskMode");
    if (mode) mode.dataset.touched = "";
    updateTaskModeDefault();
    updateTaskExecutorFields();
  }
  clearFormError(dialog.querySelector("form"));
  dialog.showModal();
}

function formJson(form) {
  return Object.fromEntries(new FormData(form).entries());
}

function updateProjectFormMode() {
  const fromTemplate = $("#createFromTemplate").checked;
  const repoPath = $('#projectForm [name="repo_path"]');
  const directoryName = $('#projectForm [name="directory_name"]');
  $("#directoryNameField").classList.toggle("hidden", !fromTemplate);
  $("#projectTypeField").classList.toggle("hidden", !fromTemplate);
  $("#projectPathField").classList.toggle("hidden", fromTemplate);
  directoryName.disabled = !fromTemplate;
  directoryName.required = fromTemplate;
  repoPath.disabled = fromTemplate;
  repoPath.required = !fromTemplate;
}

function updateTaskModeDefault() {
  const issue = $('#taskForm [name="redmine_issue_id"]');
  const mode = $("#taskMode");
  if (!issue || !mode || mode.dataset.touched) return;
  mode.value = issue.value ? "delivery" : "investigate";
}

function updateTaskExecutorFields() {
  const conversation = $("#taskExecutor").value === "codex";
  for (const field of $$("[data-pi-field]")) {
    field.classList.toggle("hidden", conversation);
    field.querySelector("input, select").disabled = conversation;
  }
  for (const hint of $$("[data-pi-hint]")) hint.classList.toggle("hidden", conversation);
  $("#taskTitleLabel").textContent = conversation ? "会话标题" : "本地任务标题";
  $("#taskDescriptionLabel").textContent = conversation ? "首条消息" : "任务说明";
  $('#taskForm [name="title"]').required = conversation;
  $('#taskForm [name="description"]').required = conversation;
}

async function submitProject(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const dialog = form.closest("dialog");
  const submitButton = form.querySelector('button[type="submit"], button:not([type])');
  const originalLabel = submitButton.textContent;
  const data = formJson(form);
  const fromTemplate = data.create_from_template === "on";
  delete data.create_from_template;
  if (fromTemplate) delete data.repo_path;
  else {
    delete data.directory_name;
    delete data.project_type;
  }
  clearFormError(form);
  submitButton.disabled = true;
  submitButton.textContent = "创建中…";
  try {
    await request(fromTemplate ? "/api/workbench/projects/template" : "/api/workbench/projects", { method: "POST", body: JSON.stringify(data) });
    form.reset();
    updateProjectFormMode();
    dialog.close();
    showToast(fromTemplate ? "项目已创建并登记" : "项目已添加");
    await refresh();
  } catch (error) {
    showFormError(form, error.message);
  } finally {
    submitButton.disabled = false;
    submitButton.textContent = originalLabel;
  }
}

async function submitTask(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const dialog = form.closest("dialog");
  const submitButton = form.querySelector('button[type="submit"], button:not([type])');
  const originalLabel = submitButton.textContent;
  const data = formJson(form);
  data.reviewer_enabled = data.reviewer_enabled === "true";
  data.project_id = Number(data.project_id);
  data.priority = Number(data.priority);
  data.redmine_issue_id = data.redmine_issue_id ? Number(data.redmine_issue_id) : null;
  data.module_key = data.module_key?.trim() || null;
  clearFormError(form);
  submitButton.disabled = true;
  submitButton.textContent = data.redmine_issue_id ? "读取工单中…" : "添加中…";
  try {
    const item = await request("/api/workbench/items", { method: "POST", body: JSON.stringify(data) });
    form.reset();
    $("#taskMode").dataset.touched = "";
    dialog.close();
    showToast(`任务已加入队列，${item.executor_label || "Pi"} 将自动领取`);
    await refresh();
    if (item.mode === "conversation") await openItem(item.id);
  } catch (error) {
    showFormError(form, error.message);
  } finally {
    submitButton.disabled = false;
    submitButton.textContent = originalLabel;
  }
}

function showFormError(form, message) {
  const error = form.querySelector(".form-error");
  error.textContent = message;
  error.classList.add("visible");
}

function clearFormError(form) {
  if (!form) return;
  const error = form.querySelector(".form-error");
  if (!error) return;
  error.textContent = "";
  error.classList.remove("visible");
}

async function handleAction(target) {
  if (target.dataset.conversationComplete) {
    await request(`/api/workbench/items/${target.dataset.conversationComplete}/conversation/complete`, {
      method: "POST", body: JSON.stringify({ review_updated_at: target.dataset.reviewUpdatedAt }),
    });
    showToast("任务已完成");
    await refresh();
    return;
  } else if (target.dataset.supplement) {
    const message = $("#workItemSupplement")?.value.trim();
    if (!message) throw new Error("请先填写补充信息");
    await request(`/api/workbench/items/${target.dataset.supplement}/supplement`, { method: "POST", body: JSON.stringify({ message }) });
    showToast("补充信息已发送给 Pi");
    closeSheet();
    await refresh();
    return;
  } else if (target.dataset.module) {
    const moduleKey = $("#moduleKey")?.value.trim() || null;
    await request(`/api/workbench/items/${target.dataset.id}/module`, { method: "PATCH", body: JSON.stringify({ module_key: moduleKey }) });
    showToast(moduleKey ? "模块锁已更新" : "已恢复项目级独占");
    await refresh();
    return;
  } else if (target.dataset.piAction) {
    await request(`/api/workbench/items/${target.dataset.id}/pi/${target.dataset.piAction}`, { method: "POST", body: "{}" });
    showToast(target.dataset.piAction === "reload" ? "已请求 Pi 重新加载配置" : target.dataset.piAction === "new-session" ? "已保留任务记录和反馈，新会话将继承改动经验" : "Pi 已安全重启并继续原会话");
    await refresh();
    return;
  } else if (target.dataset.blocker) {
    const value = $("#blockerValue")?.value || null;
    await request(`/api/workbench/blockers/${target.dataset.id}/respond`, { method: "POST", body: JSON.stringify({ approved: target.dataset.blocker === "approve", value }) });
    showToast("处理结果已发送给 Pi");
  } else if (target.dataset.toolingResume) {
    await request(`/api/workbench/items/${target.dataset.toolingResume}/tooling/resume`, {
      method: "POST", body: JSON.stringify({ repair_task_id: target.dataset.repairTaskId }),
    });
    showToast("原任务已重新排队，将先执行安全回读");
  } else if (target.dataset.openItem) {
    await openItem(target.dataset.openItem);
    return;
  } else if (target.dataset.review === "approve") {
    const resolveRedmine = target.dataset.skipRedmine !== "true" && ($("#resolveRedmine")?.checked ?? true);
    const commitAndPush = $("#commitAndPush")?.checked ?? false;
    const hours = $("#resolutionHours")?.value;
    await request(`/api/workbench/items/${target.dataset.id}/review/approve`, { method: "POST", body: JSON.stringify({ resolution_notes: $("#resolutionNotes")?.value || "", hours: resolveRedmine && hours ? Number(hours) : null, resolve_redmine: resolveRedmine, commit_and_push: commitAndPush }) });
    showToast(commitAndPush ? "已交给 Agent 提交并推送，请查看执行进度" : (resolveRedmine ? "复核已通过，任务完成" : "任务已完成，Redmine 保持原状态"));
  } else if (target.dataset.redmineRetry) {
    await request(`/api/workbench/items/${target.dataset.redmineRetry}/redmine/retry`, { method: "POST", body: "{}" });
    showToast("Redmine 已同步，任务完成");
  } else if (target.dataset.review === "reject") {
    const feedback = $("#reviewFeedback")?.value.trim();
    if (!feedback) throw new Error("请先填写验证不通过的现象或修改意见");
    const images = await reviewImagePayloads();
    const kind = $("#rejectionKind")?.value || "failure";
    await request(`/api/workbench/items/${target.dataset.id}/review/reject`, { method: "POST", body: JSON.stringify({ feedback, images, rejection_kind: kind === "new_failure" ? "failure" : kind, same_issue: kind !== "new_failure" }) });
    reviewImages.forEach((image) => URL.revokeObjectURL(image.url));
    reviewImages = [];
    showToast("任务已带着复核意见重新排队");
  } else if (target.dataset.retry) {
    await request(`/api/workbench/items/${target.dataset.retry}/retry`, { method: "POST", body: "{}" });
    showToast("任务已重新排队");
  } else return;
  closeSheet();
  await refresh();
}

function showToast(message, error = false) {
  clearTimeout(toastTimer);
  const toast = $("#toast");
  toast.textContent = message;
  toast.classList.toggle("error", error);
  toast.classList.add("show");
  toastTimer = setTimeout(() => toast.classList.remove("show"), 2800);
}

document.addEventListener("click", async (event) => {
  const open = event.target.closest("[data-open]");
  if (open) return openDialog(open.dataset.open);
  const close = event.target.closest("[data-close]");
  if (close) return close.closest("dialog").close();
  const sheetClose = event.target.closest("[data-sheet-close]");
  if (sheetClose || event.target.id === "sheetBackdrop") return closeSheet();
  const reviewImageSelect = event.target.closest("[data-review-image-select]");
  if (reviewImageSelect) return $("#reviewImageInput")?.click();
  const reviewImageRemove = event.target.closest("[data-review-image-remove]");
  if (reviewImageRemove) {
    const [image] = reviewImages.splice(Number(reviewImageRemove.dataset.reviewImageRemove), 1);
    if (image) URL.revokeObjectURL(image.url);
    return renderReviewImages();
  }
  const reportRefresh = event.target.closest("[data-report-refresh]");
  if (reportRefresh) {
    const itemId = reportRefresh.dataset.reportRefresh;
    reportRefresh.disabled = true;
    try {
      const result = await request(`/api/workbench/items/${itemId}/review/refresh`, { method: "POST", body: "{}" });
      showToast(result.updated ? "已加载最新 Agent 报告" : "Agent 报告已是最新");
      await refresh();
      await openItem(itemId);
    } catch (error) {
      showToast(error.message, true);
      reportRefresh.disabled = false;
    }
    return;
  }
  if (event.target.closest("[data-conversation-older]")) return refreshConversation(state.currentItemId, true);
  const card = event.target.closest("[data-item]");
  if (card) return openItem(card.dataset.item);
  const columnToggle = event.target.closest("[data-column-toggle]");
  if (columnToggle) {
    const key = columnToggle.dataset.columnToggle;
    if (state.expandedColumns.has(key)) state.expandedColumns.delete(key);
    else state.expandedColumns.add(key);
    state.boardSignature = null;
    renderBoard();
    return;
  }
  const project = event.target.closest("[data-project]");
  if (project) {
    state.projectId = project.dataset.project === "all" ? null : Number(project.dataset.project);
    render();
    return;
  }
  const nav = event.target.closest("[data-view]");
  if (nav) {
    state.view = nav.dataset.view;
    $$(".nav-item").forEach((item) => item.classList.toggle("active", item === nav));
    $("#currentView").textContent = nav.textContent.trim().replace(/\d+$/, "").trim();
    renderBoard();
    return;
  }
  const action = event.target.closest("[data-conversation-complete], [data-module], [data-pi-action], [data-supplement], [data-blocker], [data-tooling-resume], [data-open-item], [data-review], [data-redmine-retry], [data-retry]");
  if (action) {
    if (action.dataset.piAction === "restart" && !window.confirm("将中止当前操作并复用原 session_id 重启 Pi，确认继续？")) return;
    if (action.dataset.piAction === "new-session" && !window.confirm("将结束当前会话并开启新会话，保留工作区、原需求和反馈，自动携带精简改动经验。确认继续？")) return;
    action.disabled = true;
    try { await handleAction(action); } catch (error) { showToast(error.message, true); action.disabled = false; }
  }
});

document.addEventListener("dragstart", (event) => {
  const project = event.target.closest('.project-item[draggable="true"]');
  if (!project) return;
  draggedProjectId = Number(project.dataset.project);
  event.dataTransfer.effectAllowed = "move";
  event.dataTransfer.setData("text/plain", String(draggedProjectId));
  project.classList.add("dragging");
});

document.addEventListener("dragover", (event) => {
  const project = event.target.closest('.project-item[draggable="true"]');
  if (!project || !draggedProjectId || Number(project.dataset.project) === draggedProjectId) return;
  event.preventDefault();
  const before = event.clientY < project.getBoundingClientRect().top + project.offsetHeight / 2;
  $$(".project-item").forEach((item) => item.classList.remove("drag-before", "drag-after"));
  project.classList.add(before ? "drag-before" : "drag-after");
});

document.addEventListener("drop", (event) => {
  const target = event.target.closest('.project-item[draggable="true"]');
  if (!target || !draggedProjectId || Number(target.dataset.project) === draggedProjectId) return;
  event.preventDefault();
  const orderedIds = orderedProjects().map((project) => project.id);
  const sourceIndex = orderedIds.indexOf(draggedProjectId);
  orderedIds.splice(sourceIndex, 1);
  let targetIndex = orderedIds.indexOf(Number(target.dataset.project));
  if (event.clientY > target.getBoundingClientRect().top + target.offsetHeight / 2) targetIndex += 1;
  orderedIds.splice(targetIndex, 0, draggedProjectId);
  localStorage.setItem(projectOrderStorageKey, JSON.stringify(orderedIds));
  clearProjectDragState();
  renderProjects();
  showToast("项目排序已保存");
});

document.addEventListener("dragend", clearProjectDragState);

document.addEventListener("change", (event) => {
  if (event.target.id === "createFromTemplate") updateProjectFormMode();
  if (event.target.id === "taskExecutor") updateTaskExecutorFields();
  if (event.target.id === "reviewImageInput") addReviewImages(event.target.files || []);
  if (event.target.id === "resolveRedmine") {
    const hours = $("#resolutionHours");
    if (hours) {
      hours.disabled = !event.target.checked;
      if (!event.target.checked) hours.value = "";
    }
  }
  if (event.target.id === "taskMode") {
    event.target.dataset.touched = "true";
  }
  if (event.target.matches('#taskForm [name="redmine_issue_id"]')) {
    updateTaskModeDefault();
  }
});

document.addEventListener("input", (event) => {
  if (event.target.matches('#taskForm [name="redmine_issue_id"]')) updateTaskModeDefault();
});

document.addEventListener("paste", (event) => {
  if (event.target.id !== "reviewFeedback") return;
  const images = [...(event.clipboardData?.files || [])].filter((file) => file.type.startsWith("image/"));
  if (!images.length) return;
  event.preventDefault();
  addReviewImages(images);
});

$("#taskDetail").addEventListener("submit", (event) => {
  if (event.target.id !== "conversationForm") return;
  event.preventDefault();
  sendConversationMessage(event.target);
});
$("#projectForm").addEventListener("submit", submitProject);
$("#taskForm").addEventListener("submit", submitTask);
$$('dialog').forEach((dialog) => dialog.addEventListener("click", (event) => {
  if (event.target === dialog) dialog.close();
}));

refresh();
setInterval(() => { if (!document.hidden) refresh({ quiet: true }); }, 3500);
