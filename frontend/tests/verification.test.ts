import { expect, it } from 'vitest';
import { agentProgressBodyFromEvents } from '../src/runtime/runs.js';
import { renderAgentChatResponse } from '../src/runtime/chat.js';

it('clears the draft and reconciles the verification note across stream replay and status refresh', () => {
  const node = document.createElement('div');
  const bubble = document.createElement('div');
  bubble.className = 'chat-bubble';
  bubble.append(node);
  const summary = { schema: 1, mode: 'enforce', verdict: 'failed', revision: 2,
    open_failures: ['test_price#123', '<img src=x>#456'] };
  const events = [
    { sequence: 1, type: 'answer_delta', output: { text: 'Draft' } },
    { sequence: 2, type: 'answer_reset', output: { reason: 'verification' } },
    { sequence: 3, type: 'answer_delta', output: { text: 'Fixed' } },
    { sequence: 4, type: 'turn_completed', status: 'completed' },
  ];
  const progress = agentProgressBodyFromEvents(events, 'run-1');
  expect(progress.streamed_answer).toBe('Fixed');
  expect(progress.status).toBe('running');
  renderAgentChatResponse(node, { ...progress, status: 'completed',
    stream_events: [...events, { type: 'verification_summary', output: summary }] }, 0);
  expect(node.textContent).toContain('仍需复测');
  expect(node.textContent).not.toContain('Draft');
  expect(node.querySelector('img')).toBeNull();
  const result = { answer: 'Final', completion_contract: { verification: summary } };
  renderAgentChatResponse(node, { result, status: 'completed' }, 0);
  expect(node.textContent).toContain('Final');
  expect(node.textContent).toContain('test_price');
  expect(node.querySelectorAll('.verification-note')).toHaveLength(1);
  summary.mode = 'observe';
  renderAgentChatResponse(node, { result, status: 'completed' }, 0);
  expect(node.querySelector('.verification-note')).toBeNull();
  renderAgentChatResponse(node, { status: 'completed', streamed_answer: 'Draft', result: { answer: '' } }, 0);
  expect(node.textContent).not.toContain('Draft');
});
