function resolveExecutorBase(location = {}, explicit = "") {
  if (explicit) return explicit.replace(/\/$/, "");
  const hostname = location.hostname || "127.0.0.1";
  const protocol = location.protocol || "http:";
  const loopback = ["127.0.0.1", "::1", "localhost"].includes(hostname);
  if (!loopback) return `${location.origin || `${protocol}//${hostname}`}/executor`;
  const panelPort = Number(location.port || 6890);
  const urlHost = hostname.includes(":") ? `[${hostname}]` : hostname;
  return `${protocol}//${urlHost}:${Number.isFinite(panelPort) ? panelPort + 1 : 6891}`;
}

const EXECUTOR_BASE = typeof window === "undefined"
  ? "http://127.0.0.1:6891"
  : resolveExecutorBase(window.location || {}, window.AGENTOS_EXECUTOR_URL || "");
const POLL_MS = 5000;
const INTENT_HEADER = "cockpit-v1";

const state = {
  cockpit: { goals: [], waiting: [], running: [], completed: [] },
  fleet: { rows: [], recent_ended: [] },
  overview: { sources: [] },
  approvals: [],
  health: null,
  assets: null,
  selectedGoalId: "",
  selectedGoal: null,
  gates: [],
  events: [],
  artifacts: [],
  gateMap: new Map(),
  stream: null,
  pollTimer: null,
  view: "operator",
  promptTemplates: null,
  documentAudit: null,
  documentIndex: null,
  documentIndexPollRoot: "",
  operatorCatalog: null,
  operatorRuns: [],
  operatorMetadata: null,
  operatorNodeId: "",
  operatorSession: null,
  memoryProposals: { proposals: [], pending_count: 0 },
  profileProposals: { proposals: [], pending_count: 0 },
};

function safeText(value, fallback = "") {
  if (value === undefined || value === null) return fallback;
  return String(value);
}

function visibleText(value, fallback = "未知") {
  const text = safeText(value).trim();
  return text || fallback;
}

function el(tag, className, content) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (content !== undefined && content !== null) node.textContent = safeText(content);
  return node;
}

function button(label, className, handler) {
  const node = el("button", className, label);
  node.type = "button";
  if (handler) node.addEventListener("click", handler);
  return node;
}

function replaceSafely(root, fallbackText, renderFn) {
  if (!root) return;
  root.replaceChildren();
  try {
    renderFn(root);
  } catch (error) {
    root.replaceChildren(el("div", "degraded-card", `${fallbackText} · ${visibleText(error?.message, "render error")}`));
  }
}

function cardSafely(root, fallbackText, renderFn) {
  try {
    root.append(renderFn());
  } catch (_error) {
    root.append(el("div", "degraded-card", fallbackText));
  }
}

async function requestJson(url, options = {}) {
  const response = await fetch(url, { cache: "no-store", ...options });
  let data = null;
  try { data = await response.json(); } catch (_error) { data = null; }
  if (!response.ok) throw new Error(visibleText(data?.detail, `${response.status} ${response.statusText}`));
  return data;
}

function readApi(path) {
  return requestJson(`${EXECUTOR_BASE}${path}`);
}

function writeApi(path, method = "POST", body = {}) {
  return requestJson(`${EXECUTOR_BASE}${path}`, {
    method,
    headers: { "Content-Type": "application/json", "X-AgentOS-Intent": INTENT_HEADER },
    body: JSON.stringify(body),
  });
}

function formatAgo(seconds) {
  const n = Number(seconds);
  if (!Number.isFinite(n)) return "时间未知";
  if (n < 60) return `${Math.max(0, Math.floor(n))}s 前`;
  if (n < 3600) return `${Math.floor(n / 60)}m 前`;
  if (n < 86400) return `${Math.floor(n / 3600)}h 前`;
  return `${Math.floor(n / 86400)}d 前`;
}

function formatTime(value) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "—" : date.toLocaleString();
}

function effectiveState(goal) {
  return visibleText(goal?.runtime?.effective_state || goal?.state, "UNKNOWN");
}

function stateTone(value) {
  const name = safeText(value).toUpperCase();
  if (["FAILED", "CRASHED", "COMPILE_BLOCKED", "STOP_REQUESTED"].includes(name)) return "bad";
  if (["PENDING_APPROVAL", "PAUSED_AT_GATE", "PAUSED_QUOTA", "PAUSED_BY_USER", "PAUSE_REQUESTED", "RESUME_REQUESTED", "STOPPED", "PROCESS_EXITED_UNVERIFIED", "NEEDS_CLARIFICATION"].includes(name)) return "warn";
  if (["RUNNING", "READY_TO_LAUNCH", "READY_TO_RESUME"].includes(name)) return "live";
  if (["COMPLETED", "FILED", "ARCHIVED"].includes(name)) return "done";
  return "neutral";
}

function badge(value, tone) {
  return el("span", `state-badge ${tone || stateTone(value)}`, visibleText(value, "unknown"));
}

function sourceById(id) {
  const sources = Array.isArray(state.overview?.sources) ? state.overview.sources : [];
  return sources.find((source) => source?.data?.id === id) || null;
}

function showToast(message, error = false) {
  const toast = document.getElementById("toast");
  if (!toast) return;
  toast.textContent = visibleText(message, "完成");
  toast.className = `toast ${error ? "error" : ""}`;
  toast.hidden = false;
  setTimeout(() => { toast.hidden = true; }, 4200);
}

function goalTitle(goal) {
  return visibleText(goal?.redacted_title, visibleText(goal?.goal_id, "未命名 goal"));
}

function goalCard(goal, mode = "attention") {
  const card = el("article", `goal-card ${mode}`);
  const top = el("div", "goal-card-top");
  top.append(badge(effectiveState(goal)));
  top.append(el("code", "goal-id", visibleText(goal?.goal_id, "no-id")));
  card.append(top);
  card.append(el("h3", "", goalTitle(goal)));
  card.append(el("p", "goal-meta", `${visibleText(goal?.route, "route?")} · ${visibleText(goal?.risk, "risk?")} · ${formatTime(goal?.updated_at)}`));
  const actions = el("div", "micro-actions");
  actions.append(button("打开", "link-action", () => openGoal(goal?.goal_id, mode === "attention" ? "orchestrate" : "observe")));
  if (goal?.state === "PENDING_APPROVAL") actions.append(button("批准计划", "approve-action", () => performGoalAction(goal.goal_id, "approve")));
  if (effectiveState(goal) === "PROCESS_EXITED_UNVERIFIED") actions.append(button("对账", "approve-action", () => performGoalAction(goal.goal_id, "reconcile")));
  card.append(actions);
  return card;
}

function approvalCard(item) {
  const card = el("article", "goal-card approval-card");
  const top = el("div", "goal-card-top");
  top.append(badge(visibleText(item?.risk_label, "approval"), "warn"));
  top.append(el("code", "goal-id", visibleText(item?.id, "approval")));
  card.append(top, el("h3", "", visibleText(item?.title, "待批准项")), el("p", "goal-meta", visibleText(item?.summary, "需去终端复核")));
  const commands = Array.isArray(item?.commands) ? item.commands : [];
  for (const command of commands.filter((row) => row?.copyable === true).slice(0, 2)) {
    card.append(button("复制可信命令", "link-action", async () => {
      await navigator.clipboard.writeText(safeText(command.text));
      showToast("命令已复制；平台没有代执行");
    }));
  }
  return card;
}

function gateCard(goal, gate) {
  const card = el("article", "goal-card gate-card");
  const top = el("div", "goal-card-top");
  top.append(badge(visibleText(gate?.gate_type, "gate"), "warn"));
  top.append(el("code", "goal-id", `${visibleText(goal?.goal_id, "goal")} / ${visibleText(gate?.gate_id, "gate")}`));
  card.append(top, el("h3", "", visibleText(gate?.question, "等待人工拍板")));
  if (gate?.context_summary) card.append(el("p", "goal-meta", safeText(gate.context_summary)));
  const rationale = el("input", "gate-rationale");
  rationale.placeholder = "拍板理由（必填）";
  card.append(rationale);
  const actions = el("div", "micro-actions");
  const options = Array.isArray(gate?.options) ? gate.options : [];
  for (const option of options) {
    actions.append(button(visibleText(option?.label, "选择"), "approve-action", async () => {
      if (!safeText(rationale.value).trim()) return showToast("先写拍板理由", true);
      await answerGate(goal.goal_id, gate.gate_id, visibleText(option?.id, option?.label), rationale.value);
    }));
  }
  if (!options.length) {
    const decision = el("input", "gate-rationale");
    decision.placeholder = "自由文本 decision";
    card.append(decision);
    actions.append(button("提交 decision", "approve-action", async () => {
      if (!safeText(decision.value).trim() || !safeText(rationale.value).trim()) return showToast("decision 与理由都必填", true);
      await answerGate(goal.goal_id, gate.gate_id, decision.value, rationale.value);
    }));
  }
  card.append(actions);
  return card;
}

