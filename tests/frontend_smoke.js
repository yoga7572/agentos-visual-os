const fs = require('fs');
const vm = require('vm');

class Element {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.className = '';
    this.hidden = false;
    this.attributes = {};
    this.listeners = {};
    this.style = {};
    this.dataset = {};
    this.value = '';
    this._text = '';
  }
  append(...nodes) { for (const node of nodes) this.children.push(node); }
  replaceChildren(...nodes) { this.children = []; this.append(...nodes); }
  set textContent(value) { this._text = value == null ? '' : String(value); this.children = []; }
  get textContent() { return [this._text, ...this.children.map((child) => child && child.textContent || '')].join(''); }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  addEventListener(name, fn) { this.listeners[name] = fn; }
}

const nodes = new Map();
const document = {
  createElement(tag) { return new Element(tag); },
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Element('div'));
    return nodes.get(id);
  },
};

const context = {
  console,
  document,
  window: { __AVOS_TEST_MODE__: true },
  fetch: async () => { throw new Error('fetch disabled in smoke'); },
  setInterval,
  clearInterval,
  setTimeout,
};
vm.createContext(context);
vm.runInContext(fs.readFileSync('web/app.js', 'utf8'), context, { filename: 'web/app.js' });

const api = context.window.__AVOS_TEST__;
api.renderToday(
  {
    waiting: [{ goal_id: 'g-one', redacted_title: undefined, state: 'PENDING_APPROVAL', route: null, risk: undefined }],
    running: [{ goal_id: 'g-two', redacted_title: null, state: 'RUNNING', runtime: { node_counts: { done: 1, pending: 2 }, heartbeat_at: null } }],
    completed: [{ goal_id: 'g-three', redacted_title: undefined, state: 'COMPLETED', updated_at: null }],
  },
  { rows: [{ host_kind: 'cc', project: undefined, last_action: { type: null, ago_seconds: undefined } }], recent_ended: [] },
  [{ id: 'approval', status: 'pending', title: undefined, risk_label: null, commands: [] }],
);
api.renderDag(document.getElementById('smokeDag'), {
  nodes: [{ id: 'node', status: null, deps: [], agent: { type: undefined, model: null }, brief: { objective: undefined }, outputs: {} }],
}, { node_status: {} });
api.renderDag(document.getElementById('operatorDag'), {
  nodes: [{ id: 'lane_1', status: 'RUNNING', deps: [], agent: { type: 'claude', model: undefined }, brief: { objective: null } }],
}, { node_status: { lane_1: 'RUNNING' }, provider_sessions: {} }, () => {}, 'lane_1');
api.renderOperatorSession({
  node_id: 'lane_1',
  provider: 'claude',
  session: { session_id: undefined },
  events: [
    { event_type: 'assistant', ts: null, text_preview: undefined, tool_names: ['Read'], seq: 1, usage: { output_tokens: 0 } },
    { event_type: 'result', is_error: true, terminal_reason: 'api_error', ts: null, seq: 2, usage: { output_tokens: 0 } },
  ],
});
api.renderDocumentAudit({
  documents: 3,
  lines: 20,
  counts: { ssot: 1, formal: 1, process: 1, stale: 0, archived: 0 },
  archive_candidates: [{ path: 'scratchpad/audit.md', category: 'process', reason: undefined }],
  truncated: false,
});
api.renderDocumentIndexStatus({ state: 'READY', qmd_available: true, updated_at: null });

if (api.resolveExecutorBase({ hostname: 'mac.tail.example', protocol: 'https:', origin: 'https://mac.tail.example', port: '' }) !== 'https://mac.tail.example/executor') {
  throw new Error('remote executor base must use the authenticated same-origin tunnel path');
}
if (api.resolveExecutorBase({ hostname: '127.0.0.1', protocol: 'http:', origin: 'http://127.0.0.1:6890', port: '6890' }) !== 'http://127.0.0.1:6891') {
  throw new Error('local executor base must preserve the two-port boundary');
}

const visible = [...nodes.values()].map((node) => node.textContent).join('\n');
if (/undefined|null/.test(visible)) throw new Error(`literal leak in rendered text: ${visible}`);
if (!visible.includes('待批准项') || !visible.includes('目标缺失')) throw new Error(`fallback copy missing: ${visible}`);
if (!visible.includes('向量索引可用')) throw new Error(`project index status missing: ${visible}`);
if (!visible.includes('点入等待 session') || !visible.includes('尚未绑定 session id')) throw new Error(`operator session fallback missing: ${visible}`);
if (!visible.includes('API ERROR') || !visible.includes('api_error')) throw new Error(`operator provider error missing: ${visible}`);
console.log('frontend smoke ok');
