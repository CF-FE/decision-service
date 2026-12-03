"use strict";

const $ = (id) => document.getElementById(id);
const state = {
  callerScope: null, project: null, view: "registrations", filters: {}, items: [], cursor: null,
  selected: null, listVersion: 0, detailVersion: 0, detailKey: null, metricsVersion: 0,
  pollsVersion: 0, groups: [], editor: null, projects: [], archiveProject: null, auditProject: null,
  selectedProject: null, archiveAsOf: null, archiveTimer: null, archiveRefreshDue: false, filtersDirty: false,
  registrationFilters: {registrations: {sample_kind: "natural"}, archive: {}},
  relatedAudit: null,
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

function registrationView() { return state.view !== "audits"; }

function workingProject() {
  if (state.view === "archive") return state.archiveProject;
  return state.view === "audits" ? state.auditProject || state.project : state.project;
}

function projectPath(suffix, project = workingProject()?.project_id) {
  return `projects/${encodeURIComponent(project)}/${suffix}`;
}

function canReview(project = workingProject()?.project_id) {
  return Boolean(state.callerScope && state.projects.find((item) => item.project_id === project)
    ?.permissions.includes("review"));
}

function readableProjects() {
  return state.projects.filter(({permissions}) => permissions.includes("read") || permissions.includes("audit"));
}

function projectCaption(projectId) {
  return [...$("project").options].find((option) => option.value === projectId)?.text || projectId;
}

function showError(error, node) {
  if (error.status === 401) showLogin(error.message);
  else notice(node, error.message, "error");
}

function showLogin(message = "") {
  if (state.editor?.related) closeEditor(false);
  state.callerScope = null;
  state.project = null;
  state.view = "registrations";
  state.projects = [];
  state.filters = {};
  state.registrationFilters = {registrations: {sample_kind: "natural"}, archive: {}};
  $("audit-filters").reset();
  resetMetricDates();
  state.archiveProject = null;
  state.auditProject = null;
  state.archiveAsOf = null;
  state.archiveRefreshDue = false;
  clearTimeout(state.archiveTimer);
  state.listVersion += 1;
  state.detailVersion += 1;
  state.detailKey = null;
  state.metricsVersion += 1;
  state.pollsVersion += 1;
  state.items = [];
  state.selected = null;
  state.selectedProject = null;
  state.groups = [];
  state.editor = null;
  state.batch = null;
  state.batchVersion += 1;
  state.batchSelected.clear();
  state.batchOperation = null;
  $("batch-result").replaceChildren();
  state.relatedAudit = null;
  if ($("related-audit").open) $("related-audit").close();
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
    state.projects = projects;
    state.callerScope = typeof callerScope === "string" && callerScope.trim() ? callerScope : null;
    $("login").hidden = true;
    $("signout").hidden = false;
    const names = new Map();
    for (const {name} of projects) if (name) names.set(name, (names.get(name) || 0) + 1);
    $("project").replaceChildren(...projects.map(({name, project_id: id}) => {
      const caption = names.get(name) > 1 ? `${name}（${id}）` : name || id;
      return new Option(caption, id);
    }));
    $("archive-project").replaceChildren(new Option("全部可查看项目", ""),
      ...readableProjects().map(({project_id: id}) => new Option(projectCaption(id), id)));
    $("archive-project").value = state.archiveProject?.project_id || "";
    if (!projects.length) {
      $("workspace").hidden = true;
      notice($("global-status"), "当前会话没有可访问的项目。");
      return;
    }
    notice($("global-status"), "");
    const change = () => {
      state.project = projects.find(({project_id}) => project_id === $("project").value);
      state.auditProject = null;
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

function resetMetricDates() {
  const end = new Date();
  const start = new Date(end);
  start.setDate(start.getDate() - 29);
  $("registration-filters").elements.start.value = localDay(start);
  $("registration-filters").elements.end.value = localDay(end);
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

function outcomeChip(status) {
  const labels = {pending: "待核验", undetermined: "无法判定", conflict: "结果冲突", no_result: "暂无结果"};
  if (status === "conflict") return chip(labels.conflict, "alert");
  return chip(labels[status] || status);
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

function detailDisclosure(title, ...parts) {
  const panel = element("details", null, "detail-section detail-disclosure");
  panel.append(element("summary", title), ...parts);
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
    const data = await api(projectPath(`metrics?${query}`, state.project.project_id));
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

function loadView(applyFilters = false) {
  const archived = state.view === "archive";
  const registrations = registrationView();
  state.selected = null;
  state.selectedProject = null;
  state.detailKey = null;
  state.detailVersion += 1;
  state.filtersDirty = false;
  $("return-to-records").hidden = true;
  $("detail").setAttribute("aria-busy", "false");
  $("detail").replaceChildren(empty(registrations ? "选择一笔登记查看详情。" : "选择一项审计，查看原意见和处置。"));
  $("project-label").hidden = archived;
  $("project").hidden = archived;
  if (!archived) $("project").value = workingProject().project_id;
  $("archive-project-filter").hidden = !archived;
  for (const date of document.querySelectorAll("[data-metric-date]")) {
    date.hidden = archived;
    date.querySelector("input").disabled = archived;
  }
  $("registration-filters").hidden = !registrations;
  $("review-status-filter").hidden = archived && !workingProject()
    ? !readableProjects().some(({project_id: id}) => canReview(id)) : !canReview();
  if (registrations && !applyFilters) {
    for (const name of registrationFilters) {
      $("registration-filters").elements[name].value = state.registrationFilters[state.view][name] || "";
    }
  }
  if ($("review-status-filter").hidden) $("registration-filters").elements.review_status.value = "";
  $("audit-filters").hidden = registrations;
  $("batch-panel").hidden = !registrations || !canReview();
  $("archive-batch-hint").hidden = !archived || Boolean(workingProject()) || $("review-status-filter").hidden;
  $("metrics").hidden = archived;
  $("ledger-title").textContent = archived ? "已归档" : registrations ? "决策登记" : "审计与重点";
  for (const tab of document.querySelectorAll("[data-view]")) {
    tab.setAttribute("aria-pressed", String(tab.dataset.view === state.view));
  }
  const metricFilters = filtersFrom("registration-filters");
  if (registrations && applyFilters) {
    state.registrationFilters[state.view] = Object.fromEntries(registrationFilters.map((name) => [name, metricFilters[name]]));
  }
  state.filters = registrations ? metricFilters : filtersFrom("audit-filters");
  if (!archived) loadMetrics(metricFilters);
  else state.metricsVersion += 1;
  loadPolls();
  loadRows();
}

const registrationFilters = ["scene_query", "sample_kind", "feedback_missing", "review_status", "outcome_status"];

function updateBatchControls() {
  const total = state.batch?.items.length || 0;
  const count = state.batchSelected.size;
  const all = $("select-batch-all");
  const approve = $("approve-batch");
  all.checked = count > 0 && count === total;
  all.indeterminate = count > 0 && count < total;
  all.disabled = state.batchPending || !total;
  $("batch-scope").hidden = !count;
  if (count) {
    $("batch-scope").textContent = `${projectCaption(workingProject().project_id)} · ${state.view === "archive" ? "已归档" : "最近 7 天"}`;
  }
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
  if (state.filtersDirty || !state.archiveAsOf) return;
  const version = state.batchVersion;
  $("batch-panel").hidden = !registrationView() || !canReview();
  if ($("batch-panel").hidden) return;
  if (!preserveResult) notice($("batch-status"), "正在读取可选登记…");
  const archiveScope = state.view === "archive" ? "archived" : "current";
  const query = new URLSearchParams({archive_scope: archiveScope, archive_as_of: state.archiveAsOf});
  for (const key of registrationFilters) if (state.filters[key]) query.set(key, state.filters[key]);
  try {
    const preview = await api(projectPath(`batch-approvals?${query}`));
    if (version !== state.batchVersion) return;
    if (!Array.isArray(preview.items) || typeof preview.snapshot !== "string" || preview.archive_scope !== archiveScope
        || (preview.outcome_status || "") !== (state.filters.outcome_status || "")) {
      throw new Error(errors.invalid_response);
    }
    state.batch = {...preview, revisions: new Map(preview.items.map((item) => [item.registration_id, item.revision]))};
    if (!preserveResult) notice($("batch-status"), "");
    updateBatchControls();
  } catch (error) {
    if (version !== state.batchVersion) return;
    showError(error, $("batch-status"));
    if (error.status !== 401) $("batch-status").append(" ", button("重试", loadBatchPreview));
  }
}

function renderBatchResult(items, project) {
  const labels = {approved: "已认可", already_approved: "此前已认可", changed: "修订已变",
    unavailable: "记录不可用", superseded: "重试时意见已更新", scope_changed: "归档范围已变",
    outcome_changed: "目标结果已变"};
  const counts = Object.fromEntries(Object.keys(labels).map((key) => [key, 0]));
  const list = element("ul");
  for (const item of items) {
    if (!Object.hasOwn(labels, item.status)) throw new Error(errors.invalid_response);
    counts[item.status] += 1;
    const entry = element("li", `${item.registration_id} · 修订 ${item.revision} · ${labels[item.status]}`);
    if (item.current_revision) entry.append(`（当前 ${item.current_revision}）`);
    if (item.audit_id) entry.append(" ", button("查看审计", () => navigateAudit(item.audit_id, "", project)));
    list.append(entry);
  }
  const details = element("details");
  details.append(element("summary", `本次认可 ${counts.approved} 条 · 此前已认可 ${counts.already_approved} 条 · ` +
    `修订已变 ${counts.changed} 条 · 不可用 ${counts.unavailable} 条` +
    (counts.scope_changed ? ` · 归档范围已变 ${counts.scope_changed} 条` : "") +
    (counts.outcome_changed ? ` · 目标结果已变 ${counts.outcome_changed} 条` : "") +
    (counts.superseded ? ` · 意见已更新 ${counts.superseded} 条` : "")), list);
  $("batch-result").replaceChildren(details);
  notice($("batch-status"), counts.approved ? "批量认可已处理。" : "本次没有新增认可，请查看处理结果。");
}

async function approveBatch() {
  if (state.batchPending || !state.batch || !state.batchSelected.size) return;
  const version = state.batchVersion;
  const project = workingProject().project_id;
  const {items: targets, snapshot, archive_scope, outcome_status} = state.batch;
  const selected = targets.filter((item) => state.batchSelected.has(item.registration_id));
  state.batchOperation ||= crypto.randomUUID();
  const body = {items: targets, snapshot, selected, archive_scope, outcome_status, operation_id: state.batchOperation};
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
    renderBatchResult(items, project);
    state.batchSelected.clear();
    state.batchOperation = null;
    const detail = $("my-registration-review");
    const opened = state.selectedProject === project && items.find((item) => item.registration_id === state.selected);
    reflectReviewResults(items);
    if (opened) {
      const [id, revision] = JSON.parse(state.detailKey || "[]");
      if (id && (!detail || (["changed", "outcome_changed"].includes(opened.status) && revision == null))) {
        state.detailKey = null;
        loadDetail(id, revision ?? undefined, false, project);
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
    refreshArchiveIfDue();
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

function scheduleArchiveRefresh(page) {
  clearTimeout(state.archiveTimer);
  if (!page.archive_refresh_at) return;
  const delay = Date.parse(page.archive_refresh_at) - Date.parse(page.as_of);
  if (!Number.isFinite(delay)) return;
  state.archiveTimer = setTimeout(() => {
    state.archiveRefreshDue = true;
    refreshArchiveIfDue();
  }, Math.min(2147483647, Math.max(5, delay + 5)));
}

function refreshArchiveIfDue() {
  if (!state.archiveRefreshDue || !registrationView() || !state.project
      || state.batchPending || state.batchOperation || state.filtersDirty
      || $("editor").open || $("related-audit").open) return;
  loadRows(false, Math.max(30, state.items.length), true);
}

async function loadRows(append = false, refill = 0, preserveBatchResult = false) {
  const version = ++state.listVersion;
  const query = new URLSearchParams({limit: "30"});
  const archive = registrationView();
  const project = workingProject();
  const globalArchive = state.view === "archive" && !project;
  const path = globalArchive ? "archived-registrations" : projectPath(archive ? "registrations" : "audits");
  if (archive) {
    if (!globalArchive) query.set("archive_scope", state.view === "archive" ? "archived" : "current");
    if (append) query.set("archive_as_of", state.archiveAsOf);
  }
  if (!append) {
    clearTimeout(state.archiveTimer);
    state.archiveRefreshDue = false;
    state.archiveAsOf = null;
    resetBatch(preserveBatchResult);
  }
  const keys = archive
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
    let firstPage;
    do {
      const page = await api(`${path}?${query}`);
      if (version !== state.listVersion) return;
      if (!Array.isArray(page.items)) throw new Error(errors.invalid_response);
      if (page.next_cursor && query.get("cursor") === page.next_cursor) throw new Error(errors.invalid_response);
      if (!firstPage) firstPage = page;
      if (archive) {
        if (!page.archive_as_of || (query.has("archive_as_of") && query.get("archive_as_of") !== page.archive_as_of)) {
          throw new Error(errors.invalid_response);
        }
        query.set("archive_as_of", page.archive_as_of);
      }
      loaded.push(...page.items);
      cursor = page.next_cursor;
      if (cursor) query.set("cursor", cursor);
    } while (refill && cursor && loaded.length < refill);
    if (append) state.items.push(...loaded);
    else state.items = loaded;
    state.cursor = cursor;
    renderRows();
    if (archive && !append) {
      state.archiveAsOf = firstPage.archive_as_of;
      scheduleArchiveRefresh(firstPage);
      loadBatchPreview(preserveBatchResult);
    }
  } catch (error) {
    if (version !== state.listVersion) return;
    if (error.status === 401) showLogin(error.message);
    else {
      const failure = empty(error.message);
      failure.append(" ", button("重试", () => loadRows(append, refill, preserveBatchResult)));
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
  $("row-count").textContent = (state.view === "registrations" ? "最近 7 天 · " : "") + `已载入 ${state.items.length} 项`;
  $("more").hidden = !state.cursor;
  if (!state.items.length) {
    const archiveFiltered = state.archiveProject || registrationFilters.some((key) => state.filters[key]);
    const message = state.view === "archive"
      ? archiveFiltered ? "没有符合筛选条件的归档登记。" : "暂无归档登记。"
      : registrationView() ? "没有符合条件的登记。" : "没有符合条件的审计事项。";
    const noRows = empty(message);
    if (state.view === "archive" && archiveFiltered) {
      noRows.append(" ", button("清除筛选", () => {
        state.registrationFilters.archive = {};
        state.archiveProject = null;
        $("archive-project").value = "";
        loadView();
      }));
    }
    $("rows").replaceChildren(noRows);
    return;
  }
  const list = element("ul", null, "records");
  for (const item of state.items) {
    const audit = state.view === "audits";
    const id = audit ? item.audit_id : item.registration_id;
    const project = item.project_id || workingProject()?.project_id;
    const title = audit ? item.claim?.statement || item.registration_id : item.scene_id;
    const subtitle = audit ? `${item.registration_id} · ${id}`
      : state.view === "archive" ? `${projectCaption(project)} · 产物版本 ${item.artifact_version}`
      : `${item.subject_ref.task_id} · ${item.registration_id}`;
    const row = element("li");
    const control = element("button", null, "record");
    control.type = "button";
    control.dataset.record = id;
    control.dataset.project = project;
    control.setAttribute("aria-current", String(id === state.selected && project === state.selectedProject));
    const left = element("span");
    const caption = element("span", null, "record-caption");
    caption.append(element("strong", title));
    if (!audit) {
      const count = item.result_report_count;
      const reportCount = Number.isSafeInteger(count) && count >= 0 ? `已上报 ${count} 条` : "上报条数待确认";
      caption.append(element("small", reportCount, "record-report-count"));
    }
    left.append(caption,
      element("small", subtitle, state.view === "archive" ? "archive-record-source" : "record-code"));
    const right = element("span", null, "record-end");
    const due = item.outstanding_events?.some((event) => event.due);
    const badges = element("span", null, "record-state");
    badges.append(audit ? auditStateChip(item) : chip(item.decision.path, "wait"));
    if (!audit && due) badges.append(chip("到期待补", "alert"));
    if (!audit && canReview(project)) {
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
      if (!audit && detail?.dataset.project === project && detail?.dataset.registration === id && Number(detail.dataset.revision) !== item.revision) {
        state.detailKey = null;
      }
      loadDetail(id, undefined, true, project);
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
        refreshArchiveIfDue();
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
  const detail = element("section", null, "registration-review");
  detail.id = "my-registration-review";
  detail.dataset.registration = record.registration_id;
  detail.dataset.project = record.project_id;
  detail.dataset.revision = record.revision;
  const heading = element("h4", "我的复核");
  heading.id = "my-registration-review-title";
  detail.setAttribute("aria-labelledby", heading.id);
  detail.append(heading, reviewChip(record.review_opinion), detailSummaryField("异议", record.review_reason || "未填写"));
  return detail;
}

function reflectReviewResults(results, project = workingProject()?.project_id) {
  const originalSize = state.items.length;
  const reviewFilter = state.filters.review_status;
  const updates = new Map(results.filter((item) => Object.hasOwn(item, "review_opinion"))
    .map((item) => [item.registration_id, item]));
  const rows = new Map([...$("rows").querySelectorAll("[data-record]")]
    .filter((row) => row.dataset.project === project).map((row) => [row.dataset.record, row]));
  for (const item of state.items) {
    const result = item.project_id === project && updates.get(item.registration_id);
    if (!result || item.revision !== result.revision) continue;
    item.review_opinion = result.review_opinion;
    rows.get(item.registration_id)?.querySelector("[data-review-status]")?.replaceChildren(reviewChip(result.review_opinion));
  }
  const changed = results.some((item) => ["changed", "scope_changed", "outcome_changed"].includes(item.status));
  if (!changed && !(reviewFilter && updates.size)) return;
  if (reviewFilter) {
    state.items = state.items.filter((item) => item.review_opinion === reviewFilter);
    renderRows();
  }
  loadRows(false, Math.max(30, originalSize), true);
}

async function refreshOwnReview(registration, project, reflectRows = true) {
  const id = registration.registration_id;
  const revision = registration.revision;
  if (!registrationView()) return;
  const detailVersion = state.detailVersion;
  const filterVersion = state.batchVersion;
  try {
    const record = await api(projectPath(`registrations/${encodeURIComponent(id)}?revision=${revision}`, project));
    if (!registrationView()) return;
    const section = $("my-registration-review");
    if (detailVersion === state.detailVersion &&
        section?.dataset.registration === id && section.dataset.project === project && Number(section.dataset.revision) === revision) {
      section.replaceWith(reviewDetail(record));
    }
    if (reflectRows && filterVersion === state.batchVersion) {
      if (workingProject()?.project_id === project || (state.view === "archive" && !workingProject())) {
        reflectReviewResults([record], project);
      }
    }
    return record;
  } catch (error) {
    if (!registrationView()) return;
    if (detailVersion === state.detailVersion) state.detailKey = null;
    notice($("global-status"), "意见已保存，当前复核状态暂未读回。", "error");
  }
}

function revealMobileDetail() {
  if (!matchMedia("(max-width: 850px)").matches) return;
  $("dossier-title").focus({preventScroll: true});
  $("detail").closest(".dossier").scrollIntoView({block: "start"});
}

async function loadDetail(id, revision, reveal = false, project = workingProject()?.project_id) {
  const key = JSON.stringify([id, revision, project]);
  const detail = $("detail");
  if (key === state.detailKey && (reveal || detail.getAttribute("aria-busy") === "true")) {
    if (reveal && detail.getAttribute("aria-busy") === "false") revealMobileDetail();
    return;
  }
  state.detailKey = key;
  const version = ++state.detailVersion;
  state.selected = id;
  state.selectedProject = project;
  $("return-to-records").hidden = false;
  for (const row of $("rows").querySelectorAll("[data-record]")) {
    row.setAttribute("aria-current", String(row.dataset.record === id && row.dataset.project === project));
  }
  detail.setAttribute("aria-busy", "true");
  detail.replaceChildren(empty("正在读取详情…"));
  detail.scrollTop = 0;
  try {
    const suffix = `${registrationView() ? "registrations" : "audits"}/${encodeURIComponent(id)}${revision ? `?revision=${revision}` : ""}`;
    const record = await api(projectPath(suffix, project));
    if (version !== state.detailVersion) return;
    if (registrationView()) renderRegistration(record, revision);
    else renderAudit(record);
  } catch (error) {
    if (version !== state.detailVersion) return;
    state.detailKey = null;
    if (error.status === 401) showLogin(error.message);
    else {
      const failure = empty(error.message);
      failure.append(" ", button("重试", () => loadDetail(id, revision, false, project)));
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

function registrationOpinion(registration, opinion, related = null) {
  if (state.batchPending) {
    notice($("global-status"), "批量认可正在保存，请等待回执。");
    return;
  }
  const project = registration.project_id;
  openEditor(`${label(opinion)}这次决策`, "保存意见", [
    {name: "reason", label: "异议", type: "textarea", required: opinion === "disapprove", maxLength: 4000},
  ], projectPath("audits", project), (values) => {
    const reason = values.reason.trim();
    if (opinion === "disapprove" && !reason) throw new Error("不认可时请填写异议。");
    return {registration_id: registration.registration_id, seen_revision: registration.revision,
      source: "human", opinion, reason, ...(related ? {claim: related.audit.claim} : {})};
  }, async (audit) => {
    const refreshed = await refreshOwnReview(registration, project);
    if (related) await refreshRelatedAfterSave(related, audit);
    else if (refreshed) $("global-status").append(" ", button("查看审计", () => navigateAudit(audit.audit_id, "", project)));
  }, crypto.randomUUID(), related);
}

function navigateAudit(auditId, registrationId = "", project = workingProject()?.project_id) {
  state.auditProject = state.projects.find(({project_id}) => project_id === project) || null;
  $("audit-filters").elements.registration_id.value = registrationId;
  $("audit-filters").elements.scene_query.value = "";
  state.view = "audits";
  loadView();
  if (auditId) loadDetail(auditId, undefined, true, project);
}

function navigateRegistration(registrationId, revision, project) {
  state.view = project === state.project.project_id ? "registrations" : "archive";
  loadView();
  loadDetail(registrationId, revision, true, project);
}

function openRelatedAudits(record, trigger) {
  const context = {project: record.project_id, registration: record.registration_id, trigger,
    audits: new Map(), cursor: null, detailVersion: 0, selected: null};
  state.relatedAudit = context;
  const source = $("related-audit-source");
  source.textContent = record.scene_id;
  source.title = `${projectCaption(context.project)} · ${context.registration} · 产物版本 ${record.artifact_version}`;
  $("related-audit-count").textContent = "关联审计";
  $("related-audit-select").replaceChildren();
  $("related-audit-summaries").replaceChildren();
  $("related-audit-summaries").hidden = true;
  $("related-audit-choice").hidden = true;
  $("more-related-audits").hidden = true;
  $("related-audit-detail").replaceChildren();
  $("related-audit-detail").setAttribute("aria-busy", "false");
  notice($("related-audit-save-status"), "");
  $("related-audit").showModal();
  $("related-audit").querySelector(".related-audit-body").scrollTop = 0;
  loadRelatedAudits(context);
}

function relatedAuditCaption(item) {
  const words = Array.from(item.claim.statement);
  return words.length > 28 ? words.slice(0, 28).join("") + "…" : item.claim.statement;
}

function auditStateChip(record) {
  const status = auditStatus(record);
  if (["investigating", "maintenance"].includes(status)) return chip(status, "active");
  if (["waiting_claim", "waiting_assignment", "waiting_maintainer"].includes(status)) return chip(status, "neutral");
  return chip(status);
}

function updateRelatedSummary(context, item) {
  const summaries = $("related-audit-summaries");
  const select = $("related-audit-select");
  const id = item.audit_id;
  let entry = context.audits.get(id);
  if (!entry) {
    const control = button("", () => selectRelatedAudit(context, id));
    control.className = "record";
    control.disabled = state.editor?.related?.context === context;
    const row = element("li");
    row.append(control);
    summaries.append(row);
    const option = new Option("", id);
    select.add(option);
    entry = {control, option};
    context.audits.set(id, entry);
  }
  entry.item = item;
  entry.control.title = `${item.claim.statement} · 所见登记修订 ${item.seen_revision}`;
  entry.control.setAttribute("aria-current", String(context.selected === id));
  entry.control.replaceChildren(element("span"), auditStateChip(item));
  summaries.hidden = false;
}

function labelRelatedChoices(context) {
  const counts = new Map();
  for (const {item} of context.audits.values()) {
    const title = relatedAuditCaption(item);
    counts.set(title, (counts.get(title) || 0) + 1);
  }
  for (const {item, control, option} of context.audits.values()) {
    const title = relatedAuditCaption(item);
    const disambiguator = counts.get(title) > 1 ? `修订 ${item.seen_revision} · ${item.audit_id.slice(-6)}` : "";
    control.firstElementChild.replaceChildren(element("strong", title));
    if (disambiguator) control.firstElementChild.append(element("small", disambiguator));
    option.text = disambiguator ? `${title} · ${disambiguator}` : title;
  }
}

function selectRelatedAudit(context, id) {
  if (!context || state.relatedAudit !== context || !context.audits.has(id) || state.editor?.related) return;
  context.selected = id;
  $("related-audit-select").value = id;
  for (const [auditId, entry] of context.audits) entry.control.setAttribute("aria-current", String(auditId === id));
  const summaries = $("related-audit-summaries");
  const viewport = summaries.getBoundingClientRect();
  const selected = context.audits.get(id).control.getBoundingClientRect();
  if (selected.top < viewport.top) summaries.scrollTop += selected.top - viewport.top;
  if (selected.bottom > viewport.bottom) summaries.scrollTop += selected.bottom - viewport.bottom;
  notice($("related-audit-save-status"), "");
  loadRelatedAuditDetail(context, id);
}

async function loadRelatedAudits(context) {
  if (!context || state.relatedAudit !== context) return;
  const status = $("related-audit-list-status");
  const more = $("more-related-audits");
  const query = new URLSearchParams({registration_id: context.registration, limit: "6"});
  if (context.cursor) query.set("cursor", context.cursor);
  more.disabled = true;
  notice(status, "正在读取关联审计…");
  try {
    const page = await api(projectPath(`audits?${query}`, context.project));
    if (state.relatedAudit !== context || !$("related-audit").open) return;
    if (!Array.isArray(page.items) || (page.next_cursor && page.next_cursor === context.cursor) ||
        page.items.some((item) => item.project_id !== context.project || item.registration_id !== context.registration)) {
      throw new Error(errors.invalid_response);
    }
    const select = $("related-audit-select");
    const firstPage = !context.cursor;
    context.cursor = page.next_cursor;
    for (const item of page.items) updateRelatedSummary(context, item);
    labelRelatedChoices(context);
    $("related-audit-count").textContent = context.cursor
      ? `关联审计（已载入 ${context.audits.size} 项）` : `关联审计（${context.audits.size} 项）`;
    $("related-audit-choice").hidden = context.audits.size < 2;
    more.hidden = !context.cursor;
    notice(status, context.audits.size ? "" : "这笔登记暂无关联审计。");
    if (firstPage && select.value) selectRelatedAudit(context, select.value);
  } catch (error) {
    if (state.relatedAudit !== context || !$("related-audit").open) return;
    showError(error, status);
    if (error.status !== 401) status.append(" ", button("重试", () => loadRelatedAudits(context)));
  } finally {
    if (state.relatedAudit === context) more.disabled = false;
  }
}

async function loadRelatedAuditDetail(context, id) {
  if (!context.audits.has(id)) return;
  const version = ++context.detailVersion;
  const matches = () => state.relatedAudit === context && $("related-audit").open && version === context.detailVersion;
  const panel = $("related-audit-detail");
  panel.setAttribute("aria-busy", "true");
  panel.replaceChildren(empty("正在读取审计详情…"));
  try {
    const record = await api(projectPath(`audits/${encodeURIComponent(id)}`, context.project));
    if (!matches()) return;
    if (record.project_id !== context.project || record.registration_id !== context.registration || record.audit_id !== id) {
      throw new Error(errors.invalid_response);
    }
    const registration = await api(projectPath(
      `registrations/${encodeURIComponent(context.registration)}?revision=${record.seen_revision}`, context.project));
    if (!matches()) return;
    if (registration.project_id !== context.project || registration.registration_id !== context.registration ||
        registration.revision !== record.seen_revision) {
      throw new Error(errors.invalid_response);
    }
    updateRelatedSummary(context, record);
    labelRelatedChoices(context);
    renderAudit(record, panel, {context, registration, audit: record});
    return true;
  } catch (error) {
    if (!matches()) return;
    if (error.status === 401) showLogin(error.message);
    else {
      const failure = empty(error.message);
      failure.append(" ", button("重试", () => loadRelatedAuditDetail(context, id)));
      panel.replaceChildren(failure);
    }
  } finally {
    if (matches()) panel.setAttribute("aria-busy", "false");
  }
}

async function refreshRelatedAfterSave(related, audit) {
  const context = related.context;
  const matches = () => state.relatedAudit === context && $("related-audit").open && context.selected === audit.audit_id;
  if (!matches()) return;
  const confirmed = await loadRelatedAuditDetail(context, audit.audit_id);
  if (!matches()) return;
  notice($("related-audit-save-status"), confirmed ? "已保存。" : "已保存，详情暂未读回。", confirmed ? "success" : "error");
  $("related-audit-detail").focus({preventScroll: true});
}

function eventReferences(value) {
  return (value || []).map((record) => `${label(record.kind)} · ${record.event_id}${
    record.receipt_id ? ` · 回执 ${record.receipt_id} · 修订 ${record.revision}` : ""}${
    record.due ? " · 到期待补" : ""}`);
}

const reportColumns = ["核验时间", "入账时间", "结论", "核验人", "上报人", "上报方式"];

function reportTime(value) {
  if (!value) return "未记录";
  const instant = new Date(value);
  const time = element("time", null, "result-report-time");
  if (Number.isNaN(instant.getTime())) time.textContent = value;
  else time.append(element("span", localDay(instant)), element("span", instant.toLocaleTimeString("zh-CN", {
    hourCycle: "h23", hour: "2-digit", minute: "2-digit", second: "2-digit",
  })));
  time.dateTime = value;
  time.title = value;
  return time;
}

function reportActor(actor, compact = false) {
  const identity = element("span", null, "result-report-stack");
  const id = element("span", compact ? `…${actor.id.slice(-8)}` : actor.id, "record-code");
  if (compact) id.title = actor.id;
  identity.append(element("small", actor.kind === "agent" ? "智能体" : "成员"), id);
  return identity;
}

function resultReportEntry(report, viewedRevision) {
  const methods = {direct: "直接上报", delegated: "代报", unknown: "未记录"};
  const outcome = element("div", null, "result-report-stack");
  outcome.append(outcomeChip(report.status));
  if (report.conflicting) outcome.append(element("small", "存在冲突"));
  if (report.effective) {
    const conclusive = report.status === "met" || report.status === "not_met";
    outcome.append(element("small", viewedRevision == null
      ? (conclusive ? "当前有效" : "当前状态") : (conclusive ? "该修订有效" : "该修订状态")));
  }
  const verificationTime = element("div", null, "result-report-stack");
  verificationTime.append(reportTime(report.occurred_at));
  if (report.source === "registration" && report.occurred_at) {
    verificationTime.append(element("small", "原登记观察"));
  }
  const reporter = element("div", null, "result-report-stack");
  reporter.append(report.native_reporter ? reportActor(report.native_reporter, true) : "未记录");
  if (report.reporter?.scope) {
    reporter.append(element("small", `入账身份 · ${report.reporter.scope}`));
  }
  const method = element("div", methods[report.report_method] || "未记录", "result-report-stack");
  if (report.dot_followup) method.append(element("small", "已关联 Dot 催办"));
  const values = [verificationTime, reportTime(report.first_received_at), outcome,
    report.verifier ? reportActor(report.verifier, true) : "未记录", reporter, method];
  const entry = element("tbody", null, "result-report-entry");
  entry.setAttribute("role", "rowgroup");
  const row = element("tr", null, "result-report-values");
  row.setAttribute("role", "row");
  for (const [index, value] of values.entries()) {
    const cell = element("td");
    cell.setAttribute("role", "cell");
    const caption = element("span", reportColumns[index], "result-report-cell-label");
    caption.setAttribute("aria-hidden", "true");
    cell.append(caption, value);
    row.append(cell);
  }
  const sources = [report.source_ref, report.report_reference, report.delegation_reference, report.dot_followup?.reference];
  const otherEvidence = [...new Set((report.evidence_refs || []).filter((ref) => !sources.includes(ref)))];
  const source = report.source === "direct" ? "独立核验" : "原登记回执";
  const expanded = element("details");
  const summary = element("summary", `原件与修订 · ${source} ${report.revision}`);
  expanded.append(summary, facts([
    ["产物版本", report.verification_artifact_version], ["上报所用登记修订", report.registration_revision],
    ["所见登记", report.verification_registration_id],
    ["所见登记修订", report.verification_registration_revision], ["替代修订", report.supersedes_revision],
    ["核验人", report.verifier && reportActor(report.verifier)],
    ["原生上报人", report.native_reporter && reportActor(report.native_reporter)],
    ["代理委托方", report.represented && reportActor(report.represented)],
    ["Dot 催办人", report.dot_followup?.actor && reportActor(report.dot_followup.actor)],
    ["说明", report.reason], ["核验原件", report.source_ref && references([report.source_ref])],
    ["上报原件", report.report_reference && references([report.report_reference])],
    ["代报授权", report.delegation_reference && references([report.delegation_reference])],
    ["Dot 催办原件", report.dot_followup?.reference && references([report.dot_followup.reference])],
    ["证据引用", otherEvidence.length ? references(otherEvidence) : null],
  ]));
  const evidenceCell = element("td");
  evidenceCell.colSpan = reportColumns.length;
  evidenceCell.setAttribute("role", "cell");
  evidenceCell.setAttribute("aria-colspan", String(reportColumns.length));
  evidenceCell.append(expanded);
  const evidenceRow = element("tr", null, "result-report-evidence");
  evidenceRow.setAttribute("role", "row");
  evidenceRow.append(evidenceCell);
  entry.append(row, evidenceRow);
  return entry;
}

function resultReportSection(record, viewedRevision) {
  const status = element("p");
  status.setAttribute("role", "status");
  const table = element("table", null, "result-report-table");
  table.setAttribute("role", "table");
  table.setAttribute("aria-labelledby", "result-report-title");
  table.hidden = true;
  const header = element("thead");
  header.setAttribute("role", "rowgroup");
  const headerRow = element("tr");
  headerRow.setAttribute("role", "row");
  for (const title of reportColumns) {
    const column = element("th", title);
    column.scope = "col";
    column.setAttribute("role", "columnheader");
    headerRow.append(column);
  }
  header.append(headerRow);
  table.append(header);
  let cursor = null;
  const more = button("加载更多结果记录", () => load(cursor));
  more.hidden = true;
  const panel = section("结果上报记录", status, table, more);
  const heading = panel.firstElementChild;
  heading.id = "result-report-title";
  heading.tabIndex = -1;
  panel.setAttribute("aria-labelledby", heading.id);

  async function load(pageCursor = null) {
    const focusFromMore = document.activeElement === more;
    more.disabled = true;
    table.setAttribute("aria-busy", "true");
    notice(status, "正在读取结果上报记录…");
    const query = new URLSearchParams({limit: "3"});
    if (viewedRevision != null) query.set("registration_revision", viewedRevision);
    if (pageCursor) query.set("cursor", pageCursor);
    const path = `registrations/${encodeURIComponent(record.registration_id)}/result-reports?${query}`;
    try {
      const {items, next_cursor: next} = await api(projectPath(path, record.project_id));
      if (!panel.isConnected) return;
      if (!Array.isArray(items) || (next !== null && (typeof next !== "string" || !next || next === pageCursor))) {
        throw new Error(errors.invalid_response);
      }
      if (items.length) {
        table.append(...items.map((item) => resultReportEntry(item, viewedRevision)));
        table.hidden = false;
      }
      cursor = next;
      more.hidden = !cursor;
      notice(status, table.hidden && !cursor ? (record.outcome_status === "pending"
        ? "暂无结果上报记录，等待核验结果入账。" : "暂无结果上报记录。") : "");
      if (focusFromMore && !cursor) heading.focus({preventScroll: true});
    } catch (error) {
      if (!panel.isConnected) return;
      if (error.status === 401) showLogin(error.message);
      else {
        more.hidden = true;
        notice(status, `结果上报记录读取失败。${error.message}`, "error");
        status.append(" ", button("重试读取结果上报记录", () => load(pageCursor)));
      }
    } finally {
      table.setAttribute("aria-busy", "false");
      more.disabled = false;
    }
  }
  return {panel, load};
}

function detailSummaryField(label, value) {
  const preview = value.replace(/\s+/g, " ").trim();
  const characters = Array.from(preview);
  if (characters.length > 60 || preview !== value) {
    const disclosure = element("details", null, "detail-summary-field");
    const toggle = element("summary", label);
    const excerpt = characters.length > 60 ? `${characters.slice(0, 60).join("")}…` : preview;
    toggle.append(element("span", ` · ${excerpt}`, "detail-summary-preview"));
    disclosure.append(toggle, element("p", value, "detail-summary-text"));
    return disclosure;
  }
  const field = element("p", null, "detail-summary-field");
  field.append(element("strong", label), " · ", element("span", value));
  return field;
}

function registrationOutcome(record, viewedRevision, adoptedCandidate) {
  const outcomeStatus = record.outcome_status ?? record.result?.outcome ?? "no_result";
  const outcomeSource = record.outcome_source ?? (record.result ? "registration" : null);
  const sourceLabel = {direct: "独立核验", registration: "原登记回执"}[outcomeSource];
  const summary = element("section", null, "registration-outcome");
  const heading = element("h4", viewedRevision == null ? "最近目标结果" : "所见版本的目标结果");
  heading.id = "registration-outcome-title";
  summary.setAttribute("aria-labelledby", heading.id);
  const values = element("div", null, "registration-outcome-values");
  values.append(outcomeChip(outcomeStatus));
  if (sourceLabel) values.append(element("span", `来源 · ${sourceLabel}`));
  values.append(element("span", `产物版本 · ${record.artifact_version}`));
  summary.append(heading, values, detailSummaryField("事前目标", record.goal.criterion),
    detailSummaryField("实际采用", adoptedCandidate));
  if (record.missing_evidence.length) {
    const evidence = element("details", null, "detail-summary-field registration-missing-evidence");
    evidence.append(element("summary", `缺少证据（${record.missing_evidence.length} 项）`),
      references(record.missing_evidence));
    summary.append(evidence);
  }
  return summary;
}

function renderRegistration(record, viewedRevision) {
  const {subject_ref: subject, rule, node, application, result, decision, project_id: project} = record;
  const candidateName = (id) => record.candidates.find((choice) => choice.candidate_id === id)?.description || id;
  const adoptedCandidate = candidateName(application?.effective_candidate_id) || "未确认";
  const actions = element("div", null, "actions");
  actions.append(button("查看关联审计", (event) => openRelatedAudits(record, event.currentTarget)));
  if (canReview(project)) actions.append(button("认可", () => registrationOpinion(record, "approve"), true),
    button("不认可", () => registrationOpinion(record, "disapprove")));
  const history = recordFormHeading("读取登记修订", [
    {name: "revision", label: "查看修订", type: "number", value: String(record.revision), min: 1},
  ], (values) => loadDetail(record.registration_id, Number(values.get("revision")), false, project));
  const candidates = element("div");
  if (!record.candidates.length) candidates.append(element("p", "本次登记暂无候选。"));
  for (const candidate of record.candidates) {
    const item = element("div", null, "candidate");
    item.append(element("strong", candidate.description),
      chip(candidate.eligible ? "可选" : "已排除", candidate.eligible ? "ok" : "wait"));
    if (candidate.reason) item.append(element("p", candidate.reason));
    candidates.append(item);
  }
  const reports = resultReportSection(record, viewedRevision);
  const heading = title(record.scene_id,
    `${projectCaption(project)} · ${label(record.sample_kind)} · 登记修订 ${record.revision}`, record.registration_id);
  heading.classList.add("registration-title");
  const outputs = [
    heading,
    registrationOutcome(record, viewedRevision, adoptedCandidate),
    ...(canReview(project) ? [reviewDetail(record)] : []),
    actions,
    reports.panel,
    section("判断依据", facts([["判断路径", chip(decision.path)],
      ["推荐候选", candidateName(decision.selected_candidate_id) || "未形成建议"]])),
    detailDisclosure("登记信息", facts([["原任务", subject.task_id], ["工作单元", subject.unit_id],
      ["责任人", record.assignee], ["登记时间", displayDate(record.registered_at)], ["原决定", decision.decision_id]])),
    detailDisclosure("候选与过滤依据", candidates),
    detailDisclosure("原件与规则", facts([["规则仓库", rule.repository], ["规则提交", rule.commit],
      ["适用条款", rule.clause_ids.join("、")], ["验收节点", node.node_id],
      ["复查条件", node.recheck_condition], ["节点实际到达", displayDate(node.reached_at)],
      ["原线程父评论", record.origin?.parent_comment_id],
      ["重新检查时间", node.recheck_at ? displayDate(node.recheck_at) : null]]),
    references([...record.evidence_refs, ...node.evidence_refs, ...(application?.evidence_refs || []),
      ...(result?.evidence_refs || [])])),
    detailDisclosure("反馈回执", facts([["已确认", references(eventReferences(record.accepted_feedback))],
      ["应收未确认", references(eventReferences(record.outstanding_events))]])),
    detailDisclosure("登记历史", history, button("读取最新修订", () => loadDetail(record.registration_id, undefined, false, project)),
      ...(record.previous_registration_id ? [button("查看上笔关联登记",
        () => loadDetail(record.previous_registration_id, undefined, false, project))] : [])),
  ];
  if (record.case_refs?.length) outputs.push(detailDisclosure("采用的历史案例", ...record.case_refs.map((item) =>
    facts([["案例", `${item.bank_id} / ${item.document_id}`], ["审计修订", `${item.audit_id} · ${item.audit_revision}`],
      ["实际作用", item.applied_effect], ["出处", references(item.evidence_refs)]]))));
  if (record.retest_links?.length) outputs.push(section("关联复验", ...record.retest_links.map((item) =>
    facts([["原审计", button(item.audit_id, () => navigateAudit(item.audit_id, "", project))],
      ["命中条件", item.triggered ? "已命中" : "未命中"], ["出处", references(item.evidence_refs)]]))));
  $("detail").replaceChildren(...outputs);
  reports.load();
}

function lines(value) { return value.split("\n").map((line) => line.trim()).filter(Boolean); }

function openEditor(titleText, submitText, fields, path, makeBody, afterSave, operationKey = null, related = null) {
  state.editor = {path, makeBody, afterSave, operationKey, related, trigger: document.activeElement};
  $("editor-title").textContent = titleText;
  $("save-editor").textContent = submitText;
  $("editor-fields").replaceChildren(...fields.map(field));
  notice($("editor-status"), "");
  if (!related) {
    $("editor").showModal();
    return;
  }
  $("related-audit-content").hidden = true;
  $("related-audit-select").disabled = true;
  for (const {control} of related.context.audits.values()) control.disabled = true;
  $("related-audit-editor").append($("editor-form"));
  $("related-audit-editor").hidden = false;
  ($("editor-fields").querySelector("textarea, input, select") || $("save-editor")).focus();
}

function closeEditor(restoreFocus = true) {
  const editor = state.editor;
  state.editor = null;
  if (!editor?.related) {
    if ($("editor").open) $("editor").close();
    return;
  }
  $("editor").append($("editor-form"));
  $("related-audit-editor").hidden = true;
  $("related-audit-content").hidden = false;
  $("related-audit-select").disabled = false;
  for (const {control} of editor.related.context.audits.values()) control.disabled = false;
  if (restoreFocus && editor.trigger?.isConnected) editor.trigger.focus({preventScroll: true});
}

async function submitEditor(event) {
  event.preventDefault();
  const editor = state.editor;
  if (!editor || $("save-editor").disabled) return;
  $("save-editor").disabled = true;
  $("close-editor").disabled = true;
  if (editor.related) $("close-related-audit").disabled = true;
  notice($("editor-status"), "正在保存…");
  try {
    const body = editor.makeBody(filtersFrom("editor-form"));
    // The same exact revision and operation survive an interrupted response without browser storage.
    const identity = editor.operationKey ? [editor.path, body, editor.operationKey] : [editor.path, body];
    const signature = new TextEncoder().encode(JSON.stringify(identity));
    const digest = await crypto.subtle.digest("SHA-256", signature);
    const operation_id = "web-" + [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
    const result = await api(editor.path, {method: "POST", body: {...body, operation_id}});
    if (editor.related) {
      const expected = editor.related.audit;
      if (result.audit_id !== expected.audit_id || result.project_id !== expected.project_id ||
          result.registration_id !== expected.registration_id || result.seen_revision !== expected.seen_revision) {
        throw new Error("保存回执与所选审计不一致。请保留草稿并重试原操作。");
      }
    }
    closeEditor(false);
    if (!editor.related) notice($("global-status"), "已保存。", "success");
    await editor.afterSave(result);
  } catch (error) {
    showError(error, $("editor-status"));
  } finally {
    $("save-editor").disabled = false;
    $("close-editor").disabled = false;
    $("close-related-audit").disabled = false;
  }
}

function dispositionDetails(disposition) {
  return facts([["处置", chip(disposition.mode)], ["适用范围", disposition.scope],
    ["理由", disposition.reason], ["处置版本", disposition.revision], ["出处", references(disposition.evidence_refs)]]);
}

const evidenceField = {name: "evidence_refs", label: "出处（每行一条）", type: "textarea"};

function auditAction(record, action, heading, submit, fields, makeData, related = null) {
  openEditor(heading, submit, fields, projectPath(`audits/${encodeURIComponent(record.audit_id)}`, record.project_id), (values) => ({
    expected_revision: record.revision, action, data: makeData(values),
  }), async (saved) => {
    if (related) {
      await refreshRelatedAfterSave(related, saved);
      return;
    }
    loadRows();
    state.selected = saved.audit_id;
    state.selectedProject = saved.project_id;
    renderAudit(saved);
  }, null, related);
}

function priorityAction(record, priority, related) {
  const controls = element("div", null, "actions");
  if (!canReview(record.project_id) || priority.resolution || record.status !== "priority") return controls;
  const act = (action, heading, submit, fields, makeData) =>
    auditAction(record, action, heading, submit, fields, makeData, related);
  const {proposal, opinions} = priority;
  if (typeof proposal.scope !== "string" || !proposal.scope.trim()) {
    controls.append(element("p", "处置范围待核实。"));
    return controls;
  }
  if (!priority.claimed_by) {
    controls.append(button("接手重点待办", () => act("priority_claim", "接手重点待办",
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
      controls.append(button(heading, () => act("final_opinion", heading, "提交终审意见", [
        {name: "scope", label: "适用范围", value: proposal.scope, readOnly: true},
        {name: "reason", label: "理由或具体争议", type: "textarea"},
        {...evidenceField, value: proposal.evidence_refs.join("\n")},
      ], (values) => ({seen_disposition_revision: proposal.revision, opinion, scope: values.scope,
        reason: values.reason, evidence_refs: lines(values.evidence_refs)})), opinion === "approve"));
    }
  } else if (current.opinion === "disapprove" && current.reply) {
    controls.append(button("确定最终处置", () => act("final_resolve", "确定最终处置",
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

function prioritySection(record, related) {
  const priority = record.priority;
  const {proposal, opinions, resolution} = priority;
  const blocks = [facts([["重点编号", priority.priority_id], ["接手人", priority.claimed_by || "待接手"],
    ["接手时间", priority.claimed_at ? displayDate(priority.claimed_at) : null]])];
  if (proposal) {
    blocks.push(dispositionDetails(proposal));
    blocks.push(priorityAction(record, priority, related));
  }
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

function renderAudit(record, panel = $("detail"), related = null) {
  const claim = record.claim;
  const route = record.audit_route;
  const ownOpinion = record.opinions.findLast((opinion) => opinion.author === state.callerScope);
  const registrationVersion = button("查看当时登记版本", () => {
    if (related) {
      related.context.trigger = null;
      $("related-audit").close();
      loadDetail(record.registration_id, record.seen_revision, true, record.project_id);
      $("dossier-title").focus({preventScroll: true});
    } else navigateRegistration(record.registration_id, record.seen_revision, record.project_id);
  });
  const actions = element("div", null, "actions");
  actions.append(registrationVersion);
  if (related && canReview(record.project_id)) actions.append(
    button("认可", () => registrationOpinion(related.registration, "approve", related), true),
    button("不认可", () => registrationOpinion(related.registration, "disapprove", related)));
  const overview = element("div", null, "audit-overview");
  overview.append(element("strong", "审计状态"), auditStateChip(record),
    element("span", `所见登记修订 ${record.seen_revision}`));
  const sections = [
    title(claim.statement, `${related ? projectCaption(record.project_id) + " · " : ""}${claim.step} · 审计修订 ${record.revision}`, record.audit_id),
    overview,
    ...(related ? [section(`所见登记修订 ${related.registration.revision} 的复核`,
      facts([["产物版本", related.registration.artifact_version], ["登记场景", related.registration.scene_id]]),
      ...(canReview(record.project_id) ? [facts([["我在此审计的意见", reviewChip(ownOpinion?.opinion)]]),
        detailSummaryField("异议", ownOpinion?.reason || "未填写")] : []), actions)] : [actions]),
  ];
  if (record.completion) sections.push(section("销项依据", findingDetails("已在同一审计事项销项", record.completion)));
  if (record.disposition) sections.push(section("原卡处置回写", dispositionDetails(record.disposition),
    facts([["生效提交", record.disposition.rule_commit], ["触发条件", record.disposition.trigger_condition],
      ["复验标准", record.disposition.success_criterion], ["预期动作", record.disposition.expected_action],
      ["原卡回执", references([record.disposition.receipt?.source_ref])]])));
  const retests = record.retest || [];
  if (retests.length) sections.push(section("复验历史", ...retests.map((retest) =>
    facts([["新登记", retest.registration_id && !related ? button(retest.registration_id, () =>
      navigateRegistration(retest.registration_id, retest.seen_revision, record.project_id)) : retest.registration_id],
    ["核验结果", chip(retest.outcome || retest.status || "unknown")], ["范围", retest.scope],
    ["时间", displayDate(retest.created_at)], ["出处", references([...retest.evidence_refs, retest.receipt?.source_ref])]]))));
  if (record.priority) sections.push(prioritySection(record, related));
  if (record.evidence_request) sections.push(section("待补证", facts([
    ["缺项", record.evidence_request.missing.join("、")], ["接续人", record.evidence_request.owner],
    ["复查条件", record.evidence_request.review_condition], ["出处", references(record.evidence_request.evidence_refs)],
  ])));
  sections.push(section("原主张与出处", facts([["范围", claim.scope], ["出处", references(claim.evidence_refs)]])),
    roundsSection(record.submissions || []));
  if (record.opinions.length) sections.push(section("审阅意见", ...record.opinions.map((opinion) => {
    const entry = element("div", null, "phase");
    entry.append(facts([["意见", chip(opinion.opinion)], ["提交人", opinion.author],
      ["所见登记版本", opinion.seen_revision], ["提出时间", displayDate(opinion.created_at)], ["异议", opinion.reason || "未填写"],
      ["签收", opinion.claimed_by || (record.assigned_to ? "待签收" : "待指派")]]));
    if (opinion.reply) entry.append(findingDetails("Dot 对这条意见的答复", opinion.reply));
    return entry;
  })));
  sections.push(detailDisclosure("审计信息", facts([["登记编号", record.registration_id],
    ["审计来源", record.source === "sample" ? "Dot 主动选案" : "人工复核"], ["审计接收者", record.assigned_to || "待指派"],
    ["当前指派规则", route ? `${route.caller_scope} · ${route.source === "workspace_default" ? "工作区默认" : "项目专属"}` : null],
    ["待改派", record.reassignment_required ? "接收者由复核人改派" : null],
    ["Dot 签收时间", record.claimed_at ? displayDate(record.claimed_at) : (record.assigned_to ? "待签收" : null)]])));
  sections.push(timelineSection(record.events || []));
  panel.replaceChildren(...sections);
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
    state.auditProject = null;
    loadView();
  });
}
for (const id of ["registration-filters", "audit-filters"]) {
  $(id).addEventListener("submit", (event) => {
    event.preventDefault();
    loadView(true);
  });
}
$("archive-project").addEventListener("change", () => {
  state.archiveProject = readableProjects().find(({project_id}) => project_id === $("archive-project").value) || null;
  loadView();
});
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
  refreshArchiveIfDue();
});
$("registration-filters").addEventListener("input", (event) => {
  if (!registrationFilters.includes(event.target.name)) return;
  state.filtersDirty = true;
  resetBatch();
  if (canReview()) notice($("batch-status"), "筛选条件已修改，请先应用筛选。");
});
$("metric-group").addEventListener("change", renderMetrics);
$("editor-form").addEventListener("submit", submitEditor);
$("editor").addEventListener("close", refreshArchiveIfDue);
$("close-related-audit").addEventListener("click", () => {
  if (state.editor?.related) closeEditor();
  else $("related-audit").close();
});
$("more-related-audits").addEventListener("click", () => loadRelatedAudits(state.relatedAudit));
$("related-audit-select").addEventListener("change", (event) =>
  selectRelatedAudit(state.relatedAudit, event.target.value));
$("related-audit").addEventListener("cancel", (event) => {
  if (!state.editor?.related) return;
  event.preventDefault();
  if (!$("save-editor").disabled) closeEditor();
});
$("related-audit").addEventListener("close", () => {
  if ($("related-audit").open) return;
  const context = state.relatedAudit;
  state.relatedAudit = null;
  if (context?.trigger?.isConnected) context.trigger.focus({preventScroll: true});
  refreshArchiveIfDue();
});
$("editor").addEventListener("cancel", (event) => {
  if ($("save-editor").disabled) event.preventDefault();
});
$("close-editor").addEventListener("click", () => closeEditor());
resetMetricDates();
loadProjects();
