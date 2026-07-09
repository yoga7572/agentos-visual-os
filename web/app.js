const POLL_MS = 30000;
const statusClass = {
  ok: "status-ok",
  empty: "status-empty",
  degraded: "status-degraded",
  error: "status-error",
};
let selectedSourceId = null;
let trellisMemBuckets = [];
let codexTailState = { file: null, token: null, timer: null };

function text(value) {
  return value == null ? "" : String(value);
}

function el(tag, className, content) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (content != null) node.textContent = content;
  return node;
}

async function getJson(url) {
  const response = await fetch(url, { method: "GET", cache: "no-store" });
  if (!response.ok) throw new Error(`${url} ${response.status}`);
  return response.json();
}

function renderApprovals(items) {
  const root = document.getElementById("approvals");
  const meta = document.getElementById("approvalsMeta");
  root.replaceChildren();
  meta.textContent = `${items.length} items · ${new Date().toLocaleTimeString()}`;

  for (const item of items) {
    const card = el("article", "approval-card");
    const header = el("div", "approval-header");
    header.append(el("h3", "", text(item.title)));
    header.append(el("span", "risk", text(item.risk_label)));
    card.append(header);
    card.append(el("p", "summary", text(item.summary)));

    const paths = el("div", "paths");
    for (const path of item.artifact_paths || []) paths.append(el("code", "path", path));
    if (item.deploy_pointer) paths.append(el("code", "path", `deploy: ${item.deploy_pointer}`));
    card.append(paths);

    const commands = el("div", "commands");
    for (const command of item.commands || []) {
      const row = el("div", "command-row");
      row.append(el("pre", "command-text", text(command.text)));
      if (command.copyable === true) {
        const button = el("button", "copy-button", "copy");
        button.type = "button";
        button.addEventListener("click", async () => {
          await navigator.clipboard.writeText(command.text);
          button.textContent = "copied";
          setTimeout(() => (button.textContent = "copy"), 1200);
        });
        row.append(button);
      } else {
        row.append(el("span", "display-only", "display-only"));
      }
      commands.append(row);
    }
    card.append(commands);
    root.append(card);
  }
}

function sourceSummary(result) {
  const data = result.data || {};
  if (data.id === "skills") return `${data.count || 0} skills`;
  if (data.id === "hooks") return `${data.count || 0} events · ${data.item_count || 0} hooks`;
  if (data.id === "mcp-config") return `${data.count || 0} declared servers`;
  if (data.id === "tmux") return `${data.count || 0} panes · ${(data.sockets_checked || []).length} sockets`;
  if (data.id === "trellis-tasks") return `${data.count || 0} tasks · ${(data.parse_failures || []).length} failures`;
  if (data.id === "trellis-mem") return "user-triggered search";
  if (data.id === "claude-sessions") {
    const building = data.building ? " · building" : "";
    return `${data.project_count || 0} projects · ${data.session_file_count || 0} sessions · ${data.memory_file_count || 0} memory${building}`;
  }
  if (data.id === "codex-events") return `${data.count || 0} event files · ${data.scan_ms ?? 0}ms`;
  if (data.id === "qmd-freshness") {
    const stale = data.stale === true ? "stale" : "fresh";
    return `${data.doc_count || 0} indexed · delta ${data.delta_seconds ?? "n/a"}s · ${stale}`;
  }
  if (data.id === "agentos-runs") {
    const partial = result.partial === true ? " · partial" : "";
    return `${data.count || 0} runs · ${data.scan_ms ?? 0}ms${partial}`;
  }
  return `${(data.items || []).length} items`;
}

function renderValue(value) {
  if (value == null) return "";
  if (typeof value === "string" || typeof value === "number" || typeof value === "boolean") return String(value);
  return JSON.stringify(value, null, 2);
}

