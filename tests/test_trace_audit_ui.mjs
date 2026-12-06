import { readLocaleSource, readRuntimeSource } from "./frontend_runtime_source.mjs";
import assert from 'node:assert/strict';
import test from 'node:test';
import vm from 'node:vm';
const source = readRuntimeSource();
class Element {
  children = []; dataset = {}; listeners = {}; selectors = new Map(); _html = ''; textContent = '';
  set innerHTML(value) { this._html = value; this.children = []; }
  get innerHTML() { return this._html; }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  querySelector(name) {
    if (name === 'details') {
      if (!this.innerHTML.includes('<details')) return null;
      return this.details ??= new Element();
    }
    if (!this.selectors.has(name)) this.selectors.set(name, new Element());
    return this.selectors.get(name);
  }
  remove() { this.parent.children.splice(this.parent.children.indexOf(this), 1); }
  insertBefore(item, before) {
    if (item.parent) item.remove();
    this.children.splice(before ? this.children.indexOf(before) : this.children.length, 0, item);
    item.parent = this;
  }
}
function harness() {
  const elements = new Map();
  const state = {auditEvents: [], auditStoredEvents: [], auditCursor: 0, auditPage: 0,
    auditCategory: 'all', auditRunId: 'a', auditRequestGeneration: 0, auditRuns: []};
  const context = vm.createContext({state, listen: (target, type, listener) => target.addEventListener(type, listener), document: {createElement: () => new Element()},
    $: (id) => { if (!elements.has(id)) elements.set(id, new Element()); return elements.get(id); },
    escapeHtml: String, jsonPretty: JSON.stringify, humanizeAgentNode: String,
    humanizeStatus: String, formatDuration: String, formatTokenCount: String,
    humanizeError: String, iconMarkup: () => '', window: {clearTimeout() {}},
  });
  vm.runInContext(readLocaleSource(), context);
  vm.runInContext(source.slice(source.indexOf('function auditEventMatches('), source.indexOf('const apiClient =')), context);
  context.renderAuditRuns = () => {};
  context.renderAuditDetail = () => context.renderAuditTimeline();
  context.scheduleAuditPoll = () => {};
  return {context, state, elements};
}
const event = (sequence, type = 'node_completed') => ({sequence, type, output: {text: 'payload'}, status: 'running'});

