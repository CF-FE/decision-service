"use strict";

const $ = (id) => document.getElementById(id);
const state = {
  callerScope: null, project: null, view: "registrations", filters: {}, items: [], cursor: null,
  selected: null, listVersion: 0, detailVersion: 0, detailKey: null, metricsVersion: 0,
  pollsVersion: 0, groups: [], editor: null,
  batch: null, batchVersion: 0, batchPending: false, batchSelected: new Set(), batchOperation: null,
};
const textFor = {
  natural: "自然登记", exercise: "演练", needs_evidence: "待补证", blocked: "硬规则阻止",
  rule: "规则直选", service: "服务建议", recommended: "采用推荐", other: "采用其他候选",
  unknown: "未核实", met: "达成", not_met: "未达成", pending: "待处理",
  application: "采用", result: "结果", approve: "认可", disapprove: "不认可",
  archive: "有据留档", remediate: "整改复验", closed: "已销项",
  open: "登记审计意见", waiting_claim: "待签收", waiting_assignment: "待指派", investigating: "查证中", waiting_maintainer: "待维护人接手",
  maintenance: "整改中", reviewing: "待本轮回件", priority: "重点待办",
  completed: "已销项", awaiting_retest: "待复验", passed: "通过", failed: "未通过", pass: "通过", fail: "未通过",
  loaded: "已加载规则", triggered: "已命中", unresolved: "仍有分歧", upheld: "核后维持", corrected: "已更正",
  priority_claim: "接手重点待办", final_opinion: "终审人工意见", final_resolve: "确定最终处置",
  final_reply: "Dot 回应终审异议", claim: "Dot 签收", conclude: "审计答复", evidence_required: "等待补证",
  submit: "正式送审", review: "本轮回件", disposition: "处置回写", retest: "自然复验",
  handoff_prepare: "准备原卡交接", handoff_pending: "交接待核", handoff_sent: "已在原卡投递", handoff_ack: "维护人签收",
  case_revision: "案例修订", reassign: "审计接收者更新",
};
const errors = {
  invalid_request: "提交的字段有误，请检查填写内容。",
  unauthenticated: "会话已失效，请重新登录。",
  forbidden_scope: "当前身份没有访问项目或执行此操作的权限。",
  not_found: "找不到此记录，或当前身份不可见。",
  input_conflict: "操作编号已绑定其他内容，请重新读取原记录。",
  revision_conflict: "记录已更新，关闭编辑窗口并重新读取后再提交。",
  request_in_progress: "请求仍在处理，请稍后刷新。",
  unavailable: "服务暂不可用，请稍后重试。",
  conflict: "记录已更新或操作不适用于当前状态，请重新读取。",
  invalid_response: "服务返回了无法读取的响应，请稍后重试。",
  connection: "无法连接服务，请检查网络后重试。",
};

function element(tag, content, className) {
  const node = document.createElement(tag);
  if (content !== undefined && content !== null) node.textContent = String(content);
  if (className) node.className = className;
  return node;
}

function button(label, action, primary = false) {
  const node = element("button", label, `button ${primary ? "primary" : "secondary"}`);
  node.type = "button";
  node.addEventListener("click", action);
  return node;
}

function notice(node, message, kind = "") {
  node.textContent = message || "";
  node.className = kind ? `notice ${kind}` : "notice";
  node.hidden = !message;
}

async function api(path, options = {}) {
  const init = {method: options.method || "GET", credentials: "same-origin", cache: "no-store"};
  if (options.signal) init.signal = options.signal;
  if (options.body !== undefined) {
    init.headers = {"Content-Type": "application/json"};
    init.body = JSON.stringify(options.body);
  }
  let response;
  try {
    response = await fetch(`./v2/${path}`, init);
  } catch {
    throw Object.assign(new Error(errors.connection), {code: "connection"});
  }
  if (response.ok && response.status === 204) return null;
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    const fallback = {400: "invalid_request", 401: "unauthenticated", 403: "forbidden_scope",
      404: "not_found", 409: "conflict", 422: "invalid_request", 503: "unavailable"}[response.status];
    const code = Object.hasOwn(errors, data?.error?.code) ? data.error.code : fallback;
    throw Object.assign(new Error(errors[code] || "服务暂不可用，请稍后重试。"), {code, status: response.status});
  }
  if (!data || typeof data !== "object") throw new Error(errors.invalid_response);
  return data;
}

function projectPath(suffix) {
  return `projects/${encodeURIComponent(state.project.project_id)}/${suffix}`;
}

function canReview() { return Boolean(state.callerScope && state.project?.permissions.includes("review")); }

function showError(error, node) {
  if (error.status === 401) showLogin(error.message);
  else notice(node, error.message, "error");
}

function showLogin(message = "") {
  state.callerScope = null;
  state.project = null;
  state.listVersion += 1;
  state.detailVersion += 1;
  state.detailKey = null;
  state.metricsVersion += 1;
  state.pollsVersion += 1;
  state.items = [];
  state.selected = null;
  state.groups = [];
  state.editor = null;
  state.batch = null;
  state.batchVersion += 1;
  state.batchSelected.clear();
  state.batchOperation = null;
  $("batch-result").replaceChildren();
  if ($("editor").open) $("editor").close();
  for (const id of ["rows", "detail", "project", "metric-grid", "metric-group", "editor-fields"]) {
    $(id).replaceChildren();
  }
  $("workspace").hidden = true;
  $("signout").hidden = true;
  $("login").hidden = false;
  notice($("poll-status"), "");
  notice($("global-status"), message, message ? "error" : "");
}