function renderSourceDetail(result) {
  const root = document.getElementById("sourceDetail");
  const meta = document.getElementById("detailMeta");
  const data = result.data || {};
  const items = data.items || [];
  root.replaceChildren();
  meta.textContent = `${text(data.name || data.id)} · ${result.status} · ${items.length}/${data.total_items ?? items.length} shown`;

  if (!items.length) {
    if (data.id === "tmux") renderTmux(root, result);
    else if (data.id === "trellis-mem") renderTrellisMem(root);
    else if (data.id === "claude-sessions") renderClaudeSessions(root, result);
    else if (data.id === "codex-events") renderCodexEvents(root, result);
    else if (data.id === "qmd-freshness") renderQmdFreshness(root, result);
    else root.append(el("p", "empty-detail", "no items"));
    return;
  }

  if (data.id === "agentos-runs") {
    renderAgentosRuns(root, items);
    return;
  }
  if (data.id === "tmux") {
    renderTmux(root, result);
    return;
  }
  if (data.id === "trellis-tasks") {
    renderTrellisTasks(root, result);
    return;
  }
  if (data.id === "trellis-mem") {
    renderTrellisMem(root);
    return;
  }
  if (data.id === "claude-sessions") {
    renderClaudeSessions(root, result);
    return;
  }
  if (data.id === "codex-events") {
    renderCodexEvents(root, result);
    return;
  }
  if (data.id === "qmd-freshness") {
    renderQmdFreshness(root, result);
    return;
  }

  for (const item of items) {
    const card = el("article", "detail-card");
    const title = item.name || item.event || item.basename || item.dir_name || item.url_host || "item";
    card.append(el("h3", "", text(title)));
    const rows = el("dl", "detail-fields");
    for (const [key, value] of Object.entries(item)) {
      const dt = el("dt", "", key);
      const dd = el("dd", "", renderValue(value));
      rows.append(dt, dd);
    }
    card.append(rows);
    root.append(card);
  }
}

function renderQmdFreshness(root, result) {
  const data = result.data || {};
  const card = el("article", `detail-card qmd-card ${data.stale === true ? "qmd-stale" : "qmd-fresh"}`);
  card.append(el("h3", "", data.stale === true ? "QMD index stale" : "QMD index fresh"));
  card.append(el("p", "summary", text(result.reason)));
  const rows = el("dl", "detail-fields");
  for (const key of ["index_last_updated", "wiki_latest_mtime", "wiki_latest_file", "delta_seconds", "stale", "doc_count", "wiki_doc_count", "source"]) {
    rows.append(el("dt", "", key), el("dd", "", renderValue(data[key])));
  }
  card.append(rows);
  root.append(card);
}

async function renderClaudeSessions(root, result) {
  const data = result.data || {};
  if (data.building) {
    root.append(el("p", "empty-detail", "index building in background; overview stays available"));
    return;
  }
  for (const project of data.items || []) {
    const card = el("article", "detail-card session-project");
    const header = el("div", "run-header");
    const title = el("div", "run-title");
    title.append(el("h3", "", `${text(project.title)} · ${project.session_count || 0} sessions`));
    title.append(el("p", "summary", `MEMORY.md: ${project.memory_md_present === true} · latest ${text(project.latest_mtime || "none")}`));
    header.append(title);
    const button = el("button", "copy-button", "open sessions");
    button.type = "button";
    header.append(button);
    const list = el("div", "session-list");
    card.append(header, list);
    button.addEventListener("click", async () => {
      list.replaceChildren(el("p", "summary", "loading session files"));
      try {
        const payload = await getJson(`/api/sources/claude-sessions/files?project=${encodeURIComponent(project.id)}`);
        list.replaceChildren();
        for (const file of payload.data?.items || []) {
          const row = el("div", "session-row");
          row.append(el("span", "task-status", `${file.line_count || 0} lines`));
          row.append(el("strong", "", text(file.title)));
          const open = el("button", "mini-button", "timeline");
          open.type = "button";
          row.append(open);
          const timeline = el("div", "event-timeline");
          open.addEventListener("click", async () => {
            timeline.replaceChildren(el("p", "summary", "loading timeline"));
            const params = new URLSearchParams({ project: project.id, file: file.id });
            const detail = await getJson(`/api/sources/claude-sessions/session?${params.toString()}`);
            timeline.replaceChildren();
            for (const event of detail.data?.items || []) timeline.append(renderTimelineEvent(event));
            if (!(detail.data?.items || []).length) timeline.append(el("p", "empty-detail", "no timeline rows"));
          });
          list.append(row, timeline);
        }
        if (!(payload.data?.items || []).length) list.append(el("p", "empty-detail", "no session files"));
      } catch (error) {
        list.replaceChildren(el("p", "run-error", `session list error: ${error.message}`));
      }
    });
    root.append(card);
  }
}