function renderAttention(cockpit = state.cockpit, approvals = state.approvals) {
  const root = document.getElementById("attentionList");
  const waiting = Array.isArray(cockpit?.waiting) ? cockpit.waiting : [];
  const approvalItems = Array.isArray(approvals) ? approvals.filter((item) => item?.status === "pending") : [];
  let total = waiting.length + approvalItems.length;
  for (const goal of waiting) total += (state.gateMap.get(goal?.goal_id) || []).filter((gate) => !gate?.answered).length;
  const counter = document.getElementById("attentionCount");
  if (counter) counter.textContent = String(total);
  replaceSafely(root, "拍板区渲染失败", (container) => {
    for (const goal of waiting) {
      const gates = (state.gateMap.get(goal?.goal_id) || []).filter((gate) => !gate?.answered);
      if (gates.length) {
        for (const gate of gates) cardSafely(container, "gate 数据异常", () => gateCard(goal, gate));
      } else {
        cardSafely(container, "goal 数据异常", () => goalCard(goal));
      }
    }
    for (const item of approvalItems) cardSafely(container, "approval 数据异常", () => approvalCard(item));
    if (!waiting.length && !approvalItems.length) {
      const empty = el("div", "empty-block");
      empty.append(el("strong", "", "拍板区已清空"), el("p", "", "没有 plan 或 gate 在等你。机器不会偷偷跨过人工闸。"));
      container.append(empty);
    }
  });
}

function renderRunning(cockpit = state.cockpit, fleet = state.fleet) {
  const root = document.getElementById("runningList");
  const goals = Array.isArray(cockpit?.running) ? cockpit.running : [];
  const fleetRows = Array.isArray(fleet?.rows) ? fleet.rows : [];
  replaceSafely(root, "运行区渲染失败", (container) => {
    for (const goal of goals) cardSafely(container, "goal 数据异常", () => {
      const card = goalCard(goal, "running");
      const counts = goal?.runtime?.node_counts || {};
      const total = Object.values(counts).reduce((sum, value) => sum + Number(value || 0), 0);
      const done = Number(counts.done || 0) + Number(counts.skipped || 0);
      const meter = el("div", "progress-track");
      const fill = el("i", "progress-fill");
      fill.style.width = total ? `${Math.min(100, (done / total) * 100)}%` : "4%";
      meter.append(fill);
      card.append(meter, el("p", "goal-meta", `node ${done}/${total || "?"} · heartbeat ${formatTime(goal?.runtime?.heartbeat_at)}`));
      return card;
    });
    for (const row of fleetRows.slice(0, 10)) cardSafely(container, "fleet 数据异常", () => {
      const card = el("article", "fleet-line");
      card.append(el("span", `host-chip host-${safeText(row?.host_kind, "unknown")}`, visibleText(row?.host_kind, "host")));
      card.append(el("strong", "", visibleText(row?.project, "未归属")));
      card.append(el("span", "fleet-action", visibleText(row?.last_action?.type, "process alive")));
      card.append(el("span", "fleet-time", formatAgo(row?.last_action?.ago_seconds)));
      return card;
    });
    if (!goals.length && !fleetRows.length) container.append(el("div", "empty-block", "当前没有活体 agent 或 Workflow。"));
  });
  const meta = document.getElementById("fleetMeta");
  if (meta) meta.textContent = `${goals.length} platform goals · ${fleetRows.length} host projections`;
}

function renderCompleted(cockpit = state.cockpit) {
  const root = document.getElementById("completedList");
  const rows = Array.isArray(cockpit?.completed) ? cockpit.completed : [];
  replaceSafely(root, "收口区渲染失败", (container) => {
    if (!rows.length) container.append(el("div", "empty-block", "还没有 durable 完成证据。"));
    for (const goal of rows.slice(0, 8)) {
      const row = el("button", "ledger-row");
      row.type = "button";
      row.append(el("span", "ledger-time", formatTime(goal?.updated_at)), el("strong", "", goalTitle(goal)), badge(effectiveState(goal)));
      row.addEventListener("click", () => openGoal(goal?.goal_id, "harvest"));
      container.append(row);
    }
  });
}

function renderToday(cockpit = state.cockpit, fleet = state.fleet, approvals = state.approvals) {
  renderAttention(cockpit, approvals);
  renderRunning(cockpit, fleet);
  renderCompleted(cockpit);
  renderMobileStatus();
}

function renderMobileStatus(health = state.health) {
  const remote = health?.remote_access || {};
  const notifications = health?.notifications || {};
  const capacity = health?.execution_capacity || {};
  const remoteNode = document.getElementById("remoteAccessStatus");
  const remoteDetail = document.getElementById("remoteAccessDetail");
  const notificationNode = document.getElementById("notificationStatus");
  const notificationDetail = document.getElementById("notificationDetail");
  const capacityNode = document.getElementById("capacityStatus");
  const capacityDetail = document.getElementById("capacityDetail");
  const remoteLabels = {
    connected: "Tailnet 已连通",
    "configured-disconnected": "Tailnet 未连通",
    unavailable: "Tailscale 不可用",
    unconfigured: "待用户配置",
  };
  if (remoteNode) remoteNode.textContent = remoteLabels[remote.state] || "待用户通电";
  if (remoteDetail) remoteDetail.textContent = remote.connected
    ? `${visibleText(remote.authentication, "authenticated")} · Serve 已核验`
    : `${remote.tailscale_installed ? "Tailscale 已装" : "Tailscale 未装"} · ${visibleText(remote.reason, "服务仍只绑 loopback")}`;
  const deliveryLabels = {
    healthy: "最近投递成功",
    error: "推送最近失败",
    "awaiting-first-delivery": "已配置 · 待首投",
    stopped: "已配置待启动",
    disabled: "ntfy 待配置",
  };
  if (notificationNode) notificationNode.textContent = deliveryLabels[notifications.delivery_state] || "ntfy 状态未知";
  if (notificationDetail) notificationDetail.textContent = notifications.last_error
    ? `错误：${visibleText(notifications.last_error, "unknown")}`
    : notifications.last_delivery_at
      ? `最近成功：${formatTime(notifications.last_delivery_at)}`
      : "尚无真实手机投递证据";
  if (capacityNode) capacityNode.textContent = `${Number(capacity.workflow_active_limit || 0) || "—"} 在跑 / 其余排队`;
  if (capacityDetail) capacityDetail.textContent = capacity.agentos_global_goal_limit === null
    ? "Workflow 有硬上限；agentOS 多 goal 全局队列尚未实现"
    : visibleText(capacity.excess_workflow_nodes, "queued");
}

function renderGoalSelect() {
  const select = document.getElementById("goalSelect");
  if (!select) return;
  const current = state.selectedGoalId;
  select.replaceChildren(el("option", "", "选择 goal"));
  select.children[0].value = "";
  for (const goal of state.cockpit.goals || []) {
    const option = el("option", "", `${effectiveState(goal)} · ${goalTitle(goal).slice(0, 70)}`);
    option.value = safeText(goal.goal_id);
    select.append(option);
  }
  select.value = current;
}

function renderRoute(goal = state.selectedGoal) {
  const root = document.getElementById("routeStrip");
  replaceSafely(root, "route 数据异常", (container) => {
    if (!goal) return container.append(el("div", "empty-block", "先创建或选择一个 goal。"));
    const envelope = goal.envelope || {};
    for (const [label, value] of [["route", envelope.route], ["type", envelope.task_type], ["risk", envelope.risk], ["scale", envelope.scale], ["rule", envelope.route_rule]]) {
      const item = el("div", "route-cell");
      item.append(el("small", "", label), el("strong", "", visibleText(value, "—")));
      container.append(item);
    }
    const candidates = Array.isArray(envelope.candidates) ? envelope.candidates : [];
    if (candidates.length) {
      const reuse = el("div", "reuse-hint");
      reuse.append(el("small", "", "相似历史"), el("strong", "", candidates.map((item) => `${visibleText(item?.redacted_title, "goal").slice(0, 28)} (${safeText(item?.similarity, "0")})`).join(" · ")));
      container.append(reuse);
    }
    if (envelope.research_intent === true) {
      const hint = el("div", "reuse-hint research-hint");
      hint.append(el("small", "", "调研提醒"), el("strong", "", "建议先走 research-cognition 做多源交叉；平台只提示，不会自动替你启动。"));
      container.append(hint);
    }
  });
}

function renderDag(rootOrId, plan, runtime, onNode = null, selectedNodeId = "") {
  const root = typeof rootOrId === "string" ? document.getElementById(rootOrId) : rootOrId;
  replaceSafely(root, "DAG 渲染失败", (container) => {
    const nodes = Array.isArray(plan?.nodes) ? plan.nodes : [];
    if (!nodes.length) return container.append(el("div", "empty-block", "此 route 没有 plan-graph。"));
    const statuses = runtime?.node_status || {};
    for (const node of nodes) {
      const status = visibleText(statuses[node?.id] || node?.status, "pending");
      const selected = safeText(node?.id) === safeText(selectedNodeId) ? " selected" : "";
      const card = el("article", `dag-node node-${stateTone(status)}${selected}`);
      const header = el("div", "dag-node-head");
      header.append(el("code", "", visibleText(node?.id, "node")), badge(status));
      card.append(header, el("strong", "", visibleText(node?.brief?.objective, "目标缺失")));
      const deps = Array.isArray(node?.deps) && node.deps.length ? node.deps.join(" + ") : "ROOT";
      card.append(el("small", "", `${visibleText(node?.agent?.type, "agent")} / ${visibleText(node?.agent?.model, "model")} · ← ${deps}`));
      if (node?.gate) card.append(el("span", "gate-flag", `GATE · ${visibleText(node.gate.type, "manual")}`));
      if (typeof onNode === "function") {
        card.tabIndex = 0;
        card.setAttribute("role", "button");
        card.addEventListener("click", () => onNode(node));
        card.addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") onNode(node); });
        const session = runtime?.provider_sessions?.[node?.id];
        const callout = el("div", "session-callout");
        callout.append(el("span", "", session?.session_id ? "真 session 已绑定" : "点入等待 session"), el("span", "", "下钻 ↘"));
        card.append(callout);
      }
      container.append(card);
    }
  });
}

