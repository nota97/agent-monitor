const columns = [
  { key: "queued", label: "待执行", color: "#8e8e93" },
  { key: "running", label: "执行中", color: "#007aff" },
  { key: "blocked", label: "需要处理", color: "#ff9f0a" },
  { key: "review", label: "待复核", color: "#30b46e" },
  { key: "done", label: "已完成", color: "#5e5ce6" },
];

const state = {
  snapshot: { projects: [], items: [], counts: {} },
  projectId: null,
  view: "all",
  currentItemId: null,
  boardSignature: null,
  boardRendered: false,
  expandedColumns: new Set(),
  detailSignature: null,
};
let toastTimer;
let reviewImages = [];

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];

function escapeHtml(value = "") {
  return String(value).replace(/[&<>"]/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[char]);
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
  if (!response.ok) throw new Error(data.detail || `请求失败 (${response.status})`);
  return data;
}

async function refresh({ quiet = false } = {}) {
  try {
    state.snapshot = await request("/api/workbench");
    render();
    const editingDetail = $("#taskSheet")?.contains(document.activeElement)
      && document.activeElement.matches("input, textarea, select");
    if (state.currentItemId && !editingDetail) await openItem(state.currentItemId, true);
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
  $("#projectList").innerHTML = all + state.snapshot.projects.map((project) => {
    const count = items.filter((item) => item.project_id === project.id).length;
    return `<button class="project-item ${state.projectId === project.id ? "active" : ""}" data-project="${project.id}"><span class="project-dot" style="background:${escapeHtml(project.color)}"></span>${escapeHtml(project.name)}<small>${count}</small></button>`;
  }).join("");
}

function renderProjectSelect() {
  const select = $("#taskProject");
  const current = select.value;
  select.innerHTML = state.snapshot.projects.map((project) => `<option value="${project.id}">${escapeHtml(project.name)}</option>`).join("");
  if (current && [...select.options].some((option) => option.value === current)) select.value = current;
  else if (state.projectId) select.value = String(state.projectId);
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
  const live = item.status === "running" ? '<span class="live-dot"></span>' : "";
  const description = item.error || item.description || item.result_summary || "等待 Agent 处理";
  const sessionId = item.session_id || "待分配";
  return `<article class="task-card" data-item="${item.id}" style="--order:${index || 0}">
    <div class="task-meta"><span class="source-pill ${sourceClass}">${source}</span><i class="priority-mark ${item.priority >= 80 ? "high" : ""}"></i></div>
    <h3>${escapeHtml(item.title)}</h3><p>${escapeHtml(description)}</p>
    <div class="card-session"><span>session</span><code title="${escapeHtml(sessionId)}">${escapeHtml(sessionId)}</code></div>
    <footer class="card-foot">${live}<b>${escapeHtml(item.project_name)}</b><time>${relativeTime(item.updated_at)}</time></footer>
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
      item.module_key,
      item.session_id,
      item.updated_at,
      item.error,
      item.result_summary,
      item.blocker?.id,
      item.review?.id,
      item.events?.[0]?.id,
    ]);
    if (quiet && detailSignature === state.detailSignature) return;
    const sheet = $("#taskSheet");
    const scrollTop = quiet ? sheet.scrollTop : 0;
    state.currentItemId = itemId;
    state.detailSignature = detailSignature;
    $("#taskDetail").innerHTML = detailHtml(item);
    sheet.classList.add("open");
    sheet.setAttribute("aria-hidden", "false");
    sheet.scrollTop = scrollTop;
    $("#sheetBackdrop").classList.remove("hidden");
  } catch (error) {
    if (!quiet) showToast(error.message, true);
  }
}

function detailHtml(item) {
  const source = item.external_id ? `REDMINE #${item.external_id}` : "LOCAL TASK";
  const events = item.events || [];
  const visibleEvents = events.slice(0, 8);
  const olderEvents = events.slice(8);
  return `<header class="detail-head">
    <div class="detail-head-copy"><small>${source} · ${escapeHtml(item.project_name)}</small><h2>${escapeHtml(item.title)}</h2><p>${statusLabel(item.status)} · 更新于 ${relativeTime(item.updated_at)}</p></div>
    <button class="icon-button" data-sheet-close>×</button>
  </header>
  ${actionHtml(item)}
  ${item.result_summary ? `<section class="detail-section"><h3>Agent 完成报告</h3><div class="summary-box">${escapeHtml(item.result_summary)}</div></section>` : ""}
  ${item.fuyun_change_summary ? `<section class="detail-section"><h3>浮云平台变更</h3><div class="summary-box">${escapeHtml(item.fuyun_change_summary)}</div></section>` : ""}
  <section class="detail-section"><h3>任务说明</h3><div class="detail-description">${renderDescription(item)}</div></section>
  <section class="detail-section"><h3>执行记录</h3><div class="timeline">${visibleEvents.map(eventHtml).join("") || '<div class="timeline-item">等待调度</div>'}</div>${olderEvents.length ? `<details class="timeline-more"><summary>查看更早的 ${olderEvents.length} 条记录</summary><div class="timeline">${olderEvents.map(eventHtml).join("")}</div></details>` : ""}</section>
  ${sessionHtml(item)}
  ${moduleHtml(item)}`;
}

function moduleHtml(item) {
  const moduleKey = item.module_key || "";
  return `<section class="module-panel"><div><span>MODULE LOCK</span><p>相同模块串行；留空时独占整个项目。</p></div>
    <div class="module-edit"><input id="moduleKey" maxlength="160" value="${escapeHtml(moduleKey)}" placeholder="例如：出口复运匹配"><button class="runtime-button" data-module="save" data-id="${item.id}">保存模块</button></div></section>`;
}

function sessionHtml(item) {
  const sessionId = item.session_id;
  const command = sessionId ? `pi --session ${sessionId}` : "任务开始后自动分配";
  const actions = item.status === "running"
    ? `<div class="session-actions"><button class="runtime-button" data-pi-action="reload" data-id="${item.id}">重新加载配置</button><button class="runtime-button danger" data-pi-action="restart" data-id="${item.id}">安全重启 Pi</button></div>`
    : item.status === "blocked"
      ? `<div class="session-actions"><button class="runtime-button danger" data-pi-action="restart" data-id="${item.id}">安全重启 Pi</button></div>`
      : "";
  return `<section class="session-panel"><div><span>SESSION ID</span><code title="${escapeHtml(command)}">${escapeHtml(sessionId || "待分配")}</code>${sessionId ? `<small>终端查看：${escapeHtml(command)}</small>` : ""}</div>${actions}</section>`;
}

function eventHtml(event) {
  return `<div class="timeline-item">${escapeHtml(event.message)}<time>${new Date(event.created_at).toLocaleString("zh-CN", { hour12: false })}</time></div>`;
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
  if (item.status === "blocked" && item.blocker) {
    const needsValue = ["input", "editor", "select"].includes(item.blocker.method);
    const options = item.blocker.options || [];
    return `<section class="action-panel warning"><h3>${escapeHtml(item.blocker.title)}</h3><p>${escapeHtml(item.blocker.message || "Pi 正在等待你的决定。")}</p>
      ${needsValue ? `<textarea id="blockerValue" rows="3" placeholder="${options.length ? escapeHtml(`可选：${options.join(" / ")}`) : "输入处理结果或补充信息"}"></textarea>` : ""}
      <div class="action-row"><button class="button secondary" data-blocker="reject" data-id="${item.blocker.id}">拒绝</button><button class="button primary" data-blocker="approve" data-id="${item.blocker.id}">允许并继续</button></div></section>`;
  }
  if (["review", "sync_failed"].includes(item.status)) {
    const notes = item.review?.resolution_notes || "";
    if (item.status === "sync_failed") {
      return `<section class="action-panel"><h3>Redmine 同步失败</h3><p>${escapeHtml(item.error || "修改已复核通过，请重试 Redmine 同步。")}</p>
        <textarea id="resolutionNotes" rows="4" placeholder="问题修复说明">${escapeHtml(notes)}</textarea>
        ${item.external_id ? '<input id="resolutionHours" type="number" min="0.1" max="24" step="0.1" placeholder="实际工时（可选，不填则不登记）">' : ""}
        <div class="action-row"><button class="button secondary" data-review="approve" data-skip-redmine="true" data-id="${item.id}">完成任务，保留 Redmine 状态</button><button class="button primary" data-redmine-retry="${item.id}">重试同步</button></div></section>`;
    }
    return `<section class="action-panel review-panel"><h3>等待你的复核</h3><p>根据实际验证结果选择下一步。验证不通过时，补充信息会发送给同一个 Pi 会话继续修改。</p>
      <div class="review-choice reject-choice">
        <div class="review-choice-head"><strong>验证不通过</strong><span>填写实际现象、期望结果、复现步骤或需要补充的内容。</span></div>
        <textarea id="reviewFeedback" rows="3" placeholder="例如：空值保存后仍提示必填；请检查草单生成场景并补充验证。"></textarea>
        <div class="review-image-tools"><input id="reviewImageInput" type="file" accept="image/png,image/jpeg,image/webp" multiple><button type="button" class="runtime-button" data-review-image-select>粘贴截图或选择图片</button><span>最多 5 张，单张不超过 4 MB</span></div>
        <div id="reviewImagePreview" class="review-image-preview-list"></div>
        <div class="action-row"><button class="button secondary" data-review="reject" data-id="${item.id}">提交意见并继续修改</button></div>
      </div>
      <div class="review-divider"><span>或</span></div>
      <div class="review-choice approve-choice">
        <div class="review-choice-head"><strong>验证通过</strong><span>可选补充一句 Redmine 说明；留空自动使用简短完成说明。</span></div>
        <textarea id="resolutionNotes" rows="2" placeholder="补充到 Redmine 的说明（可选）">${escapeHtml(notes)}</textarea>
        ${item.external_id ? '<label class="redmine-sync-option"><input id="resolveRedmine" type="checkbox" checked><span><strong>同步 Redmine 为已解决</strong></span></label><input id="resolutionHours" type="number" min="0.1" max="24" step="0.1" placeholder="工时（可选）">' : ""}
        <div class="action-row"><button class="button primary" data-review="approve" data-id="${item.id}" data-redmine="${item.external_id || ""}">通过并完成</button></div>
      </div>
    </section>`;
  }
  if (item.status === "failed") {
    return `<section class="action-panel warning"><h3>执行失败</h3><p>${escapeHtml(item.error || "Pi 未能完成任务")}</p><div class="action-row"><button class="button primary" data-retry="${item.id}">重新执行</button></div></section>`;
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
  clearFormError(dialog.querySelector("form"));
  dialog.showModal();
}

function formJson(form) {
  return Object.fromEntries(new FormData(form).entries());
}

async function submitProject(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const dialog = form.closest("dialog");
  const submitButton = form.querySelector('button[type="submit"], button:not([type])');
  const originalLabel = submitButton.textContent;
  const data = formJson(form);
  clearFormError(form);
  submitButton.disabled = true;
  submitButton.textContent = "创建中…";
  try {
    await request("/api/workbench/projects", { method: "POST", body: JSON.stringify(data) });
    form.reset();
    dialog.close();
    showToast("项目已创建");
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
  data.project_id = Number(data.project_id);
  data.priority = Number(data.priority);
  data.redmine_issue_id = data.redmine_issue_id ? Number(data.redmine_issue_id) : null;
  data.module_key = data.module_key.trim() || null;
  clearFormError(form);
  submitButton.disabled = true;
  submitButton.textContent = data.redmine_issue_id ? "读取工单中…" : "添加中…";
  try {
    await request("/api/workbench/items", { method: "POST", body: JSON.stringify(data) });
    form.reset();
    dialog.close();
    showToast("任务已加入队列，Pi 将自动领取");
    await refresh();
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
  if (target.dataset.module) {
    const moduleKey = $("#moduleKey")?.value.trim() || null;
    await request(`/api/workbench/items/${target.dataset.id}/module`, { method: "PATCH", body: JSON.stringify({ module_key: moduleKey }) });
    showToast(moduleKey ? "模块锁已更新" : "已恢复项目级独占");
    await refresh();
    return;
  } else if (target.dataset.piAction) {
    await request(`/api/workbench/items/${target.dataset.id}/pi/${target.dataset.piAction}`, { method: "POST", body: "{}" });
    showToast(target.dataset.piAction === "reload" ? "已请求 Pi 重新加载配置" : "Pi 已安全重启并继续原会话");
    await refresh();
    return;
  } else if (target.dataset.blocker) {
    const value = $("#blockerValue")?.value || null;
    await request(`/api/workbench/blockers/${target.dataset.id}/respond`, { method: "POST", body: JSON.stringify({ approved: target.dataset.blocker === "approve", value }) });
    showToast("处理结果已发送给 Pi");
  } else if (target.dataset.review === "approve") {
    const resolveRedmine = target.dataset.skipRedmine !== "true" && ($("#resolveRedmine")?.checked ?? true);
    const hours = $("#resolutionHours")?.value;
    await request(`/api/workbench/items/${target.dataset.id}/review/approve`, { method: "POST", body: JSON.stringify({ resolution_notes: $("#resolutionNotes")?.value || "", hours: resolveRedmine && hours ? Number(hours) : null, resolve_redmine: resolveRedmine }) });
    showToast(resolveRedmine ? "复核已通过，任务完成" : "任务已完成，Redmine 保持原状态");
  } else if (target.dataset.redmineRetry) {
    await request(`/api/workbench/items/${target.dataset.redmineRetry}/redmine/retry`, { method: "POST", body: "{}" });
    showToast("Redmine 已同步，任务完成");
  } else if (target.dataset.review === "reject") {
    const feedback = $("#reviewFeedback")?.value.trim();
    if (!feedback) throw new Error("请先填写验证不通过的现象或修改意见");
    const images = await reviewImagePayloads();
    await request(`/api/workbench/items/${target.dataset.id}/review/reject`, { method: "POST", body: JSON.stringify({ feedback, images }) });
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
  const action = event.target.closest("[data-module], [data-pi-action], [data-blocker], [data-review], [data-redmine-retry], [data-retry]");
  if (action) {
    if (action.dataset.piAction === "restart" && !window.confirm("将中止当前操作并复用原 session_id 重启 Pi，确认继续？")) return;
    action.disabled = true;
    try { await handleAction(action); } catch (error) { showToast(error.message, true); action.disabled = false; }
  }
});

document.addEventListener("change", (event) => {
  if (event.target.id === "reviewImageInput") addReviewImages(event.target.files || []);
  if (event.target.id === "resolveRedmine") {
    const hours = $("#resolutionHours");
    if (hours) {
      hours.disabled = !event.target.checked;
      if (!event.target.checked) hours.value = "";
    }
  }
});

document.addEventListener("paste", (event) => {
  if (event.target.id !== "reviewFeedback") return;
  const images = [...(event.clipboardData?.files || [])].filter((file) => file.type.startsWith("image/"));
  if (!images.length) return;
  event.preventDefault();
  addReviewImages(images);
});

$("#projectForm").addEventListener("submit", submitProject);
$("#taskForm").addEventListener("submit", submitTask);
$$('dialog').forEach((dialog) => dialog.addEventListener("click", (event) => {
  if (event.target === dialog) dialog.close();
}));

refresh();
setInterval(() => { if (!document.hidden) refresh({ quiet: true }); }, 3500);