function renderTimelineEvent(event) {
  const row = el("div", "timeline-row");
  row.append(el("span", "event-type", text(event.type)));
  if (event.item_type) row.append(el("span", "event-item", text(event.item_type)));
  if (event.tool_name) row.append(el("span", "event-item", `tool ${text(event.tool_name)}`));
  row.append(el("span", "event-time", text(event.timestamp || "no timestamp")));
  return row;
}

function renderCodexEvents(root, result) {
  const data = result.data || {};
  const shell = el("div", "codex-shell");
  const list = el("div", "codex-file-list");
  const timeline = el("div", "event-timeline codex-timeline");
  timeline.id = "codexTimeline";
  shell.append(list, timeline);
  root.append(shell);
  for (const file of data.items || []) {
    const row = el("button", "codex-file", `${text(file.basename)} · ${file.line_count_est || 0} lines`);
    row.type = "button";
    row.addEventListener("click", () => startCodexTail(file));
    list.append(row);
  }
  if (!(data.items || []).length) list.append(el("p", "empty-detail", "no codex event files"));
}

async function pollCodexTail() {
  if (!codexTailState.file || !codexTailState.token) return;
  const timeline = document.getElementById("codexTimeline");
  if (!timeline) return;
  const params = new URLSearchParams({ file: codexTailState.file, token: codexTailState.token });
  try {
    const payload = await getJson(`/api/sources/codex-events/tail?${params.toString()}`);
    codexTailState.token = payload.data?.next_token || codexTailState.token;
    if (payload.data?.reset) timeline.append(el("div", "tail-reset", `reset: ${payload.data.reset_reason || "generation"}`));
    for (const event of payload.data?.items || []) timeline.append(renderTimelineEvent(event));
    if (payload.partial === true) timeline.append(el("div", "tail-partial", `partial: ${payload.data?.bad_line_count || 0} bad lines skipped`));
  } catch (error) {
    timeline.append(el("p", "run-error", `tail error: ${error.message}`));
    clearInterval(codexTailState.timer);
    codexTailState.timer = null;
  }
}

function startCodexTail(file) {
  codexTailState.file = file.id;
  codexTailState.token = file.token;
  const timeline = document.getElementById("codexTimeline");
  if (timeline) timeline.replaceChildren(el("p", "summary", `tailing ${text(file.basename)} every 15s`));
  if (codexTailState.timer) clearInterval(codexTailState.timer);
  pollCodexTail();
  codexTailState.timer = setInterval(pollCodexTail, 15000);
}

function renderTmux(root, result) {
  const data = result.data || {};
  const sockets = data.sockets_checked || [];
  if (result.status === "empty") {
    const card = el("article", "detail-card tmux-empty");
    card.append(el("h3", "", "tmux 未运行"));
    card.append(el("p", "summary", `checked sockets: ${sockets.join(", ") || "none"}`));
    root.append(card);
    return;
  }
  for (const item of data.items || []) {
    const card = el("article", "detail-card tmux-pane");
    card.append(el("h3", "", `${text(item.socket)} · ${text(item.session_name)}:${text(item.window_index)}.${text(item.pane_index)}`));
    card.append(el("p", "summary", `${text(item.pane_current_command)} · pid ${text(item.pane_pid)}`));
    card.append(el("code", "path", text(item.pane_current_path)));
    root.append(card);
  }
}