function operatorTemplateById(templateId) {
  return (state.operatorCatalog?.templates || []).find((item) => item?.template_id === templateId) || null;
}

function updateOperatorTemplateForm() {
  const select = document.getElementById("operatorTemplateSelect");
  const template = operatorTemplateById(select?.value);
  if (!template) return;
  const defaults = template.defaults || {};
  const description = document.getElementById("operatorTemplateDescription");
  if (description) description.textContent = `${visibleText(template.description)} · v${visibleText(template.template_version)} · ${visibleText(template.min_engine_version)}`;
  const lanes = document.getElementById("operatorLanesInput");
  const laneCount = document.getElementById("operatorLaneCount");
  const concurrency = document.getElementById("operatorConcurrency");
  if (lanes) {
    lanes.value = Array.isArray(defaults.lane_angles) ? defaults.lane_angles.join("\n") : "";
    lanes.disabled = template.kind !== "fanout";
  }
  if (laneCount) {
    laneCount.value = template.kind === "fanout" ? Number(defaults.n_lanes || 1) : 1;
    laneCount.disabled = template.kind !== "fanout";
  }
  if (concurrency) {
    concurrency.value = Number(defaults.concurrency || 1);
    concurrency.disabled = template.kind !== "fanout";
  }
  const subject = document.getElementById("operatorSubjectInput");
  if (subject) subject.placeholder = template.template_id === "deep-research"
    ? "要多路深挖的主题"
    : template.template_id === "adversarial-review"
      ? "要做 maker≠checker 对抗审的产物或范围"
      : "每轮继续找新增证据，直到连续 dry 的目标";
}

async function loadOperatorCatalog() {
  state.operatorCatalog = await readApi("/api/operator/templates");
  const select = document.getElementById("operatorTemplateSelect");
  if (select) {
    select.replaceChildren();
    for (const template of state.operatorCatalog.templates || []) {
      const option = el("option", "", `${visibleText(template.label)} · v${visibleText(template.template_version)}`);
      option.value = safeText(template.template_id);
      select.append(option);
    }
  }
  const alias = document.getElementById("operatorAliasVersion");
  if (alias) alias.textContent = `model aliases · ${visibleText(state.operatorCatalog.alias_version)}`;
  updateOperatorTemplateForm();
}

function renderOperatorRunSelect() {
  const select = document.getElementById("operatorRunSelect");
  if (!select) return;
  const current = state.selectedGoalId;
  select.replaceChildren(el("option", "", "选择一次模板 run"));
  select.children[0].value = "";
  for (const run of state.operatorRuns) {
    const option = el("option", "", `${visibleText(run?.template_id)} · ${visibleText(run?.state)} · ${safeText(run?.goal_id).slice(-12)}`);
    option.value = safeText(run?.goal_id);
    select.append(option);
  }
  if (state.operatorRuns.some((run) => run?.goal_id === current)) select.value = current;
}

async function refreshOperatorRuns() {
  const payload = await readApi("/api/operator/runs");
  state.operatorRuns = Array.isArray(payload?.runs) ? payload.runs : [];
  renderOperatorRunSelect();
  return state.operatorRuns;
}

function renderOperatorSession(payload = state.operatorSession) {
  const title = document.getElementById("operatorSessionTitle");
  const identity = document.getElementById("operatorSessionIdentity");
  const root = document.getElementById("operatorSessionEvents");
  const actions = document.getElementById("operatorSessionActions");
  const nodeId = visibleText(payload?.node_id, "点一个节点下钻");
  if (title) title.textContent = nodeId;
  if (identity) identity.textContent = payload?.session?.session_id
    ? `${visibleText(payload.provider)} / ${visibleText(payload.session.session_id)}`
    : `${visibleText(payload?.provider, "provider pending")} / 尚未绑定 session id`;
  replaceSafely(actions, "session 操作异常", (container) => {
    const takeover = payload?.takeover;
    let hasAction = false;
    if (takeover?.available && Array.isArray(takeover.argv)) {
      hasAction = true;
      container.append(button("复制终端接管命令", "secondary-action", async () => {
        await navigator.clipboard.writeText(takeover.argv.map((part) => JSON.stringify(String(part))).join(" "));
        showToast("接管命令已复制；终端只是逃生舱，任务图仍是真值");
      }));
    }
    if (payload?.review_available === true && payload?.session?.session_id) {
      hasAction = true;
      container.append(button("单路追问 / review", "secondary-action", async () => {
        const prompt = window.prompt("只追问当前节点；其余节点不动：");
        if (!safeText(prompt).trim()) return;
        const result = await writeApi(`/api/operator/runs/${state.selectedGoalId}/nodes/${encodeURIComponent(payload.node_id)}/review`, "POST", { prompt });
        showToast(`单路 review 已落产物 ${visibleText(result.review_id)}`);
        state.operatorSession = await readApi(`/api/operator/runs/${state.selectedGoalId}/nodes/${encodeURIComponent(payload.node_id)}/session?limit=500`);
        renderOperatorSession();
      }));
    }
    if (!hasAction) container.append(el("small", "", "session 启动后开放接管与单路 review"));
  });
  replaceSafely(root, "session 事件异常", (container) => {
    const events = Array.isArray(payload?.events) ? payload.events : [];
    if (!events.length) return container.append(el("div", "empty-block", "节点尚未启动或还没有结构化事件。gate 未批准时这里必须保持空。"));
    for (const event of events.slice(-160).reverse()) {
      const failed = event?.is_error === true;
      const row = el("article", `session-event${failed ? " session-event-error" : ""}`);
      const top = el("div", "session-event-top");
      top.append(el("span", "", failed ? "API ERROR" : visibleText(event?.event_type || event?.kind, "runtime")), el("time", "", formatTime(event?.ts)));
      row.append(top);
      const preview = event?.text_preview || (Array.isArray(event?.tool_names) ? `tools · ${event.tool_names.join(", ")}` : "");
      if (preview) row.append(el("p", "", preview));
      const detail = failed ? visibleText(event?.terminal_reason, "provider error") : visibleText(event?.subtype || event?.stream, "observed");
      row.append(el("small", "", `seq ${safeText(event?.seq, "—")} · ${detail} · ${Number(event?.usage?.output_tokens || 0)} out tok`));
      container.append(row);
    }
  });
}

async function drillOperatorNode(node) {
  if (!state.selectedGoalId || !node?.id) return;
  state.operatorNodeId = safeText(node.id);
  state.operatorSession = await readApi(`/api/operator/runs/${state.selectedGoalId}/nodes/${encodeURIComponent(node.id)}/session?limit=500`);
  renderOperator();
}

function renderOperator() {
  const goal = state.selectedGoal;
  const metadata = state.operatorMetadata;
  const meta = document.getElementById("operatorRunMeta");
  replaceSafely(meta, "operator metadata 异常", (container) => {
    if (!metadata || !goal) return container.append(el("div", "empty-block", "选模板渲染一张任务图，或从右上选择历史 run。"));
    for (const value of [
      `${metadata.template_id}@${metadata.template_version}`,
      effectiveState(goal),
      `alias ${metadata.alias_version}`,
      `${Number(metadata.parameters?.n_lanes || 1)} lanes / ${Number(metadata.parameters?.concurrency || 1)} concurrent`,
    ]) container.append(el("span", "operator-meta-chip", value));
  });
  renderDag("operatorDag", goal?.plan || goal?.plan_draft, goal?.runtime, drillOperatorNode, state.operatorNodeId);
  const gateDeck = document.getElementById("operatorGateDeck");
  replaceSafely(gateDeck, "operator gate 异常", (container) => {
    for (const gate of state.gates.filter((item) => !item?.answered)) container.append(gateCard(goal, gate));
  });
  renderOperatorSession();
}

async function selectOperatorRun(goalId) {
  await selectGoal(goalId);
  state.operatorMetadata = await readApi(`/api/operator/runs/${goalId}`);
  state.operatorNodeId = "";
  state.operatorSession = null;
  renderOperator();
  renderOperatorRunSelect();
}

function actionForGoal(label, action, className = "secondary-action") {
  return button(label, className, () => performGoalAction(state.selectedGoalId, action));
}