test('answer fragments fold before pagination, and raw mode preserves stored events in sequence', () => {
  const {context: c, state, elements} = harness();
  const fragments = Array.from({length: 205}, (_, index) => event(index + 5, 'answer_delta'));
  state.auditStoredEvents = [
    event(1, 'tool_started'), event(2, 'answer_delta'), event(3, 'answer_delta'),
    event(4, 'answer_reset'), ...fragments, event(210, 'run_completed'),
  ];
  state.auditEvents = [...state.auditStoredEvents, {...event(211, 'tool_result'), reconstructed: true}];
  state.auditRunBody = {status: 'completed', result: {answer: 'payload'.repeat(205)}};
  c.renderAuditTimeline();
  const list = elements.get('trace-audit-timeline');
  assert.deepEqual(list.children.map(row => row.auditEvent.type),
    ['tool_started', 'answer_group', 'answer_group', 'run_completed', 'tool_result']);
  assert.match(list.children[1].innerHTML, /临时输出已清空/);
  assert.match(list.children[2].innerHTML, /最终回答/);
  assert.match(list.children[2].innerHTML, /205 个文本片段/);
  assert.match(list.children[2].innerHTML, /#5–#209/);
  assert.equal(elements.get('trace-audit-next').disabled, true);
  const details = list.children[2].querySelector('details');
  details.open = true;
  details.listeners.toggle();
  assert.equal(details.querySelector('code').textContent, state.auditRunBody.result.answer);

  state.auditRawEvents = true;
  c.renderAuditTimeline();
  assert.equal(list.children.length, 100);
  assert.equal(list.children[3].auditEvent, state.auditStoredEvents[3]);
  assert.equal(elements.get('trace-audit-visible-count').textContent, '210 条事件');
  state.auditPage = 2;
  c.renderAuditTimeline();
  assert.equal(list.children.at(-1).auditEvent, state.auditStoredEvents.at(-1));
});

test('live fragments update the expanded row in place and preserve interleaved events', () => {
  const {context: c, state, elements} = harness();
  state.auditEvents = [event(1, 'answer_delta')];
  c.renderAuditTimeline();
  const list = elements.get('trace-audit-timeline');
  const row = list.children[0];
  const details = row.querySelector('details');
  details.open = true;
  details.listeners.toggle();

  state.auditEvents.push(event(2, 'answer_delta'));
  c.renderAuditTimeline();
  assert.equal(list.children[0], row);
  assert.equal(details.open, true);
  assert.equal(details.querySelector('code').textContent, 'payloadpayload');

  state.auditEvents.push(event(3, 'usage'), event(4, 'answer_delta'), event(5, 'answer_reset'),
    event(6, 'retry'), event(7, 'answer_delta'), event(8, 'run_failed'));
  state.auditRunBody = {status: 'failed', result: {answer: 'payload'}};
  c.renderAuditTimeline();
  assert.deepEqual(list.children.map(item => item.auditEvent.type),
    ['answer_group', 'usage', 'answer_group', 'retry', 'answer_group', 'run_failed']);
  assert.equal(list.children[0], row);
  assert.equal(row.querySelector('h3').textContent, '临时输出已清空');
  assert.match(list.children[2].innerHTML, /临时输出已清空/);
  assert.match(list.children[4].innerHTML, /回答输出/);
});

test('10,000 events render only one page and lazily format expanded payloads', () => {
  const {context: c, state, elements} = harness();
  state.auditEvents = Array.from({length: 10000}, (_, i) => event(i + 1));
  let calls = 0; c.jsonPretty = (value) => { calls++; return JSON.stringify(value); };
  c.renderAuditTimeline();
  const list = elements.get('trace-audit-timeline');
  assert.equal(list.children.length, 100); assert.equal(calls, 0);
  const first = list.children[0]; const details = first.querySelector('details');
  details.open = true; details.listeners.toggle(); details.listeners.toggle();
  assert.equal(calls, 1); assert.match(details.querySelector('code').textContent, /payload/);
  c.renderAuditTimeline(); assert.equal(list.children[0], first); assert.equal(details.open, true);
  state.auditPage = 99; c.renderAuditTimeline();
  assert.equal(list.children[0].auditEvent.sequence, 9901);
  assert.equal(elements.get('trace-audit-next').disabled, true);
  state.auditCategory = 'tool'; c.renderAuditTimeline();
  assert.equal(state.auditPage, 0); assert.match(list.innerHTML, /没有审计事件/);
});

test('incremental requests deduplicate persisted events and never advance cursor with reconstructed rows', async () => {
  const {context: c, state} = harness(); const urls = [];
  let run = {run_id:'a', result:{tool_calls:[{call_id:'missing', name:'read'}]}};
  let incoming = [event(1), event(2)];
  c.fetchJson = async (url) => { urls.push(url); return url.includes('/events?') ? {events:incoming} : run; };
  await c.loadAuditRun('a');
  assert.equal(state.auditCursor, 2); assert.equal(state.auditEvents.length, 3);
  incoming = [event(2), event(3)]; await c.loadAuditRun('a', {silent:true});
  assert.match(urls.at(-1), /after=2$/); assert.equal(state.auditStoredEvents.length, 3);
  assert.equal(state.auditCursor, 3);
  state.auditPage = 4; run = {run_id:'b'}; incoming = [event(1)];
  await c.loadAuditRun('b'); assert.match(urls.at(-1), /after=0$/);
  assert.equal(state.auditPage, 0); assert.equal(state.auditStoredEvents.length, 1);
});

test('late responses from previous runs cannot contaminate current cache', async () => {
  const {context: c, state} = harness(); const pending = [];
  c.fetchJson = (url) => new Promise(resolve => pending.push({url, resolve}));
  const a = c.loadAuditRun('a'); const b = c.loadAuditRun('b');
  pending[2].resolve({run_id:'b'}); pending[3].resolve({events:[event(8)]}); await b;
  pending[0].resolve({run_id:'a'}); pending[1].resolve({events:[event(90)]}); await a;
  assert.equal(state.auditRunId, 'b'); assert.equal(state.auditCursor, 8);
  assert.equal(state.auditStoredEvents.length, 1);
});