async function loadProjects() {
  notice($("global-status"), "正在读取已授权项目…");
  try {
    const {projects, caller_scope: callerScope} = await api("projects");
    if (!Array.isArray(projects)) throw new Error(errors.invalid_response);
    state.callerScope = typeof callerScope === "string" && callerScope.trim() ? callerScope : null;
    $("login").hidden = true;
    $("signout").hidden = false;
    const names = new Map();
    for (const {name} of projects) if (name) names.set(name, (names.get(name) || 0) + 1);
    $("project").replaceChildren(...projects.map(({name, project_id: id}) => {
      const caption = names.get(name) > 1 ? `${name}（${id}）` : name || id;
      return new Option(caption, id);
    }));
    if (!projects.length) {
      $("workspace").hidden = true;
      notice($("global-status"), "当前会话没有可访问的项目。");
      return;
    }
    notice($("global-status"), "");
    const change = () => {
      state.project = projects.find(({project_id}) => project_id === $("project").value);
      loadView();
    };
    $("project").onchange = change;
    $("workspace").hidden = false;
    change();
  } catch (error) {
    if (error.status === 401) showLogin();
    else {
      notice($("global-status"), error.message, "error");
      $("global-status").append(" ", button("重试", loadProjects));
    }
  }
}

function localDay(date) {
  return [date.getFullYear(), date.getMonth() + 1, date.getDate()]
    .map((part) => String(part).padStart(2, "0")).join("-");
}

function displayDate(value) {
  if (!value) return "未记录";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : new Intl.DateTimeFormat("zh-CN", {
    year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
  }).format(date);
}

function label(value) { return value ? (Object.hasOwn(textFor, value) ? textFor[value] : String(value)) : "未记录"; }

function empty(message) { return element("p", message, "empty"); }

function chip(value, accent) {
  const tone = accent || (["completed", "met", "pass", "passed", "approve"].includes(value) ? "ok"
    : ["priority", "fail", "failed", "not_met", "disapprove"].includes(value) ? "alert" : "wait");
  return element("span", label(value), `chip ${tone}`);
}

function references(values) {
  const list = element("ul", null, "refs");
  for (const value of values || []) {
    if (typeof value !== "string") continue;
    const row = element("li");
    let url;
    try { url = new URL(value); } catch { /* Display source IDs as text. */ }
    if (["http:", "https:"].includes(url?.protocol) && !url.username && !url.password) {
      const link = element("a", value);
      link.href = url.href;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      row.append(link);
    } else row.textContent = value;
    list.append(row);
  }
  return list.children.length ? list : element("p", "暂无出处");
}

function facts(rows) {
  const list = element("dl", null, "facts");
  for (const [name, value] of rows) {
    if (value === undefined || value === null || value === "") continue;
    const body = element("dd");
    body.append(value instanceof Node ? value : String(value));
    list.append(element("dt", name), body);
  }
  return list;
}

function section(title, ...parts) {
  const panel = element("section", null, "detail-section");
  panel.append(element("h4", title), ...parts);
  return panel;
}

function rawDetails(summary, value) {
  const panel = element("details");
  panel.append(element("summary", summary), element("pre", JSON.stringify(value, null, 2)));
  return panel;
}

async function loadMetrics(filters) {
  const version = ++state.metricsVersion;
  const query = new URLSearchParams();
  try {
    const start = new Date(`${filters.start}T00:00:00`);
    const end = new Date(`${filters.end}T00:00:00`);
    end.setDate(end.getDate() + 1);
    if (Number.isNaN(start.getTime()) || Number.isNaN(end.getTime()) || start >= end) {
      throw new Error("请选择有效的指标起止日期。");
    }
    query.set("start", start.toISOString());
    query.set("end", end.toISOString());
    if (filters.scene_query) query.set("scene_query", filters.scene_query);
    $("metric-group-label").hidden = true;
    $("metric-grid").replaceChildren(empty("正在计算指标…"));
    $("metrics-window").textContent = "";
    const data = await api(projectPath(`metrics?${query}`));
    if (version !== state.metricsVersion) return;
    state.groups = data.groups;
    if (!Array.isArray(state.groups)) throw new Error(errors.invalid_response);
    $("metrics-window").textContent = `${filters.start} 至 ${filters.end} · 已同步自然单元`;
    $("metric-group").replaceChildren(...state.groups.map((group, index) =>
      new Option(`${group.scene_id} / ${group.goal_id}`, String(index))));
    $("metric-group-label").hidden = state.groups.length <= 1;
    renderMetrics();
  } catch (error) {
    if (version !== state.metricsVersion) return;
    if (error.status === 401) showLogin(error.message);
    else $("metric-grid").replaceChildren(empty(error.message));
  }
}

function renderMetrics() {
  const group = state.groups[Number($("metric-group").value)];
  if (!group) {
    $("metric-grid").replaceChildren(empty("所选窗口暂无可统计的自然单元。"));
    return;
  }
  const percent = (part) => part.rate === null ? "—" : `${(part.rate * 100).toLocaleString("zh-CN", {maximumFractionDigits: 1})}%`;
  const fraction = (part) => `${part.numerator} / ${part.denominator}`;
  const efficiency = group.efficiency;
  const entries = [
    ["目标达成率", percent(group.target_attainment), `${fraction(group.target_attainment)} 已有结果的单元`],
    ["到期结果覆盖率", percent(group.result_coverage), `${fraction(group.result_coverage)} 到期单元`],
    ["待验单元", group.pending, `节点未核实 ${group.unknown_node} 笔`],
    ["决策耗时中位数", efficiency.median_seconds === null ? "—"
      : `${efficiency.median_seconds.toLocaleString("zh-CN", {maximumFractionDigits: 1})} 秒`, `${efficiency.sample_count} 笔样本`],
  ];
  $("metric-grid").replaceChildren(...entries.map(([name, value, note]) => {
    const metric = element("div", null, "metric");
    metric.append(element("span", name, "metric-name"), element("span", value, "metric-value"),
      element("span", note, "metric-note"));
    return metric;
  }));
}

function filtersFrom(id) {
  return Object.fromEntries([...new FormData($(id))].map(([key, value]) => [key, value.trim()]));
}