function renderPlanActions(goal = state.selectedGoal) {
  const root = document.getElementById("planActions");
  replaceSafely(root, "动作区异常", (container) => {
    if (!goal) return;
    const status = goal.state;
    const runtimeStatus = effectiveState(goal);
    if (status === "PENDING_APPROVAL") container.append(actionForGoal("批准这个计划", "approve", "primary-action small"));
    if (status === "NEEDS_CLARIFICATION") container.append(actionForGoal("补充分诊信息", "clarify", "secondary-action"));
    if (["APPROVED", "COMPILE_FAILED", "COMPILE_BLOCKED"].includes(status)) container.append(actionForGoal("编译 plan-graph", "compile", "primary-action small"));
    if (["READY_TO_LAUNCH", "READY_TO_RESUME"].includes(status)) {
      if (state.health?.codex_channel?.ready) container.append(actionForGoal("Codex 流式执行", "dispatch-codex", "primary-action small"));
      else if (state.health?.codex_channel_enabled) container.append(el("span", "action-note", `Codex 不可用 · ${visibleText(state.health?.codex_channel?.reason, "preflight failed")}`));
      container.append(actionForGoal("生成 Claude 手动信封", "dispatch-manual", "secondary-action"));
      if (state.health?.auto_channel?.ready) container.append(actionForGoal("Claude 兼容执行", "dispatch-auto", "secondary-action"));
    }
    if (status === "AWAITING_MANUAL_START") container.append(actionForGoal("我已在 Claude 启动", "mark-running", "primary-action small"));
    if (status === "RUNNING" && goal?.route === "direct") container.append(actionForGoal("登记完成证据", "complete-direct", "primary-action small"));
    if (["CRASHED", "PAUSED_QUOTA", "PROCESS_EXITED_UNVERIFIED", "STOPPED"].includes(runtimeStatus)) container.append(actionForGoal("按 next_action 准备恢复", "prepare-recovery", "secondary-action"));
    if (["COMPLETED", "FILED"].includes(status)) container.append(actionForGoal("归档", "archive", "secondary-action"));
    if (!["RUNNING", "PAUSE_REQUESTED", "PAUSED_BY_USER", "STOP_REQUESTED", "REJECTED", "ARCHIVED", "FILED", "COMPLETED"].includes(status)) container.append(actionForGoal("弃掉", "reject", "danger-outline"));
  });
}

function renderPlanStudio() {
  renderRoute();
  renderDag("planDag", state.selectedGoal?.plan_draft || state.selectedGoal?.plan, state.selectedGoal?.runtime);
  renderPlanActions();
  const editor = document.getElementById("planEditor");
  if (editor) editor.value = state.selectedGoal?.plan_draft ? JSON.stringify(state.selectedGoal.plan_draft, null, 2) : "";
}

function renderObserve() {
  const goal = state.selectedGoal;
  const header = document.getElementById("observeHeader");
  replaceSafely(header, "运行摘要异常", (root) => {
    if (!goal) return root.append(el("div", "empty-block", "从今日或编排面选择一个 goal 下钻。"));
    const left = el("div", "");
    left.append(el("p", "section-index", visibleText(goal.goal_id, "goal")), el("h2", "", goalTitle(goal)));
    const right = el("div", "run-stat-pack");
    right.append(badge(effectiveState(goal)));
    right.append(el("span", "", `channel ${visibleText(goal?.runtime?.execution_channel, "not started")}`));
    right.append(el("span", "", `heartbeat ${formatTime(goal?.runtime?.heartbeat_at)}`));
    right.append(el("span", "", `evidence ${visibleText(goal?.runtime?.execution_evidence, "none")}`));
    right.append(el("span", "", `next ${visibleText(goal?.runtime?.next_action?.kind, "none")} · ${visibleText(goal?.runtime?.next_action?.reason, "no durable guidance")}`));
    root.append(left, right);
  });
  const runtimeStatus = effectiveState(goal);
  for (const control of document.querySelectorAll("[data-control]")) {
    const action = control.dataset.control;
    const allowed = action === "pause"
      ? ["RUNNING", "PAUSE_REQUESTED"]
      : action === "resume"
        ? ["PAUSED_BY_USER", "PAUSE_REQUESTED", "RESUME_REQUESTED"]
        : ["RUNNING", "PAUSE_REQUESTED", "PAUSED_BY_USER", "RESUME_REQUESTED", "PAUSED_AT_GATE", "PAUSED_QUOTA", "READY_TO_RESUME", "AWAITING_MANUAL_START", "PROCESS_EXITED_UNVERIFIED"];
    control.disabled = !allowed.includes(runtimeStatus);
  }
  renderDag("observeDag", goal?.plan || goal?.plan_draft, goal?.runtime);
  renderArtifacts();
  renderEvents();
}

function renderArtifacts() {
  const root = document.getElementById("artifactList");
  replaceSafely(root, "产物列表异常", (container) => {
    if (!state.artifacts.length) return container.append(el("div", "empty-block", "暂无平台注册产物。"));
    for (const artifact of state.artifacts.slice(0, 80)) {
      const row = button(visibleText(artifact?.path, "artifact"), "artifact-row", () => previewArtifact(artifact.path));
      row.append(el("small", "", `${Number(artifact?.size || 0)} B · ${visibleText(artifact?.sha256, "").slice(0, 10)}`));
      container.append(row);
    }
  });
}

function eventLabel(event) {
  if (event?.action) return `${visibleText(event.actor, "actor")} · ${visibleText(event.action, "event")}`;
  const tools = Array.isArray(event?.tool_names) ? ` · ${event.tool_names.join(", ")}` : "";
  const node = event?.node_id ? ` · ${visibleText(event.node_id, "node")}` : "";
  const item = event?.item_type ? ` · ${visibleText(event.item_type, "item")}` : "";
  const tokens = Number.isFinite(event?.usage?.output_tokens) ? ` · ${event.usage.output_tokens} out tok` : "";
  return `${visibleText(event?.event_type || event?.kind, "runtime")}${node}${item}${tokens}${tools}`;
}

function renderEvents() {
  const root = document.getElementById("eventList");
  replaceSafely(root, "事件流异常", (container) => {
    if (!state.events.length) return container.append(el("div", "empty-block", "尚无事件；平台不会编造过程。"));
    for (const event of state.events.slice(-120).reverse()) {
      const row = el("article", "event-row");
      row.append(el("time", "", formatTime(event?.ts)), el("strong", "", eventLabel(event)));
      row.append(el("small", "", visibleText(event?.result || event?.subtype || event?.stream, "observed")));
      container.append(row);
    }
  });
}

function metricCard(label, value, tone) {
  const card = el("article", `metric-card ${tone || ""}`);
  card.append(el("strong", "", safeText(value, "0")), el("span", "", label));
  return card;
}

const CAPABILITY_OBJECTIVES = {
  "skill.run": "使用该 skill 完成本次目标，并留下可验证产物与独立复核证据",
  "mcp.probe": "完成握手级探活，区分声明存在、进程可达与能力可调用",
  "trellis.cleanup": "审计任务现状并做最小可逆收口，不删除历史记录",
  "launchd.diagnose": "只读核验进程、最近退出线索、日志与 plist 声明，不改变服务状态",
  "launchd.propose_disable": "先确认故障证据、影响面与恢复办法；确需禁用时等待不可逆 gate",
};

function capabilityActionButtons(item, target) {
  const actions = el("div", "asset-actions");
  for (const action of Array.isArray(item?.actions) ? item.actions : []) {
    if (!action?.kind) continue;
    actions.append(button(visibleText(action?.label, "生成计划"), action?.irreversible_gate ? "asset-action danger" : "asset-action", () => {
      createCapabilityGoal(action.kind, target, CAPABILITY_OBJECTIVES[action.kind] || "核验选中能力并留下真实证据");
    }));
  }
  return actions;
}

