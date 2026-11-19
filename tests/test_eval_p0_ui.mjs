// P1 acceptance retaining the P0 missing-delta inputs.
import assert from 'node:assert/strict';
import vm from 'node:vm';
import { readRuntimeSource } from './frontend_runtime_source.mjs';

const context = vm.createContext({});
vm.runInContext(readRuntimeSource(), context);
for (const delta of [null, undefined]) {
  context.delta = delta;
  assert.equal(vm.runInContext('formatEvalDelta("pass_rate", delta).text', context), '不可比较 / 未测量');
}
console.log('A12 missing delta is not a tie');

context.delta = 0;
assert.equal(vm.runInContext('formatEvalDelta("pass_rate", delta).text', context), '与基线持平');
const elements = new Map(['eval-alert-list', 'eval-alert-count'].map(id => [id, { innerHTML: '', textContent: '', classList: { toggle() {} } }]));
context.document = { getElementById: id => elements.get(id) };
context.failedDetail = { status: 'failed', error: '<provider unavailable>', alerts: [] };
vm.runInContext('renderEvalAlerts(failedDetail)', context);
assert.match(elements.get('eval-alert-list').innerHTML, /&lt;provider unavailable&gt;/);
assert.doesNotMatch(elements.get('eval-alert-list').innerHTML, /运行中/);

for (const status of ['cancelled', 'timed_out', 'interrupted']) {
  context.status = status;
  assert.equal(vm.runInContext('EVAL_TERMINAL_STATUSES.has(status)', context), true);
  context.stoppedDetail = { status, error: '<stopped>', alerts: [] };
  vm.runInContext('renderEvalAlerts(stoppedDetail)', context);
  assert.match(elements.get('eval-alert-list').innerHTML, /&lt;stopped&gt;/);
}