function loadView() {
  state.selected = null;
  state.detailKey = null;
  state.detailVersion += 1;
  $("return-to-records").hidden = true;
  $("detail").setAttribute("aria-busy", "false");
  $("detail").replaceChildren(empty(state.view === "registrations" ? "选择一笔登记查看详情。" : "选择一项审计，查看原意见和处置。"));
  $("registration-filters").hidden = state.view !== "registrations";
  $("review-status-filter").hidden = !canReview();
  if (!canReview()) $("registration-filters").elements.review_status.value = "";
  $("audit-filters").hidden = state.view !== "audits";
  $("ledger-title").textContent = state.view === "registrations" ? "决策登记" : "审计与重点";
  for (const tab of document.querySelectorAll("[data-view]")) {
    tab.setAttribute("aria-pressed", String(tab.dataset.view === state.view));
  }
  const metricFilters = filtersFrom("registration-filters");
  state.filters = state.view === "registrations" ? metricFilters : filtersFrom("audit-filters");
  loadBatchPreview();
  loadMetrics(metricFilters);
  loadPolls();
  loadRows();
}

const registrationFilters = ["scene_query", "sample_kind", "feedback_missing", "review_status"];

function updateBatchControls() {
  const total = state.batch?.items.length || 0;
  const count = state.batchSelected.size;
  const all = $("select-batch-all");
  const approve = $("approve-batch");
  all.checked = count > 0 && count === total;
  all.indeterminate = count > 0 && count < total;
  all.disabled = state.batchPending || !total;
  $("batch-total").textContent = state.batch ? `（${total} 条）` : "";
  approve.hidden = !count;
  approve.textContent = state.batchPending ? "正在认可…" : `批量认可（${count} 条）`;
  approve.disabled = state.batchPending || !count;
  for (const checkbox of $("rows").querySelectorAll("[data-batch-record]")) {
    const id = checkbox.dataset.batchRecord;
    checkbox.checked = state.batchSelected.has(id);
    const stale = state.batch?.revisions.get(id) !== Number(checkbox.dataset.revision);
    checkbox.disabled = state.batchPending || (stale && !checkbox.checked);
    checkbox.title = state.batch && stale ? "登记修订已变，重新应用筛选可选最新修订。" : "";
  }
}

function clearBatchFeedback() {
  $("batch-result").replaceChildren();
  notice($("batch-status"), "");
}

function resetBatch(preserveResult = false) {
  state.batchVersion += 1;
  state.batch = null;
  state.batchSelected.clear();
  state.batchOperation = null;
  if (!preserveResult) clearBatchFeedback();
  updateBatchControls();
}

async function loadBatchPreview(preserveResult = false) {
  resetBatch(preserveResult);
  const version = state.batchVersion;
  $("batch-panel").hidden = state.view !== "registrations" || !canReview();
  if ($("batch-panel").hidden) return;
  if (!preserveResult) notice($("batch-status"), "正在读取可选登记…");
  const query = new URLSearchParams();
  for (const key of registrationFilters) if (state.filters[key]) query.set(key, state.filters[key]);
  try {
    const preview = await api(projectPath(`batch-approvals?${query}`));
    if (version !== state.batchVersion) return;
    if (!Array.isArray(preview.items) || typeof preview.snapshot !== "string") throw new Error(errors.invalid_response);
    state.batch = {...preview, revisions: new Map(preview.items.map((item) => [item.registration_id, item.revision]))};
    if (!preserveResult) notice($("batch-status"), "");
    updateBatchControls();
  } catch (error) {
    if (version !== state.batchVersion) return;
    showError(error, $("batch-status"));
    if (error.status !== 401) $("batch-status").append(" ", button("重试", loadBatchPreview));
  }
}

function renderBatchResult(items) {
  const labels = {approved: "已认可", already_approved: "此前已认可", changed: "修订已变",
    unavailable: "记录不可用", superseded: "重试时意见已更新"};
  const counts = Object.fromEntries(Object.keys(labels).map((key) => [key, 0]));
  const list = element("ul");
  for (const item of items) {
    if (!Object.hasOwn(labels, item.status)) throw new Error(errors.invalid_response);
    counts[item.status] += 1;
    const entry = element("li", `${item.registration_id} · 修订 ${item.revision} · ${labels[item.status]}`);
    if (item.current_revision) entry.append(`（当前 ${item.current_revision}）`);
    if (item.audit_id) entry.append(" ", button("查看审计", () => navigateAudit(item.audit_id)));
    list.append(entry);
  }
  const details = element("details");
  details.append(element("summary", `本次认可 ${counts.approved} 条 · 此前已认可 ${counts.already_approved} 条 · ` +
    `修订已变 ${counts.changed} 条 · 不可用 ${counts.unavailable} 条` +
    (counts.superseded ? ` · 意见已更新 ${counts.superseded} 条` : "")), list);
  $("batch-result").replaceChildren(details);
  notice($("batch-status"), counts.approved ? "批量认可已处理。" : "本次没有新增认可，请查看处理结果。");
}

async function approveBatch() {
  if (state.batchPending || !state.batch || !state.batchSelected.size) return;
  const version = state.batchVersion;
  const project = state.project.project_id;
  const {items: targets, snapshot} = state.batch;
  const selected = targets.filter((item) => state.batchSelected.has(item.registration_id));
  state.batchOperation ||= crypto.randomUUID();
  const body = {items: targets, snapshot, selected, operation_id: state.batchOperation};
  state.batchPending = true;
  updateBatchControls();
  $("batch-result").replaceChildren();
  notice($("batch-status"), "正在保存批量认可…");
  try {
    const {items} = await api(projectPath("batch-approvals"), {
      method: "POST", body, signal: AbortSignal.timeout(30000),
    });
    if (version !== state.batchVersion) return;
    if (!Array.isArray(items)) throw new Error(errors.invalid_response);
    renderBatchResult(items);
    state.batchSelected.clear();
    state.batchOperation = null;
    const detail = $("my-registration-review");
    const opened = items.find((item) => item.registration_id === state.selected);
    reflectReviewResults(items);
    if (opened) {
      const [id, revision] = JSON.parse(state.detailKey || "[]");
      if (id && (!detail || (opened.status === "changed" && revision == null))) {
        state.detailKey = null;
        loadDetail(id, revision ?? undefined);
      } else if (detail?.dataset.registration === opened.registration_id
          && Number(detail.dataset.revision) === opened.revision && Object.hasOwn(opened, "review_opinion")) {
        refreshOwnReview(opened, project, false);
      }
    }
    if (document.activeElement === document.body) $("batch-result").querySelector("summary").focus();
  } catch (error) {
    if (version !== state.batchVersion) return;
    if (error.code === "connection") {
      notice($("batch-status"), "无法连接服务，未能确认保存结果。可重试同一批勾选。", "error");
    } else showError(error, $("batch-status"));
  } finally {
    state.batchPending = false;
    updateBatchControls();
  }
}