function renderAssets() {
  const assets = state.assets || {};
  const summary = assets.summary || {};
  const metrics = document.getElementById("assetMetrics");
  replaceSafely(metrics, "资产指标异常", (root) => {
    const unobserved = summary.usage_scan_partial ? summary.skills_unobserved_sample : summary.skills_idle_30d;
    const unobservedLabel = summary.usage_scan_partial ? "样本未见调用" : "30天吃灰";
    const qmd = sourceById("qmd-freshness")?.data || {};
    const memoryState = qmd.stale === true ? "stale" : qmd.stale === false ? "fresh" : "unknown";
    root.append(metricCard("skills", summary.skills_total), metricCard(unobservedLabel, unobserved, "warn"), metricCard("MCP 声明", summary.mcp_total), metricCard("未观测连通", summary.mcp_unobserved, "warn"), metricCard("Launch Agents", summary.launch_agents_total), metricCard("Launch exit≠0", summary.launch_agents_nonzero_exit, Number(summary.launch_agents_nonzero_exit || 0) ? "bad" : ""), metricCard("QMD / Wiki", memoryState, memoryState === "stale" ? "warn" : ""), metricCard("Trellis 原始未结", summary.trellis_incomplete, "bad"));
  });
  const skills = document.getElementById("skillList");
  replaceSafely(skills, "skill 数据异常", (root) => {
    for (const item of (assets.skills || []).slice(0, 120)) {
      const row = el("div", "asset-row");
      row.append(el("strong", "", visibleText(item?.name, "skill")), el("span", "", `${Number(item?.calls_30d || 0)} calls`), badge(item?.health), capabilityActionButtons(item, item?.name));
      root.append(row);
    }
    if (!(assets.skills || []).length) root.append(el("div", "empty-block", "没有读到 skill 清单。"));
  });
  const mcp = document.getElementById("mcpList");
  replaceSafely(mcp, "MCP 数据异常", (root) => {
    for (const item of (assets.mcp || []).slice(0, 80)) {
      const row = el("div", "asset-row");
      row.append(el("strong", "", visibleText(item?.name, "mcp")), el("span", "", `${Number(item?.calls_30d || 0)} calls · ${visibleText(item?.host || item?.type, "local")}`), badge(item?.health), capabilityActionButtons(item, item?.name));
      root.append(row);
    }
    root.append(el("p", "asset-note", `hooks ${Number(summary.hooks_total || 0)} · 只显示声明与调用证据，不把未观测说成坏。`));
  });
  const schedules = document.getElementById("scheduleList");
  replaceSafely(schedules, "Launch Agent 数据异常", (root) => {
    for (const item of (assets.launch_agents || []).slice(0, 80)) {
      const row = el("div", "asset-row");
      const exit = Number.isInteger(item?.last_exit_code) ? `exit ${item.last_exit_code}` : "exit ?";
      row.append(el("strong", "", visibleText(item?.label, "launch-agent")), el("span", "", `${visibleText(item?.program_basename, "program?")} · ${visibleText(item?.runtime_state, item?.schedule || "manual")} · ${exit}`), badge(item?.state), capabilityActionButtons(item, item?.label));
      root.append(row);
    }
    if (!(assets.launch_agents || []).length) root.append(el("div", "empty-block", "没有读取到用户 LaunchAgents 声明。"));
    else root.append(el("p", "asset-note", assets?.launchd_history?.available ? `本地退出账本已启用 · 最近采样 ${formatTime(assets.launchd_history.last_scan_at)}` : "退出账本尚无采样；启动 executor 后开始记录，不追溯历史。"));
  });
  const trellis = document.getElementById("trellisList");
  replaceSafely(trellis, "Trellis 数据异常", (root) => {
    for (const item of (assets.trellis_incomplete || []).slice(0, 40)) {
      const row = el("div", "ledger-row static");
      row.append(el("strong", "", visibleText(item?.title || item?.task_id, "task")), el("span", "", visibleText(item?.project, "project")), badge(item?.status, "warn"), capabilityActionButtons(item, item?.action_target));
      root.append(row);
    }
  });
  const limits = document.getElementById("assetLimitations");
  if (limits) limits.textContent = visibleText((assets.limitations || [])[0], "无额外限制声明");
}

async function refreshCompanionProposals() {
  const [memory, profile] = await Promise.allSettled([
    readApi("/api/companion/memory-proposals"),
    readApi("/api/companion/profile-proposals"),
  ]);
  if (memory.status === "fulfilled") state.memoryProposals = memory.value;
  if (profile.status === "fulfilled") state.profileProposals = profile.value;
}

function memoryProposalCard(proposal) {
  const card = el("article", "proposal-card memory-proposal");
  const top = el("div", "goal-card-top");
  top.append(badge("memory draft", "warn"), el("code", "goal-id", visibleText(proposal?.goal_id, "goal")));
  card.append(top, el("h3", "", visibleText(proposal?.title, "待批蒸馏卡")));
  const items = Array.isArray(proposal?.items) ? proposal.items : [];
  for (const item of items) {
    const row = el("label", "proposal-edit-row");
    const toggle = el("input", "proposal-item-toggle");
    toggle.type = "checkbox";
    toggle.checked = true;
    toggle.dataset.itemId = visibleText(item?.id, "");
    const body = el("span", "proposal-edit-body");
    const editor = el("textarea", "proposal-item-text");
    editor.rows = 3;
    editor.value = safeText(item?.text);
    const sources = (Array.isArray(item?.provenance) ? item.provenance : [])
      .map((source) => `${visibleText(source?.artifact_path, "source")} · ${visibleText(source?.sha256, "sha").slice(0, 12)}`)
      .join(" / ");
    body.append(el("code", "proposal-key", visibleText(item?.id, "item")), editor, el("small", "proposal-source", sources));
    row.append(toggle, body);
    card.append(row);
  }
  const rationale = el("textarea", "proposal-rationale");
  rationale.rows = 2;
  rationale.placeholder = "拒绝理由（拒绝时至少 8 字）";
  const actions = el("div", "micro-actions");
  actions.append(button("改后批准", "approve-action", async () => {
    const edited = [...card.querySelectorAll(".proposal-edit-row")]
      .filter((row) => row.querySelector(".proposal-item-toggle")?.checked)
      .map((row) => ({
        id: row.querySelector(".proposal-item-toggle")?.dataset.itemId,
        text: row.querySelector(".proposal-item-text")?.value,
      }));
    if (!edited.length || edited.some((item) => safeText(item.text).trim().length < 8)) return showToast("至少保留一条完整增量", true);
    try {
      await writeApi(`/api/companion/memory-proposals/${encodeURIComponent(proposal.proposal_id)}/approve`, "POST", { approved_by: "user", edited_items: edited });
      await refreshCompanionProposals();
      renderHarvest();
      showToast("蒸馏卡已人工批准并写入 agentOS 专属 memory");
    } catch (error) { showToast(error.message, true); }
  }));
  actions.append(button("拒绝", "danger-outline", async () => {
    if (safeText(rationale.value).trim().length < 8) return showToast("先写具体拒绝理由", true);
    try {
      await writeApi(`/api/companion/memory-proposals/${encodeURIComponent(proposal.proposal_id)}/reject`, "POST", { rejected_by: "user", rationale: rationale.value });
      await refreshCompanionProposals();
      renderHarvest();
      showToast("蒸馏卡已拒绝并归档");
    } catch (error) { showToast(error.message, true); }
  }));
  card.append(rationale, actions);
  return card;
}

function profileProposalCard(proposal) {
  const patch = proposal?.patch || {};
  const card = el("article", "proposal-card profile-proposal");
  const top = el("div", "goal-card-top");
  top.append(badge(proposal?.manual_only ? "kernel · manual" : "observed", proposal?.manual_only ? "bad" : "warn"), el("code", "goal-id", visibleText(proposal?.proposal_id, "proposal")));
  card.append(top, el("h3", "", `${visibleText(patch?.op, "op")} · ${visibleText(patch?.field, "field")}/${visibleText(patch?.key, "key")}`));
  card.append(el("p", "proposal-value", visibleText(patch?.value, "deprecate")), el("p", "goal-meta", visibleText(proposal?.reason, "无提案理由")), el("small", "proposal-source", `source · ${visibleText(patch?.source, "unknown")}`));
  if (proposal?.manual_only) {
    card.append(el("div", "kernel-warning", "这条涉及 kernel。审批流不会写 activity.jsonl，请用户手动修改。"));
    return card;
  }
  const rationale = el("textarea", "proposal-rationale");
  rationale.rows = 2;
  rationale.placeholder = "拒绝理由（拒绝时至少 8 字）";
  const actions = el("div", "micro-actions");
  actions.append(button("批准画像", "approve-action", async () => {
    try {
      await writeApi(`/api/companion/profile-proposals/${encodeURIComponent(proposal.proposal_id)}/approve`, "POST", { approved_by: "user" });
      await refreshCompanionProposals();
      renderHarvest();
      showToast("画像提案已带 approved_by=user 落流水并 rebuild");
    } catch (error) { showToast(error.message, true); }
  }));
  actions.append(button("拒绝", "danger-outline", async () => {
    if (safeText(rationale.value).trim().length < 8) return showToast("先写具体拒绝理由", true);
    try {
      await writeApi(`/api/companion/profile-proposals/${encodeURIComponent(proposal.proposal_id)}/reject`, "POST", { rejected_by: "user", rationale: rationale.value });
      await refreshCompanionProposals();
      renderHarvest();
      showToast("画像提案已拒绝并归档");
    } catch (error) { showToast(error.message, true); }
  }));
  card.append(rationale, actions);
  return card;
}

function renderHarvest() {
  const queue = document.getElementById("harvestQueue");
  const goals = (state.cockpit.goals || []).filter((goal) => effectiveState(goal) === "COMPLETED" && goal.state !== "FILED");
  replaceSafely(queue, "沉淀队列异常", (root) => {
    for (const goal of goals) cardSafely(root, "goal 数据异常", () => goalCard(goal, "harvest"));
    if (!goals.length) root.append(el("div", "empty-block", "没有 completed-but-unfiled goal。"));
  });
  const memoryRoot = document.getElementById("memoryProposalList");
  const memoryRows = (state.memoryProposals?.proposals || []).filter((row) => row?.status === "pending");
  replaceSafely(memoryRoot, "蒸馏卡队列异常", (root) => {
    for (const proposal of memoryRows) cardSafely(root, "蒸馏卡数据异常", () => memoryProposalCard(proposal));
    if (!memoryRows.length) root.append(el("div", "empty-block", "没有待批蒸馏卡。"));
  });
  const profileRoot = document.getElementById("profileProposalList");
  const profileRows = (state.profileProposals?.proposals || []).filter((row) => row?.status === "pending");
  replaceSafely(profileRoot, "画像提案队列异常", (root) => {
    for (const proposal of profileRows) cardSafely(root, "画像提案数据异常", () => profileProposalCard(proposal));
    if (!profileRows.length) root.append(el("div", "empty-block", "没有待批画像提案。"));
  });
  const audit = document.getElementById("auditList");
  replaceSafely(audit, "审计线异常", (root) => {
    for (const event of state.events.slice(-100).reverse()) {
      const row = el("div", "audit-row");
      row.append(el("time", "", formatTime(event?.ts)), el("strong", "", eventLabel(event)), badge(event?.result || "observed"));
      root.append(row);
    }
    if (!state.events.length) root.append(el("div", "empty-block", "选择 goal 后展示 append-only audit。"));
  });
}