function renderTrellisTasks(root, result) {
  const data = result.data || {};
  const failures = data.parse_failures || [];
  if (failures.length) {
    const warn = el("div", "task-warning", `解析失败 ${failures.length} 项，当前结果为 partial`);
    root.append(warn);
  }
  const groups = new Map();
  for (const item of data.items || []) {
    const key = item.project || "unknown";
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(item);
  }
  for (const [project, rows] of groups) {
    const card = el("article", "detail-card task-project");
    const counts = rows.reduce((acc, item) => {
      const key = item.status || "<none>";
      acc[key] = (acc[key] || 0) + 1;
      return acc;
    }, {});
    card.append(el("h3", "", `${project} · ${rows.length} tasks`));
    card.append(el("p", "summary", Object.entries(counts).map(([key, value]) => `${key}:${value}`).join(" · ")));
    const list = el("div", "task-list");
    for (const item of rows.slice(0, 12)) {
      const row = el("div", "task-row");
      row.append(el("span", "task-status", text(item.status)));
      row.append(el("strong", "", text(item.task_id)));
      row.append(el("span", "", text(item.title || item.assignee || item.priority)));
      list.append(row);
    }
    card.append(list);
    root.append(card);
  }
}

async function renderTrellisMem(root) {
  const card = el("article", "detail-card mem-card");
  card.append(el("h3", "", "trellis mem search"));
  const form = el("form", "mem-form");
  const select = document.createElement("select");
  const input = document.createElement("input");
  input.type = "search";
  input.placeholder = "keyword, max 100 chars";
  input.maxLength = 100;
  const button = el("button", "copy-button", "search");
  button.type = "submit";
  form.append(select, input, button);
  const meta = el("p", "summary", "loading buckets");
  const results = el("div", "mem-results");
  card.append(form, meta, results);
  root.append(card);

  try {
    const payload = await getJson("/api/sources/trellis-mem/buckets");
    trellisMemBuckets = payload.data?.items || [];
    select.replaceChildren(...trellisMemBuckets.map((bucket) => {
      const option = document.createElement("option");
      option.value = bucket.id;
      option.textContent = `${bucket.label} (${bucket.sessions})`;
      return option;
    }));
    meta.textContent = `${trellisMemBuckets.length} buckets · UI sends bucket id only`;
  } catch (error) {
    meta.textContent = `bucket load error: ${error.message}`;
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    results.replaceChildren();
    meta.textContent = "searching";
    const params = new URLSearchParams({ bucket: select.value, q: input.value });
    try {
      const payload = await getJson(`/api/sources/trellis-mem/search?${params.toString()}`);
      meta.textContent = `${payload.status} · ${payload.data?.count || 0} hits`;
      for (const item of payload.data?.items || []) {
        const row = el("article", "mem-result");
        row.append(el("h3", "", `${text(item.session_id)} · score ${text(item.score)}`));
        row.append(el("p", "summary", `${text(item.cwd)} · hits ${text(item.hit_count)} · ${text(item.updated)}`));
        for (const snippet of item.excerpts || []) row.append(el("p", "excerpt", text(snippet)));
        results.append(row);
      }
    } catch (error) {
      meta.textContent = `search error: ${error.message}`;
    }
  });
}

function healthClass(value) {
  if (value === "ok") return "health-ok";
  if (value === "pid_dead" || value === "failed" || value === "crashed") return "health-dead";
  if (String(value).startsWith("unknown") || value === "legacy") return "health-unknown";
  return "health-stale";
}

function renderBadge(label, value) {
  return el("span", `run-badge ${healthClass(value)}`, `${label}: ${text(value)}`);
}