async function loadPolls() {
  const version = ++state.pollsVersion;
  notice($("poll-status"), "");
  if (state.view !== "audits") return;
  notice($("poll-status"), "正在读取 Dot 轮询记录…");
  try {
    const {latest, last_complete: complete} = await api(projectPath("polls"));
    if (version !== state.pollsVersion) return;
    const latestAt = latest?.finished_at || latest?.observed_at || latest?.started_at || latest?.created_at;
    const completeAt = complete?.finished_at || complete?.observed_at || complete?.started_at || complete?.created_at;
    if (!latestAt) {
      notice($("poll-status"), "暂无 Dot 轮询记录。单项签收状态见该事项详情。");
      return;
    }
    const completeScan = latest.audit_list_complete && latest.registration_list_complete;
    notice($("poll-status"), `最近轮询 ${displayDate(latestAt)}（${completeScan ? "完成" : "未完成"}） · ` +
      `最近完整扫描 ${completeAt ? displayDate(completeAt) : "无记录"} · 原卡待核 ${latest.multica_pending} 项`);
  } catch (error) {
    if (version !== state.pollsVersion) return;
    showError(error, $("poll-status"));
  }
}

async function loadRows(append = false, refill = 0) {
  const version = ++state.listVersion;
  const query = new URLSearchParams({limit: "30"});
  const keys = state.view === "registrations"
    ? registrationFilters : ["scene_query", "registration_id", "pending_only"];
  for (const key of keys) if (state.filters[key]) query.set(key, state.filters[key]);
  if (append) query.set("cursor", state.cursor);
  else if (!refill) {
    state.items = [];
    state.cursor = null;
    $("row-count").textContent = "";
    $("rows").replaceChildren(empty("正在读取记录…"));
  }
  $("more").disabled = true;
  if (!refill) $("more").hidden = !append;
  $("rows").setAttribute("aria-busy", "true");
  try {
    const loaded = [];
    let cursor;
    do {
      const page = await api(projectPath(`${state.view}?${query}`));
      if (version !== state.listVersion) return;
      if (!Array.isArray(page.items)) throw new Error(errors.invalid_response);
      if (page.next_cursor && query.get("cursor") === page.next_cursor) throw new Error(errors.invalid_response);
      loaded.push(...page.items);
      cursor = page.next_cursor;
      if (cursor) query.set("cursor", cursor);
    } while (refill && cursor && loaded.length < refill);
    if (append) state.items.push(...loaded);
    else state.items = loaded;
    state.cursor = cursor;
    renderRows();
  } catch (error) {
    if (version !== state.listVersion) return;
    if (error.status === 401) showLogin(error.message);
    else {
      const failure = empty(error.message);
      failure.append(" ", button("重试", () => loadRows(append, refill)));
      if (append || refill) $("rows").append(failure);
      else $("rows").replaceChildren(failure);
    }
  } finally {
    if (version === state.listVersion) {
      $("rows").setAttribute("aria-busy", "false");
      $("more").disabled = false;
    }
  }
}

function renderRows() {
  const scrollTop = $("rows").scrollTop;
  $("row-count").textContent = `已载入 ${state.items.length} 项`;
  $("more").hidden = !state.cursor;
  if (!state.items.length) {
    $("rows").replaceChildren(empty(state.view === "registrations" ? "没有符合条件的登记。" : "没有符合条件的审计事项。"));
    return;
  }
  const list = element("ul", null, "records");
  for (const item of state.items) {
    const audit = state.view === "audits";
    const id = audit ? item.audit_id : item.registration_id;
    const title = audit ? item.claim?.statement || item.registration_id : item.scene_id;
    const subtitle = audit ? `${item.registration_id} · ${id}` : `${item.subject_ref.task_id} · ${item.registration_id}`;
    const row = element("li");
    const control = element("button", null, "record");
    control.type = "button";
    control.dataset.record = id;
    control.setAttribute("aria-current", String(id === state.selected));
    const left = element("span");
    left.append(element("strong", title), element("small", subtitle, "record-code"));
    const right = element("span", null, "record-end");
    const due = item.outstanding_events?.some((event) => event.due);
    const badges = element("span", null, "record-state");
    badges.append(audit ? chip(auditStatus(item)) : chip(item.decision.path, "wait"));
    if (!audit && due) badges.append(chip("到期待补", "alert"));
    if (!audit && canReview()) {
      const review = element("span");
      review.dataset.reviewStatus = "";
      review.append(reviewChip(item.review_opinion));
      badges.append(review);
    }
    right.append(badges,
      element("small", audit ? `审计修订 ${item.revision}` : displayDate(item.registered_at)));
    control.append(left, right);
    control.addEventListener("click", () => {
      const detail = $("my-registration-review");
      if (!audit && detail?.dataset.registration === id && Number(detail.dataset.revision) !== item.revision) {
        state.detailKey = null;
      }
      loadDetail(id, undefined, true);
    });
    if (!audit && canReview()) {
      row.className = "selectable-record";
      const checkbox = element("input");
      checkbox.type = "checkbox";
      checkbox.dataset.batchRecord = id;
      checkbox.dataset.revision = item.revision;
      checkbox.setAttribute("aria-label", `勾选登记 ${id} · ${title}`);
      checkbox.addEventListener("change", () => {
        if (checkbox.checked) state.batchSelected.add(id);
        else state.batchSelected.delete(id);
        state.batchOperation = null;
        clearBatchFeedback();
        updateBatchControls();
      });
      const selection = element("label", null, "batch-check record-select");
      selection.append(checkbox);
      row.append(selection);
    }
    row.append(control);
    list.append(row);
  }
  $("rows").replaceChildren(list);
  $("rows").scrollTop = scrollTop;
  updateBatchControls();
}