function renderKnowledgeResults(rootId, payload, emptyText) {
  const root = document.getElementById(rootId);
  const rows = Array.isArray(payload?.results) ? payload.results : [];
  replaceSafely(root, "检索结果异常", (container) => {
    container.append(el("small", "knowledge-mode", `检索模式 · ${visibleText(payload?.mode, "unknown")}`));
    if (!rows.length) {
      container.append(el("div", "empty-block", emptyText));
      return;
    }
    for (const item of rows) {
      const card = el("article", "knowledge-result");
      const top = el("div", "goal-card-top");
      top.append(el("strong", "", visibleText(item?.title || item?.path, "未命名文档")), badge(`${Number(item?.score || 0).toFixed(2)}`, "live"));
      card.append(top, el("code", "goal-id", visibleText(item?.path, "path unavailable")), el("p", "goal-meta", visibleText(item?.snippet, "没有可显示片段")));
      container.append(card);
    }
  });
}

function renderDocumentIndexStatus(payload = state.documentIndex) {
  const status = document.getElementById("documentIndexStatus");
  const detail = document.getElementById("documentIndexDetail");
  const buttonNode = document.getElementById("buildDocumentIndexButton");
  const indexState = visibleText(payload?.state, "NOT_INDEXED");
  const labels = {
    NOT_INDEXED: "未构建 · 当前走有界文本",
    BUILDING: "QMD 正在构建向量索引",
    READY: "向量索引可用",
    FAILED: "索引失败 · 已降级有界文本",
    INTERRUPTED: "索引中断 · 已降级有界文本",
  };
  if (status) status.textContent = labels[indexState] || indexState;
  if (detail) {
    const timestamp = payload?.updated_at ? ` · ${formatTime(payload.updated_at)}` : "";
    detail.textContent = `${payload?.qmd_available === false ? "QMD 不可用" : "只读投影/索引写 var/platform；项目文件不改"}${timestamp}`;
  }
  if (buttonNode) {
    buttonNode.disabled = indexState === "BUILDING";
    buttonNode.textContent = indexState === "READY" ? "更新语义索引" : indexState === "BUILDING" ? "索引构建中…" : "构建语义索引";
  }
}

async function refreshDocumentIndexStatus(root) {
  const projectRoot = safeText(root).trim();
  if (!projectRoot) return null;
  state.documentIndex = await readApi(`/api/documents/index-status?project_root=${encodeURIComponent(projectRoot)}`);
  renderDocumentIndexStatus();
  return state.documentIndex;
}

async function pollDocumentIndex(root) {
  state.documentIndexPollRoot = root;
  while (state.documentIndexPollRoot === root) {
    await new Promise((resolve) => setTimeout(resolve, 1500));
    const currentRoot = safeText(document.getElementById("documentSearchRoot")?.value).trim();
    if (currentRoot !== root) return;
    const status = await refreshDocumentIndexStatus(root);
    if (status?.state !== "BUILDING") {
      state.documentIndexPollRoot = "";
      showToast(status?.state === "READY" ? "项目语义索引已就绪" : "项目语义索引未完成，搜索会明确降级到有界文本", status?.state !== "READY");
      return;
    }
  }
}

function renderDocumentAudit(payload = state.documentAudit) {
  const summaryRoot = document.getElementById("documentAuditSummary");
  const candidatesRoot = document.getElementById("documentCandidates");
  const action = document.getElementById("createArchiveProposalButton");
  const counts = payload?.counts || {};
  replaceSafely(summaryRoot, "体检摘要异常", (container) => {
    if (!payload) return container.append(el("div", "empty-block", "选择项目后执行只读体检。"));
    for (const [label, value, tone] of [
      ["SSOT", counts.ssot, ""], ["正式", counts.formal, ""], ["过程稿", counts.process, "warn"], ["过期", counts.stale, "bad"], ["已归档", counts.archived, ""],
    ]) container.append(metricCard(label, Number(value || 0), tone));
    const clusters = Array.isArray(payload.process_clusters) ? payload.process_clusters.slice(0, 5) : [];
    const clusterText = clusters.length ? ` · 大簇 ${clusters.map((item) => `${visibleText(item?.path, "path")} ${Number(item?.count || 0)}`).join(" / ")}` : "";
    const signals = payload?.content_signals || {};
    const signalText = ` · 内容标记 ${Number(signals.superseded || 0)} 已取代 / ${Number(signals.explicit_ssot || 0)} SSOT · ${Number(signals.referenced_documents || 0)} 篇仍被引用`;
    container.append(el("p", "asset-note", `${Number(payload.documents || 0)} 篇 · ${Number(payload.lines || 0)} 行${signalText}${payload.truncated ? " · 扫描已达上限" : ""}${clusterText}`));
  });
  const candidates = Array.isArray(payload?.archive_candidates) ? payload.archive_candidates : [];
  replaceSafely(candidatesRoot, "归档候选异常", (container) => {
    if (!candidates.length) return container.append(el("div", "empty-block", "没有按内容、引用和路径规则识别出的过程稿候选。"));
    for (const item of candidates.slice(0, 120)) {
      const row = el("label", "document-candidate");
      const checkbox = el("input", "archive-candidate-input");
      checkbox.type = "checkbox";
      checkbox.checked = item?.recommended === true;
      checkbox.dataset.path = safeText(item?.path);
      row.append(checkbox, el("strong", "", visibleText(item?.path, "document")), badge(item?.category, item?.category === "stale" ? "bad" : "warn"), el("small", "", visibleText(item?.reason, "process path")));
      container.append(row);
    }
  });
  if (action) action.disabled = candidates.length === 0;
}

async function loadPromptTemplates() {
  if (state.promptTemplates) return state.promptTemplates;
  state.promptTemplates = await readApi("/api/prompt/templates");
  return state.promptTemplates;
}

async function coachCurrentGoal() {
  const input = document.getElementById("goalInput");
  const hint = document.getElementById("coachHint");
  if (!safeText(input?.value).trim()) return showToast("先写一句你想做什么", true);
  const coached = await writeApi("/api/prompt/coach", "POST", { goal: input.value });
  input.value = coached.improved;
  if (hint) hint.textContent = (coached.guidance || []).join(" · ") || `${coached.task_type} / ${coached.route} / ${coached.risk}`;
  showToast("已补全 prompt；尚未创建 goal，也没有执行任何节点");
}

function updateMetrics() {
  const attention = (state.cockpit.waiting || []).length + (state.approvals || []).filter((item) => item?.status === "pending").length;
  const running = (state.cockpit.running || []).length + (state.fleet.rows || []).length;
  const attentionNode = document.getElementById("attentionMetric");
  const runningNode = document.getElementById("runningMetric");
  if (attentionNode) attentionNode.textContent = `待拍板 ${attention}`;
  if (runningNode) runningNode.textContent = `运行中 ${running}`;
}

function setConnection(id, ok, label) {
  const dot = document.getElementById(`${id}Dot`);
  const text = document.getElementById(`${id}Status`);
  if (dot) dot.className = `status-dot ${ok ? "online" : "offline"}`;
  if (text) text.textContent = label;
}

async function hydrateGateMap() {
  const candidates = (state.cockpit.waiting || []).filter((goal) => ["PAUSED_AT_GATE", "PAUSED_QUOTA"].includes(effectiveState(goal)));
  const results = await Promise.all(candidates.map(async (goal) => {
    try { return [goal.goal_id, await readApi(`/api/goals/${goal.goal_id}/gates`)]; }
    catch (_error) { return [goal.goal_id, []]; }
  }));
  state.gateMap = new Map(results);
}

async function refreshBase() {
  const [cockpit, health, fleet, overview, approvals] = await Promise.allSettled([
    readApi("/api/cockpit"),
    readApi("/health"),
    requestJson("/api/fleet"),
    requestJson("/api/overview"),
    requestJson("/api/approvals"),
  ]);
  if (cockpit.status === "fulfilled") state.cockpit = cockpit.value;
  if (health.status === "fulfilled") state.health = health.value;
  if (fleet.status === "fulfilled") state.fleet = fleet.value;
  if (overview.status === "fulfilled") state.overview = overview.value;
  if (approvals.status === "fulfilled") state.approvals = approvals.value;
  await refreshCompanionProposals();
  setConnection("executor", cockpit.status === "fulfilled", cockpit.status === "fulfilled" ? "write sidecar online" : "write sidecar offline");
  setConnection("panel", fleet.status === "fulfilled", fleet.status === "fulfilled" ? "read BFF online" : "read BFF offline");
  await hydrateGateMap();
  renderToday();
  renderGoalSelect();
  renderHarvest();
  updateMetrics();
}

async function selectGoal(goalId) {
  if (!goalId) return;
  state.selectedGoalId = goalId;
  const [goal, gates, events, artifacts] = await Promise.all([
    readApi(`/api/goals/${goalId}`),
    readApi(`/api/goals/${goalId}/gates`),
    readApi(`/api/goals/${goalId}/events`),
    readApi(`/api/goals/${goalId}/artifacts`),
  ]);
  state.selectedGoal = goal;
  state.gates = gates;
  state.events = events;
  state.artifacts = artifacts;
  renderGoalSelect();
  renderPlanStudio();
  renderObserve();
  renderHarvest();
  if (state.operatorMetadata) renderOperator();
  connectStream(goalId);
}

