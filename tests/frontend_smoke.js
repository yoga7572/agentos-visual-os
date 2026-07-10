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

const visible = [...nodes.values()].map((node) => node.textContent).join('\n');
if (/undefined|null/.test(visible)) throw new Error(`literal leak in rendered text: ${visible}`);
if (!visible.includes('待批准项') || !visible.includes('目标缺失')) throw new Error(`fallback copy missing: ${visible}`);
console.log('frontend smoke ok');