function reviewChip(opinion) {
  if (opinion === "approve") return chip("已认可", "ok");
  if (opinion === "disapprove") return chip("不认可", "alert");
  return chip("未复核", "wait");
}

function reviewDetail(record) {
  const detail = section("我的复核", facts([
    ["状态", reviewChip(record.review_opinion)],
    ["异议", element("span", record.review_reason || "未填写", "review-reason")],
  ]));
  detail.id = "my-registration-review";
  detail.dataset.registration = record.registration_id;
  detail.dataset.revision = record.revision;
  return detail;
}

function reflectReviewResults(results) {
  const originalSize = state.items.length;
  const reviewFilter = state.filters.review_status;
  const updates = new Map(results.filter((item) => Object.hasOwn(item, "review_opinion"))
    .map((item) => [item.registration_id, item]));
  const rows = new Map([...$("rows").querySelectorAll("[data-record]")].map((row) => [row.dataset.record, row]));
  for (const item of state.items) {
    const result = updates.get(item.registration_id);
    if (!result || item.revision !== result.revision) continue;
    item.review_opinion = result.review_opinion;
    rows.get(item.registration_id)?.querySelector("[data-review-status]")?.replaceChildren(reviewChip(result.review_opinion));
  }
  const changed = results.some((item) => item.status === "changed");
  if (!changed && !(reviewFilter && updates.size)) return;
  if (reviewFilter) {
    state.items = state.items.filter((item) => item.review_opinion === reviewFilter);
    renderRows();
  }
  loadBatchPreview(true);
  loadRows(false, Math.max(30, originalSize));
}

async function refreshOwnReview(registration, project, reflectRows = true) {
  const id = registration.registration_id;
  const revision = registration.revision;
  if (state.view !== "registrations" || state.project?.project_id !== project) return;
  const detailVersion = state.detailVersion;
  const filterVersion = state.batchVersion;
  try {
    const record = await api(projectPath(`registrations/${encodeURIComponent(id)}?revision=${revision}`));
    if (state.view !== "registrations" || state.project?.project_id !== project) return;
    const section = $("my-registration-review");
    if (detailVersion === state.detailVersion &&
        section?.dataset.registration === id && Number(section.dataset.revision) === revision) {
      section.replaceWith(reviewDetail(record));
    }
    if (reflectRows && filterVersion === state.batchVersion) reflectReviewResults([record]);
    return record;
  } catch (error) {
    if (state.view !== "registrations" || state.project?.project_id !== project) return;
    if (detailVersion === state.detailVersion) state.detailKey = null;
    notice($("global-status"), "意见已保存，当前复核状态暂未读回。", "error");
  }
}

function revealMobileDetail() {
  if (!matchMedia("(max-width: 850px)").matches) return;
  $("dossier-title").focus({preventScroll: true});
  $("detail").closest(".dossier").scrollIntoView({block: "start"});
}

async function loadDetail(id, revision, reveal = false) {
  const key = JSON.stringify([id, revision]);
  const detail = $("detail");
  if (key === state.detailKey && (reveal || detail.getAttribute("aria-busy") === "true")) {
    if (reveal && detail.getAttribute("aria-busy") === "false") revealMobileDetail();
    return;
  }
  state.detailKey = key;
  const version = ++state.detailVersion;
  state.selected = id;
  $("return-to-records").hidden = false;
  for (const row of $("rows").querySelectorAll("[data-record]")) {
    row.setAttribute("aria-current", String(row.dataset.record === id));
  }
  detail.setAttribute("aria-busy", "true");
  detail.replaceChildren(empty("正在读取详情…"));
  detail.scrollTop = 0;
  try {
    const suffix = `${state.view}/${encodeURIComponent(id)}${revision ? `?revision=${revision}` : ""}`;
    const record = await api(projectPath(suffix));
    if (version !== state.detailVersion) return;
    if (state.view === "registrations") renderRegistration(record);
    else renderAudit(record);
  } catch (error) {
    if (version !== state.detailVersion) return;
    state.detailKey = null;
    if (error.status === 401) showLogin(error.message);
    else {
      const failure = empty(error.message);
      failure.append(" ", button("重试", () => loadDetail(id, revision)));
      detail.replaceChildren(failure);
    }
  } finally {
    if (version === state.detailVersion) {
      detail.setAttribute("aria-busy", "false");
      if (reveal) revealMobileDetail();
    }
  }
}

function title(titleText, context, code) {
  const head = element("div", null, "detail-title");
  head.append(element("span", context, "detail-label"), element("h3", titleText),
    element("span", code, "record-code"));
  return head;
}

function field({name, label: caption, type = "text", value = "", required = true, readOnly = false, options, min, max,
  maxLength}) {
  const wrap = element("label", caption);
  const input = element(type === "textarea" || type === "select" ? type : "input");
  input.name = name;
  if (input.tagName === "INPUT") input.type = type;
  if (min !== undefined) input.min = String(min);
  if (max !== undefined) input.max = String(max);
  if (maxLength !== undefined) input.maxLength = maxLength;
  if (options) input.append(...options.map(([id, caption]) => new Option(caption, id)));
  input.value = value;
  input.required = required;
  input.readOnly = readOnly;
  wrap.append(input);
  return wrap;
}

function recordFormHeading(titleText, fields, action) {
  const form = element("form", null, "inline-fields");
  form.setAttribute("aria-label", titleText);
  const submit = element("button", "读取版本", "button secondary");
  submit.type = "submit";
  form.append(...fields.map(field), submit);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    action(new FormData(form));
  });
  return form;
}

function registrationOpinion(registration, opinion) {
  if (state.batchPending) {
    notice($("global-status"), "批量认可正在保存，请等待回执。");
    return;
  }
  const project = state.project.project_id;
  openEditor(`${label(opinion)}这次决策`, "保存意见", [
    {name: "reason", label: "异议", type: "textarea", required: opinion === "disapprove", maxLength: 4000},
  ], projectPath("audits"), (values) => {
    const reason = values.reason.trim();
    if (opinion === "disapprove" && !reason) throw new Error("不认可时请填写异议。");
    return {registration_id: registration.registration_id, seen_revision: registration.revision,
      source: "human", opinion, reason};
  }, async (audit) => {
    const refreshed = await refreshOwnReview(registration, project);
    if (refreshed) $("global-status").append(" ", button("查看审计", () => navigateAudit(audit.audit_id)));
  }, crypto.randomUUID());
}