function renderAgentosRuns(root, items) {
  for (const item of items) {
    const card = el("article", `detail-card run-card ${item.kind === "legacy" ? "run-legacy" : ""}`);
    const header = el("div", "run-header");
    const title = el("div", "run-title");
    title.append(el("h3", "", text(item.runTag || "run")));
    title.append(el("p", "run-plan", text(item.plan_id || item.runRoot)));
    header.append(title);
    const badges = el("div", "run-badges");
    badges.append(renderBadge("state", item.state));
    badges.append(renderBadge("panel", item.panel_health));
    if (item.kind === "legacy") badges.append(el("span", "run-badge health-unknown", "legacy"));
    header.append(badges);
    card.append(header);

    const metrics = el("div", "run-metrics");
    const status = item.node_status || {};
    for (const key of ["done", "failed", "running", "pending"]) {
      metrics.append(el("span", `node-pill node-${key}`, `${key} ${status[key] ?? 0}`));
    }
    card.append(metrics);

    if ((item.pending_gates || []).length) {
      const gates = el("div", "run-alert", `pending gates: ${item.pending_gates.join(", ")}`);
      card.append(gates);
    }

    const action = item.next_action || {};
    if (action.kind || action.reason) {
      card.append(el("p", "run-action", `${text(action.kind || "next")}: ${text(action.reason)}`));
    }

    const footer = el("div", "run-footer");
    footer.append(el("code", "path", text(item.runRoot)));
    if (item.updated_at) footer.append(el("span", "", `updated ${text(item.updated_at)}`));
    if (item.heartbeat_at) footer.append(el("span", "", `heartbeat ${text(item.heartbeat_at)}`));
    card.append(footer);

    if (item.gates) {
      card.append(el("p", "run-gates", `gate audit: ${item.gates.total} total · ${item.gates.suppressed} suppressed · selected ${item.gates.selected_rules.join(", ") || "none"}`));
    }
    if (item.last_error) card.append(el("p", "run-error", text(item.last_error)));
    root.append(card);
  }
}

async function loadSourceDetail(sourceId) {
  selectedSourceId = sourceId;
  const root = document.getElementById("sourceDetail");
  document.getElementById("detailMeta").textContent = `loading ${sourceId}`;
  root.replaceChildren();
  try {
    renderSourceDetail(await getJson(`/api/sources/${encodeURIComponent(sourceId)}?limit=50`));
  } catch (error) {
    document.getElementById("detailMeta").textContent = `error: ${error.message}`;
  }
}

function renderHealthBar(summary) {
  const bar = document.getElementById("healthBar");
  const ok = summary?.ok_count || 0;
  const degraded = summary?.degraded_count || 0;
  const errors = summary?.error_count || 0;
  const empty = summary?.empty_count || 0;
  const status = errors > 0 ? "error" : degraded > 0 ? "degraded" : empty > 0 ? "empty" : "ok";
  bar.className = `health-bar ${statusClass[status] || "status-empty"}`;
  bar.textContent = `ok ${ok} · degraded ${degraded} · error ${errors} · empty ${empty}`;
}

function renderOverview(payload) {
  const items = Array.isArray(payload) ? payload : payload.sources || [];
  const summary = Array.isArray(payload) ? null : payload.summary || {};
  const root = document.getElementById("overview");
  const meta = document.getElementById("overviewMeta");
  root.replaceChildren();
  renderHealthBar(summary);
  meta.textContent = `${items.length} cards · ${new Date().toLocaleTimeString()}`;

  for (const result of items) {
    const data = result.data || {};
    const card = el("article", `source-card ${statusClass[result.status] || ""}`);
    const top = el("div", "source-top");
    top.append(el("h3", "", text(data.name || data.id)));
    top.append(el("span", "status", text(result.status)));
    card.append(top);
    card.append(el("p", "reason", text(result.reason)));
    const facts = el("div", "facts");
    facts.append(el("span", "", sourceSummary(result)));
    facts.append(el("span", "", `adapter: ${text(data.adapter)}`));
    facts.append(el("span", "", `error: ${text(result.error_code)}`));
    facts.append(el("span", "", `partial: ${result.partial === true}`));
    facts.append(el("span", "", `at: ${text(result.collected_at)}`));
    card.append(facts);
    card.tabIndex = 0;
    card.role = "button";
    card.addEventListener("click", () => loadSourceDetail(data.id));
    card.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") loadSourceDetail(data.id);
    });
    root.append(card);
  }
}

async function refresh() {
  try {
    const [approvals, overview] = await Promise.all([getJson("/api/approvals"), getJson("/api/overview")]);
    renderApprovals(approvals);
    renderOverview(overview);
    if (selectedSourceId) await loadSourceDetail(selectedSourceId);
  } catch (error) {
    document.getElementById("approvalsMeta").textContent = `error: ${error.message}`;
    document.getElementById("overviewMeta").textContent = `error: ${error.message}`;
  }
}

refresh();
setInterval(refresh, POLL_MS);
