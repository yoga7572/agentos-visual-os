const POLL_MS = 30000;
const statusClass = {
  ok: "status-ok",
  empty: "status-empty",
  degraded: "status-degraded",
  error: "status-error",
};
let selectedSourceId = null;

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
    root.append(el("p", "empty-detail", "no items"));
    return;
  }

  if (data.id === "agentos-runs") {
    renderAgentosRuns(root, items);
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

function renderOverview(items) {
  const root = document.getElementById("overview");
  const meta = document.getElementById("overviewMeta");
  root.replaceChildren();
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