function navigateAudit(auditId, registrationId = "") {
  $("audit-filters").elements.registration_id.value = registrationId;
  $("audit-filters").elements.scene_query.value = "";
  state.view = "audits";
  loadView();
  if (auditId) loadDetail(auditId, undefined, true);
}

function navigateRegistration(registrationId, revision) {
  state.view = "registrations";
  loadView();
  loadDetail(registrationId, revision, true);
}

function eventReferences(value) {
  return (value || []).map((record) => `${label(record.kind)} · ${record.event_id}${
    record.receipt_id ? ` · 回执 ${record.receipt_id} · 修订 ${record.revision}` : ""}${
    record.due ? " · 到期待补" : ""}`);
}

function renderRegistration(record) {
  const {subject_ref: subject, goal, rule, node, application, result, decision} = record;
  const candidateName = (id) => record.candidates.find((choice) => choice.candidate_id === id)?.description || id;
  const actions = element("div", null, "actions");
  actions.append(button("查看关联审计", () => navigateAudit(null, record.registration_id)));
  if (canReview()) actions.append(button("认可", () => registrationOpinion(record, "approve"), true),
    button("不认可", () => registrationOpinion(record, "disapprove")));
  const history = recordFormHeading("读取登记修订", [
    {name: "revision", label: "查看修订", type: "number", value: String(record.revision), min: 1},
  ], (values) => loadDetail(record.registration_id, Number(values.get("revision"))));
  const candidates = element("div");
  if (!record.candidates.length) candidates.append(element("p", "本次登记暂无候选。"));
  for (const candidate of record.candidates) {
    const item = element("div", null, "candidate");
    item.append(element("strong", candidate.description),
      chip(candidate.eligible ? "可选" : "已排除", candidate.eligible ? "ok" : "wait"));
    if (candidate.reason) item.append(element("p", candidate.reason));
    candidates.append(item);
  }
  const outputs = [
    title(record.scene_id, `${label(record.sample_kind)} · 登记修订 ${record.revision}`, record.registration_id),
    facts([["原任务", subject.task_id], ["工作单元", subject.unit_id], ["责任人", record.assignee],
      ["产物版本", record.artifact_version], ["登记时间", displayDate(record.registered_at)]]),
    actions,
    ...(canReview() ? [reviewDetail(record)] : []),
    section("目标与判断", facts([["事前目标", goal.criterion], ["判断路径", chip(decision.path)],
      ["推荐候选", candidateName(decision.selected_candidate_id) || "未形成建议"],
      ["实际采用", candidateName(application?.effective_candidate_id) || "未确认"],
      ["目标结果", chip(result?.outcome || "unknown")], ["原决定", decision.decision_id]]),
    record.missing_evidence.length ? facts([["缺少证据", references(record.missing_evidence)]]) : element("span")),
    section("候选与过滤依据", candidates),
    section("原件与规则", facts([["规则仓库", rule.repository], ["规则提交", rule.commit],
      ["适用条款", rule.clause_ids.join("、")], ["验收节点", node.node_id],
      ["复查条件", node.recheck_condition], ["节点实际到达", displayDate(node.reached_at)],
      ["原线程父评论", record.origin?.parent_comment_id],
      ["重新检查时间", node.recheck_at ? displayDate(node.recheck_at) : null]]),
    references([...record.evidence_refs, ...node.evidence_refs, ...(application?.evidence_refs || []),
      ...(result?.evidence_refs || [])])),
    section("反馈回执", facts([["已确认", references(eventReferences(record.accepted_feedback))],
      ["应收未确认", references(eventReferences(record.outstanding_events))]])),
    section("登记历史", history, button("读取最新修订", () => loadDetail(record.registration_id)),
      ...(record.previous_registration_id ? [button("查看上笔关联登记",
        () => loadDetail(record.previous_registration_id))] : [])),
  ];
  if (record.case_refs?.length) outputs.push(section("采用的历史案例", ...record.case_refs.map((item) =>
    facts([["案例", `${item.bank_id} / ${item.document_id}`], ["审计修订", `${item.audit_id} · ${item.audit_revision}`],
      ["实际作用", item.applied_effect], ["出处", references(item.evidence_refs)]]))));
  if (record.retest_links?.length) outputs.push(section("关联复验", ...record.retest_links.map((item) =>
    facts([["原审计", button(item.audit_id, () => navigateAudit(item.audit_id))],
      ["命中条件", item.triggered ? "已命中" : "未命中"], ["出处", references(item.evidence_refs)]]))));
  $("detail").replaceChildren(...outputs);
}

function lines(value) { return value.split("\n").map((line) => line.trim()).filter(Boolean); }

function openEditor(titleText, submitText, fields, path, makeBody, afterSave, operationKey = null) {
  state.editor = {path, makeBody, afterSave, operationKey};
  $("editor-title").textContent = titleText;
  $("save-editor").textContent = submitText;
  $("editor-fields").replaceChildren(...fields.map(field));
  notice($("editor-status"), "");
  $("editor").showModal();
}