async function openGoal(goalId, view) {
  if (!goalId) return;
  try {
    await selectGoal(goalId);
    activateView(view || "observe");
  } catch (error) {
    showToast(error.message, true);
  }
}

function connectStream(goalId) {
  if (state.stream) state.stream.close();
  if (typeof EventSource === "undefined") return;
  const streamState = document.getElementById("streamState");
  const source = new EventSource(`${EXECUTOR_BASE}/api/goals/${goalId}/stream`);
  state.stream = source;
  source.onopen = () => { if (streamState) streamState.textContent = "live SSE"; };
  source.onerror = () => { if (streamState) streamState.textContent = "SSE reconnecting"; };
  source.addEventListener("progress", (event) => {
    try {
      const value = JSON.parse(event.data);
      const key = `${value.ts || ""}:${value.action || value.kind || value.event_type || ""}`;
      const existing = new Set(state.events.map((row) => `${row.ts || ""}:${row.action || row.kind || row.event_type || ""}`));
      if (!existing.has(key)) state.events.push(value);
      state.events = state.events.slice(-500);
      renderEvents();
      renderHarvest();
      if (state.operatorNodeId && value?.node_id === state.operatorNodeId) {
        state.operatorSession = {
          ...(state.operatorSession || {}),
          events: state.events.filter((row) => row?.node_id === state.operatorNodeId),
        };
        renderOperatorSession();
      }
    } catch (_error) { /* malformed SSE item is ignored */ }
  });
}

async function performGoalAction(goalId, action) {
  if (!goalId) return showToast("先选择 goal", true);
  try {
    let result;
    if (action === "approve") result = await writeApi(`/api/goals/${goalId}/approve`);
    else if (action === "clarify") {
      const answer = window.prompt("补充任务类型、期望交付或执行边界：");
      if (!safeText(answer).trim()) return;
      result = await writeApi(`/api/goals/${goalId}/clarify`, "POST", { answer });
    }
    else if (action === "compile") result = await writeApi(`/api/goals/${goalId}/compile`, "POST", {});
    else if (action === "dispatch-codex") result = await writeApi(`/api/goals/${goalId}/dispatch`, "POST", { channel: "codex" });
    else if (action === "dispatch-manual") result = await writeApi(`/api/goals/${goalId}/dispatch`, "POST", { channel: "manual" });
    else if (action === "dispatch-auto") result = await writeApi(`/api/goals/${goalId}/dispatch`, "POST", { channel: "auto" });
    else if (action === "mark-running") result = await writeApi(`/api/goals/${goalId}/mark-running`);
    else if (action === "reconcile") result = await writeApi(`/api/goals/${goalId}/reconcile`);
    else if (action === "prepare-recovery") {
      const rationale = window.prompt("确认 next_action 后，说明为什么允许恢复或无缓存重跑：");
      if (!safeText(rationale).trim()) return;
      result = await writeApi(`/api/goals/${goalId}/prepare-recovery`, "POST", { rationale });
    }
    else if (action === "complete-direct") {
      const evidencePath = window.prompt("输入 project_root 内的完成证据文件绝对路径：");
      if (!safeText(evidencePath).trim()) return;
      result = await writeApi(`/api/goals/${goalId}/complete`, "POST", { evidence_path: evidencePath });
    }
    else if (action === "archive") result = await writeApi(`/api/goals/${goalId}/archive`);
    else if (action === "reject") {
      const rationale = window.prompt("为什么弃掉这个 goal？");
      if (!safeText(rationale).trim()) return;
      result = await writeApi(`/api/goals/${goalId}/reject`, "POST", { rationale });
    }
    state.selectedGoal = result;
    await refreshBase();
    await selectGoal(goalId);
    showToast(`动作完成：${action}`);
  } catch (error) {
    showToast(error.message, true);
  }
}

async function answerGate(goalId, gateId, decision, rationale) {
  try {
    const result = await writeApi(`/api/goals/${goalId}/gates/${gateId}/answer`, "POST", { decision, rationale, answered_by: "user" });
    await refreshBase();
    await selectGoal(goalId);
    showToast(result?.state === "READY_TO_RESUME" ? "gate answer 已落盘并重编译；可点击 Codex 续跑" : "gate 未获批准；goal 已安全停止且不会执行该节点");
  } catch (error) {
    showToast(error.message, true);
  }
}

async function previewArtifact(path) {
  try {
    const artifact = await readApi(`/api/goals/${state.selectedGoalId}/artifact?path=${encodeURIComponent(path)}`);
    document.getElementById("artifactPreview").textContent = visibleText(artifact?.content, "空产物");
  } catch (error) {
    showToast(error.message, true);
  }
}

async function loadAssets() {
  try {
    state.assets = await readApi("/api/assets");
    renderAssets();
  } catch (error) {
    showToast(error.message, true);
  }
}

async function createCapabilityGoal(kind, target, suggestedObjective) {
  if (!safeText(kind).trim() || !safeText(target).trim()) return showToast("能力目标缺失，刷新资产后重试", true);
  const objectiveInput = document.getElementById("capabilityObjectiveInput");
  const objective = safeText(objectiveInput?.value).trim() || visibleText(suggestedObjective, "核验选中能力并留下真实证据");
  const projectRoot = document.getElementById("projectRootInput")?.value || null;
  try {
    const created = await writeApi("/api/actions/goals", "POST", {
      kind,
      target,
      objective,
      project_root: projectRoot,
    });
    await refreshBase();
    await selectGoal(created.goal_id);
    activateView("orchestrate");
    if (objectiveInput) objectiveInput.value = "";
    showToast("已生成待批准能力计划；尚未执行任何节点");
  } catch (error) {
    showToast(error.message, true);
  }
}

function activateView(name) {
  state.view = name;
  const titleMap = { operator: "Fable 操作台", today: "异步收件箱", orchestrate: "Goal 计划台", observe: "Session 现场", assets: "资产活性台", harvest: "复盘沉淀坊", knowledge: "知识治理台" };
  for (const view of document.querySelectorAll(".view")) view.classList.toggle("active", view.id === `view-${name}`);
  for (const item of document.querySelectorAll(".nav-item")) item.classList.toggle("active", item.dataset.view === name);
  const pageTitle = document.getElementById("pageTitle");
  if (pageTitle) pageTitle.textContent = titleMap[name] || "agentOS";
  if (name === "assets" && !state.assets) loadAssets();
  if (name === "orchestrate" && !state.promptTemplates) loadPromptTemplates().catch(() => {});
  if (name === "operator" && !state.operatorCatalog) loadOperatorCatalog().then(refreshOperatorRuns).catch((error) => showToast(error.message, true));
}

