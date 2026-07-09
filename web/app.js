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