async function submitEditor(event) {
  event.preventDefault();
  const editor = state.editor;
  if (!editor || $("save-editor").disabled) return;
  $("save-editor").disabled = true;
  $("close-editor").disabled = true;
  notice($("editor-status"), "正在保存…");
  try {
    const body = editor.makeBody(filtersFrom("editor-form"));
    // The same exact revision and operation survive an interrupted response without browser storage.
    const identity = editor.operationKey ? [editor.path, body, editor.operationKey] : [editor.path, body];
    const signature = new TextEncoder().encode(JSON.stringify(identity));
    const digest = await crypto.subtle.digest("SHA-256", signature);
    const operation_id = "web-" + [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
    const result = await api(editor.path, {method: "POST", body: {...body, operation_id}});
    $("editor").close();
    notice($("global-status"), "已保存。", "success");
    await editor.afterSave(result);
  } catch (error) {
    showError(error, $("editor-status"));
  } finally {
    $("save-editor").disabled = false;
    $("close-editor").disabled = false;
  }
}

function dispositionDetails(disposition) {
  return facts([["处置", chip(disposition.mode)], ["适用范围", disposition.scope],
    ["理由", disposition.reason], ["处置版本", disposition.revision], ["出处", references(disposition.evidence_refs)]]);
}

const evidenceField = {name: "evidence_refs", label: "出处（每行一条）", type: "textarea"};

function auditAction(record, action, heading, submit, fields, makeData) {
  openEditor(heading, submit, fields, projectPath(`audits/${encodeURIComponent(record.audit_id)}`), (values) => ({
    expected_revision: record.revision, action, data: makeData(values),
  }), (saved) => {
    loadRows();
    state.selected = saved.audit_id;
    renderAudit(saved);
  });
}

function priorityAction(record, priority) {
  const controls = element("div", null, "actions");
  if (!canReview() || priority.resolution || record.status !== "priority") return controls;
  const {proposal, opinions} = priority;
  if (typeof proposal.scope !== "string" || !proposal.scope.trim()) {
    controls.append(element("p", "处置范围待核实。"));
    return controls;
  }
  if (!priority.claimed_by) {
    controls.append(button("接手重点待办", () => auditAction(record, "priority_claim", "接手重点待办",
      "确认接手", [], () => ({})), true));
    return controls;
  }
  if (priority.claimed_by !== state.callerScope) {
    controls.append(element("p", "当前由已接手的审阅人处理。"));
    return controls;
  }
  const current = opinions.at(-1);
  if (!current) {
    for (const opinion of ["approve", "disapprove"]) {
      const heading = `${label(opinion)}终审处置`;
      controls.append(button(heading, () => auditAction(record, "final_opinion", heading, "提交终审意见", [
        {name: "scope", label: "适用范围", value: proposal.scope, readOnly: true},
        {name: "reason", label: "理由或具体争议", type: "textarea"},
        {...evidenceField, value: proposal.evidence_refs.join("\n")},
      ], (values) => ({seen_disposition_revision: proposal.revision, opinion, scope: values.scope,
        reason: values.reason, evidence_refs: lines(values.evidence_refs)})), opinion === "approve"));
    }
  } else if (current.opinion === "disapprove" && current.reply) {
    controls.append(button("确定最终处置", () => auditAction(record, "final_resolve", "确定最终处置",
      "保存最终处置", [
        {name: "mode", label: "处置方式", type: "select", value: proposal.mode,
          options: [["archive", "有据留档"], ["remediate", "整改复验"]]},
        {name: "scope", label: "适用范围", value: proposal.scope, readOnly: true},
        {name: "reason", label: "最终依据", type: "textarea"},
        {...evidenceField, value: proposal.evidence_refs.join("\n")},
      ], (values) => ({opinion_id: current.opinion_id, seen_disposition_revision: proposal.revision,
        mode: values.mode, scope: values.scope, reason: values.reason, evidence_refs: lines(values.evidence_refs)})), true));
  } else if (current.opinion === "disapprove") controls.append(element("p", "等待 Dot 沿同一条异议查证并答复。"));
  return controls;
}

function prioritySection(record) {
  const priority = record.priority;
  const {proposal, opinions, resolution} = priority;
  const blocks = [facts([["重点编号", priority.priority_id], ["接手人", priority.claimed_by || "待接手"],
    ["接手时间", priority.claimed_at ? displayDate(priority.claimed_at) : null]])];
  if (proposal) blocks.push(dispositionDetails(proposal), priorityAction(record, priority));
  for (const opinion of opinions) {
    const entry = element("div", null, "phase");
    entry.append(facts([["意见", chip(opinion.opinion)], ["意见人", opinion.author],
      ["所见处置版本", opinion.seen_disposition_revision], ["时间", displayDate(opinion.created_at)],
      ["范围", opinion.scope], ["理由", opinion.reason], ["出处", references(opinion.evidence_refs)]]));
    if (opinion.reply) entry.append(findingDetails("Dot 对终审异议的答复", opinion.reply));
    blocks.push(entry);
  }
  if (resolution) {
    const final = element("div", null, "phase");
    final.append(element("strong", "同项最终处置"), dispositionDetails(resolution),
      facts([["确定人", resolution.author], ["原意见", resolution.opinion_id],
        ["时间", displayDate(resolution.created_at)]]));
    blocks.push(final);
  }
  return section("终审重点人工处置", ...blocks);
}

function roundsSection(rounds) {
  const strip = element("div", null, "rounds");
  for (const [index, name] of ["一审", "二审", "终审"].entries()) {
    const round = rounds.find((item) => item.round === index + 1);
    const cell = element("div", null, "round");
    cell.append(element("strong", name), element("br"), chip(round?.review?.verdict || (round ? "待回件" : "未送审")));
    if (round) {
      const details = element("details");
      details.append(element("summary", "本轮出处"), facts([["候选版本", round.candidate_version],
        ["改动", round.changes], ["审阅人", round.review?.author], ["结论", round.review?.reason]]),
      references([...round.evidence_refs, round.receipt.source_ref, ...(round.review?.evidence_refs || [])]));
      cell.append(details);
    }
    strip.append(cell);
  }
  return section("正式送审记录", strip);
}

function timelineSection(events) {
  const list = element("ol", null, "timeline");
  for (const event of events.slice().reverse()) {
    const item = element("li");
    item.append(element("strong", label(event.action)), element("small",
      `审计修订 ${event.revision} · ${event.actor} · ${displayDate(event.created_at)}`));
    if (event.data && Object.keys(event.data).length) item.append(rawDetails("回件及出处", event.data));
    list.append(item);
  }
  return section("意见修订与处置历史", list.children.length ? list : element("p", "暂无后续修订。"));
}

function findingDetails(heading, finding) {
  const entry = element("div", null, "phase");
  entry.append(element("strong", heading), facts([["结论", finding.outcome ? chip(finding.outcome) : null],
    ["作者", finding.author], ["时间", displayDate(finding.created_at)], ["范围", finding.scope],
    ["依据", finding.reason], ["出处", references([...finding.evidence_refs, finding.receipt?.source_ref])]]));
  return entry;
}

function auditStatus(record) {
  return record.status === "waiting_claim" && !record.assigned_to && !record.audit_route
    ? "waiting_assignment" : record.status;
}

function renderAudit(record) {
  const actions = element("div", null, "actions");
  actions.append(button("查看当时登记版本", () => navigateRegistration(record.registration_id, record.seen_revision)));
  const claim = record.claim;
  const route = record.audit_route;
  const sections = [
    title(claim.statement, `${claim.step} · 审计修订 ${record.revision}`, record.audit_id),
    facts([["审计状态", chip(auditStatus(record))], ["登记编号", record.registration_id],
      ["所见登记版本", record.seen_revision], ["审计来源", record.source === "sample" ? "Dot 主动选案" : "人工复核"],
      ["审计接收者", record.assigned_to || "待指派"],
      ["当前指派规则", route ? `${route.caller_scope} · ${route.source === "workspace_default" ? "工作区默认" : "项目专属"}` : null],
      ["待改派", record.reassignment_required ? "接收者由复核人改派" : null],
      ["Dot 签收时间", record.claimed_at ? displayDate(record.claimed_at) : (record.assigned_to ? "待签收" : null)]]),
    actions,
    section("原主张与出处", facts([["范围", claim.scope], ["出处", references(claim.evidence_refs)]])),
    roundsSection(record.submissions || []),
  ];
  if (record.opinions.length) sections.splice(4, 0, section("审阅意见", ...record.opinions.map((opinion) => {
    const entry = element("div", null, "phase");
    entry.append(facts([["意见", chip(opinion.opinion)], ["提交人", opinion.author],
      ["所见登记版本", opinion.seen_revision], ["提出时间", displayDate(opinion.created_at)], ["异议", opinion.reason || "未填写"],
      ["签收", opinion.claimed_by || (record.assigned_to ? "待签收" : "待指派")]]));
    if (opinion.reply) entry.append(findingDetails("Dot 对这条意见的答复", opinion.reply));
    return entry;
  })));
  if (record.priority) sections.push(prioritySection(record));
  if (record.evidence_request) sections.push(section("待补证", facts([
    ["缺项", record.evidence_request.missing.join("、")], ["接续人", record.evidence_request.owner],
    ["复查条件", record.evidence_request.review_condition], ["出处", references(record.evidence_request.evidence_refs)],
  ])));
  if (record.disposition) sections.push(section("原卡处置回写", dispositionDetails(record.disposition),
    facts([["生效提交", record.disposition.rule_commit], ["触发条件", record.disposition.trigger_condition],
      ["复验标准", record.disposition.success_criterion], ["预期动作", record.disposition.expected_action],
      ["原卡回执", references([record.disposition.receipt?.source_ref])]])));
  const retests = record.retest || [];
  if (retests.length) sections.push(section("复验历史", ...retests.map((retest) =>
    facts([["新登记", retest.registration_id ? button(retest.registration_id, () =>
      navigateRegistration(retest.registration_id, retest.seen_revision)) : null],
    ["核验结果", chip(retest.outcome || retest.status || "unknown")], ["范围", retest.scope],
    ["时间", displayDate(retest.created_at)], ["出处", references([...retest.evidence_refs, retest.receipt?.source_ref])]]))));
  if (record.completion) sections.push(section("销项依据", findingDetails("已在同一审计事项销项", record.completion)));
  sections.push(timelineSection(record.events || []));
  $("detail").replaceChildren(...sections);
}

$("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = $("token");
  const submit = $("login-form").querySelector("button[type=submit]");
  submit.disabled = true;
  notice($("global-status"), "正在登录…");
  try {
    await api("session", {method: "POST", body: {token: input.value}});
    await loadProjects();
  } catch (error) {
    notice($("global-status"), error.status === 401 ? "登录令牌无效或已过期。" : error.message, "error");
  } finally {
    input.value = "";
    submit.disabled = false;
  }
});