function bindEvents() {
  for (const item of document.querySelectorAll(".nav-item")) item.addEventListener("click", () => activateView(item.dataset.view));
  for (const item of document.querySelectorAll("[data-go]")) item.addEventListener("click", () => activateView(item.dataset.go));
  document.getElementById("operatorTemplateSelect")?.addEventListener("change", updateOperatorTemplateForm);
  document.getElementById("operatorRunSelect")?.addEventListener("change", (event) => {
    if (event.target.value) selectOperatorRun(event.target.value).catch((error) => showToast(error.message, true));
  });
  document.getElementById("operatorRunForm")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const templateId = document.getElementById("operatorTemplateSelect").value;
    const template = operatorTemplateById(templateId);
    const subject = safeText(document.getElementById("operatorSubjectInput").value).trim();
    if (!template || !subject) return showToast("选择模板并写清本次目标", true);
    const parameters = {};
    if (templateId === "deep-research") parameters.topic = subject;
    else if (templateId === "adversarial-review") parameters.target = subject;
    else parameters.objective = subject;
    if (template.kind === "fanout") {
      parameters.lane_angles = safeText(document.getElementById("operatorLanesInput").value).split("\n").map((item) => item.trim()).filter(Boolean);
      parameters.n_lanes = Number(document.getElementById("operatorLaneCount").value);
      parameters.concurrency = Number(document.getElementById("operatorConcurrency").value);
      parameters.on_lane_error = document.getElementById("operatorLaneError").value;
    }
    const approvePlan = document.getElementById("operatorApprovePlan").checked;
    try {
      const created = await writeApi("/api/operator/runs", "POST", {
        template_id: templateId,
        parameters,
        project_root: document.getElementById("operatorProjectRoot").value.trim() || null,
        approve_plan: approvePlan,
      });
      await refreshBase();
      await refreshOperatorRuns();
      await selectOperatorRun(created.goal_id);
      showToast(approvePlan ? "版本化任务图已批准并启动真 CLI session" : "任务图已渲染；审阅后再批准执行");
    } catch (error) { showToast(error.message, true); }
  });
  document.getElementById("promptTemplateSelect")?.addEventListener("change", async (event) => {
    const key = event.target.value;
    if (!key) return;
    try {
      const templates = await loadPromptTemplates();
      const prompt = templates?.[key]?.prompt;
      if (prompt) document.getElementById("goalInput").value = prompt;
    } catch (error) { showToast(error.message, true); }
  });
  document.getElementById("coachGoalButton")?.addEventListener("click", () => coachCurrentGoal().catch((error) => showToast(error.message, true)));
  document.getElementById("goalSelect")?.addEventListener("change", (event) => selectGoal(event.target.value).catch((error) => showToast(error.message, true)));
  document.getElementById("goalForm")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const goal = document.getElementById("goalInput").value;
    const projectRoot = document.getElementById("projectRootInput").value.trim() || null;
    if (!safeText(goal).trim()) return showToast("目标不能为空", true);
    try {
      const created = await writeApi("/api/goals", "POST", { goal, project_root: projectRoot });
      document.getElementById("goalInput").value = "";
      await refreshBase();
      await selectGoal(created.goal_id);
      showToast("任务信封已生成；还没有执行任何节点");
    } catch (error) { showToast(error.message, true); }
  });
  document.getElementById("savePlanButton")?.addEventListener("click", async () => {
    if (!state.selectedGoalId || !state.selectedGoal?.plan_sha256) return showToast("没有可保存的草稿", true);
    try {
      const plan = JSON.parse(document.getElementById("planEditor").value);
      await writeApi(`/api/goals/${state.selectedGoalId}/plan`, "PUT", { expected_sha256: state.selectedGoal.plan_sha256, plan });
      await selectGoal(state.selectedGoalId);
      showToast("plan 草稿已保存，批准态已重置");
    } catch (error) { showToast(error.message, true); }
  });
  for (const node of document.querySelectorAll("[data-control]")) node.addEventListener("click", async () => {
    const rationale = document.getElementById("controlRationale").value;
    if (!state.selectedGoalId || !safeText(rationale).trim()) return showToast("先选择 goal 并填写介入原因", true);
    try {
      await writeApi(`/api/goals/${state.selectedGoalId}/control`, "POST", { action: node.dataset.control, rationale });
      await selectGoal(state.selectedGoalId);
      await refreshBase();
      showToast(`控制请求已记录：${node.dataset.control}`);
    } catch (error) { showToast(error.message, true); }
  });
  document.getElementById("reconcileButton")?.addEventListener("click", () => performGoalAction(state.selectedGoalId, "reconcile"));
  document.getElementById("wikiSearchForm")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const query = document.getElementById("wikiQueryInput").value;
    if (!safeText(query).trim()) return showToast("输入 wiki 查询", true);
    try {
      const result = await readApi(`/api/knowledge/search?q=${encodeURIComponent(query)}&limit=10`);
      renderKnowledgeResults("wikiSearchResults", result, "QMD 没找到匹配页。换一组关键词再试。");
    } catch (error) { showToast(error.message, true); }
  });
  document.getElementById("projectSearchForm")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const root = document.getElementById("documentSearchRoot").value;
    const query = document.getElementById("documentQueryInput").value;
    if (!safeText(root).trim() || !safeText(query).trim()) return showToast("项目根和查询都必填", true);
    try {
      const result = await readApi(`/api/documents/search?project_root=${encodeURIComponent(root)}&q=${encodeURIComponent(query)}&limit=15`);
      if (result?.index) {
        state.documentIndex = result.index;
        renderDocumentIndexStatus();
      }
      renderKnowledgeResults("documentSearchResults", result, "项目文档中没有找到匹配内容。可显式构建隔离 QMD 索引启用向量检索。");
    } catch (error) { showToast(error.message, true); }
  });
  document.getElementById("documentSearchRoot")?.addEventListener("change", (event) => {
    state.documentIndexPollRoot = "";
    const root = event.target.value;
    refreshDocumentIndexStatus(root)
      .then((status) => { if (status?.state === "BUILDING") pollDocumentIndex(root).catch((error) => showToast(error.message, true)); })
      .catch((error) => showToast(error.message, true));
  });
  document.getElementById("buildDocumentIndexButton")?.addEventListener("click", async () => {
    const root = safeText(document.getElementById("documentSearchRoot")?.value).trim();
    if (!root) return showToast("项目根不能为空", true);
    try {
      state.documentIndex = await writeApi("/api/documents/index", "POST", { project_root: root });
      renderDocumentIndexStatus();
      showToast("已显式启动隔离 QMD 索引；项目文件保持只读");
      pollDocumentIndex(root).catch((error) => showToast(error.message, true));
    } catch (error) { showToast(error.message, true); }
  });
  document.getElementById("documentAuditForm")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const root = document.getElementById("documentAuditRoot").value;
    if (!safeText(root).trim()) return showToast("项目根不能为空", true);
    try {
      state.documentAudit = await readApi(`/api/documents/audit?project_root=${encodeURIComponent(root)}`);
      document.getElementById("documentSearchRoot").value = root;
      renderDocumentAudit();
      refreshDocumentIndexStatus(root).catch(() => {});
      showToast("只读体检完成；没有移动或改写任何文档");
    } catch (error) { showToast(error.message, true); }
  });
  document.getElementById("createArchiveProposalButton")?.addEventListener("click", async () => {
    const paths = [...document.querySelectorAll(".archive-candidate-input:checked")].map((node) => node.dataset.path).filter(Boolean);
    if (!paths.length) return showToast("至少勾选一个过程稿候选", true);
    try {
      const created = await writeApi("/api/documents/archive-proposal", "POST", {
        project_root: state.documentAudit?.project_root,
        relative_paths: paths.slice(0, 200),
      });
      await refreshBase();
      await selectGoal(created.goal_id);
      activateView("orchestrate");
      showToast("已生成不可逆 gate 前的归档计划；尚未移动任何文件");
    } catch (error) { showToast(error.message, true); }
  });
  document.getElementById("sealForm")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!state.selectedGoalId) return showToast("先选择 completed goal", true);
    const wiki = document.getElementById("wikiPathsInput").value.split(",").map((value) => value.trim()).filter(Boolean);
    try {
      await writeApi(`/api/goals/${state.selectedGoalId}/seal`, "POST", {
        memory_md_path: document.getElementById("memoryPathInput").value || null,
        wiki_page_paths: wiki,
        trellis_mem_key: document.getElementById("trellisKeyInput").value || null,
        retro_summary: document.getElementById("retroInput").value,
        write_memory_card: document.getElementById("writeMemoryCardInput").checked,
        stage_wiki_proposal: document.getElementById("stageWikiProposalInput").checked,
      });
      await refreshBase();
      await selectGoal(state.selectedGoalId);
      const wroteCard = document.getElementById("writeMemoryCardInput").checked;
      const stagedWiki = document.getElementById("stageWikiProposalInput").checked;
      showToast(stagedWiki ? "已写 memory/seal，并在 raw-staging 留下待 review 提议" : (wroteCard ? "项目 memory card 与 seal.json 已写入并标记 FILED" : "已按人工选择仅写 seal 指针"));
    } catch (error) { showToast(error.message, true); }
  });
}

function tickClock() {
  const clock = document.getElementById("clock");
  if (clock) clock.textContent = new Date().toLocaleTimeString();
}

async function start() {
  bindEvents();
  tickClock();
  setInterval(tickClock, 1000);
  await refreshBase();
  await loadOperatorCatalog().catch((error) => showToast(error.message, true));
  await refreshOperatorRuns().catch(() => []);
  const initialDocumentRoot = document.getElementById("documentSearchRoot")?.value;
  if (initialDocumentRoot) {
    const indexStatus = await refreshDocumentIndexStatus(initialDocumentRoot).catch(() => null);
    if (indexStatus?.state === "BUILDING") pollDocumentIndex(initialDocumentRoot).catch(() => {});
  }
  if (state.operatorRuns[0]) await selectOperatorRun(state.operatorRuns[0].goal_id).catch(() => {});
  else if (state.cockpit.goals?.[0]) await selectGoal(state.cockpit.goals[0].goal_id).catch(() => {});
  state.pollTimer = setInterval(async () => {
    await refreshBase();
    if (state.view === "operator") await refreshOperatorRuns().catch(() => []);
    if (state.selectedGoalId) {
      try {
        const [goal, events, artifacts] = await Promise.all([
          readApi(`/api/goals/${state.selectedGoalId}`),
          readApi(`/api/goals/${state.selectedGoalId}/events`),
          readApi(`/api/goals/${state.selectedGoalId}/artifacts`),
        ]);
        state.selectedGoal = goal;
        state.events = events;
        state.artifacts = artifacts;
        renderPlanStudio();
        renderObserve();
        if (state.operatorMetadata) {
          if (state.operatorNodeId) {
            state.operatorSession = await readApi(`/api/operator/runs/${state.selectedGoalId}/nodes/${encodeURIComponent(state.operatorNodeId)}/session?limit=500`);
          }
          renderOperator();
        }
      } catch (_error) { /* connection indicators update on the next base poll */ }
    }
  }, POLL_MS);
}

if (typeof window !== "undefined") {
  window.__AVOS_TEST__ = {
    safeText,
    visibleText,
    resolveExecutorBase,
    renderToday,
    renderAttention,
    renderRunning,
    renderCompleted,
    renderMobileStatus,
    renderDocumentAudit,
    renderDocumentIndexStatus,
    renderDag,
    renderOperatorSession,
    renderRoute,
    stateTone,
  };
  if (window.__AVOS_TEST_MODE__ !== true) start().catch((error) => showToast(error.message, true));
}