$("signout").addEventListener("click", async () => {
  try { await api("session", {method: "DELETE"}); showLogin(); }
  catch (error) { showError(error, $("global-status")); }
});

for (const tab of document.querySelectorAll("[data-view]")) {
  tab.addEventListener("click", () => {
    state.view = tab.dataset.view;
    loadView();
  });
}
for (const id of ["registration-filters", "audit-filters"]) {
  $(id).addEventListener("submit", (event) => {
    event.preventDefault();
    loadView();
  });
}
$("more").addEventListener("click", () => loadRows(true));
$("return-to-records").addEventListener("click", () => {
  const active = $("rows").querySelector('[aria-current="true"]') || $("ledger-title");
  active.focus({preventScroll: true});
  active.scrollIntoView({block: "center"});
});
$("approve-batch").addEventListener("click", approveBatch);
$("select-batch-all").addEventListener("change", (event) => {
  state.batchSelected = new Set(event.target.checked ? state.batch.revisions.keys() : []);
  state.batchOperation = null;
  clearBatchFeedback();
  updateBatchControls();
});
$("registration-filters").addEventListener("input", (event) => {
  if (!registrationFilters.includes(event.target.name)) return;
  resetBatch();
  if (canReview()) notice($("batch-status"), "筛选条件已修改，请先应用筛选。");
});
$("metric-group").addEventListener("change", renderMetrics);
$("editor-form").addEventListener("submit", submitEditor);
$("editor").addEventListener("cancel", (event) => {
  if ($("save-editor").disabled) event.preventDefault();
});
$("close-editor").addEventListener("click", () => $("editor").close());
const end = new Date();
const start = new Date(end);
start.setDate(start.getDate() - 29);
$("registration-filters").elements.start.value = localDay(start);
$("registration-filters").elements.end.value = localDay(end);
loadProjects();
