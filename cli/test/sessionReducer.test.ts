import test from 'node:test';
import assert from 'node:assert/strict';

import {
  sessionReducer,
  initialState,
  isRunning,
  canSubmitPrompt,
  activeConfirmation,
  settledCount,
  type SessionState,
  type Action,
  type Block,
  type ToolBlock,
  type TextBlock,
} from '../src/state/sessionReducer.ts';
import { QUERY_ERROR_REASON, type AnyEvent } from '../src/api/events.ts';

// --- helpers ----------------------------------------------------------------

function run(state: SessionState, ...actions: Action[]): SessionState {
  return actions.reduce(sessionReducer, state);
}

function ev(event: AnyEvent): Action {
  return { type: 'EVENT', event };
}

const chatCompletion = (
  message: { content?: string | null; reasoning_content?: string | null },
  response_id = 'r',
): AnyEvent => ({ kind: 'chat_completion', response_id, message });
// Convenience wrappers: a completion carrying only an answer / only reasoning.
const text = (content: string): AnyEvent => chatCompletion({ content });
const reasoning = (content: string): AnyEvent => chatCompletion({ reasoning_content: content });
const toolCall = (call_id: string, name: string, args: Record<string, unknown>, requires = false): AnyEvent => ({
  kind: 'tool_call', call_id, name, args, requires_confirmation: requires,
});
const toolResult = (call_id: string, name: string, result: Record<string, unknown>): AnyEvent => ({
  kind: 'tool_result', call_id, name, args: {}, result,
});
const toolError = (call_id: string, name: string, failure: 'validation_error' | 'execution_error', error: string): AnyEvent => ({
  kind: 'tool_error', call_id, name, failure, error,
});
const stop = (issuer: 'agent' | 'user', reason = ''): AnyEvent => ({ kind: 'stop', issuer, reason });

function tools(state: SessionState): ToolBlock[] {
  return state.blocks.filter((b): b is ToolBlock => b.type === 'tool');
}

// --- status bar / model / usage -------------------------------------------------

test('SET_MODEL and SET_SESSION populate status bar fields', () => {
  const s = run(initialState('unsupervised'),
    { type: 'SET_MODEL', model: { provider: 'openai', modelId: 'gpt-4o', maxContextLength: 8192 } },
    { type: 'SET_SESSION', shortId: 3, mode: 'unsupervised' },
  );
  assert.equal(s.model?.modelId, 'gpt-4o');
  assert.equal(s.shortId, 3);
  assert.equal(s.mode, 'unsupervised');
});

test('SET_USAGE updates total tokens', () => {
  const s = run(initialState(), { type: 'SET_USAGE', totalTokens: 1234 });
  assert.equal(s.totalTokens, 1234);
});

// --- status transitions -----------------------------------------------------

test('STREAM_START moves idle -> running and clears prior error', () => {
  const s = run(initialState(), { type: 'STREAM_START' });
  assert.equal(s.status, 'running');
  assert.equal(s.error, null);
  assert.ok(isRunning(s));
});

test('StopEvent moves running -> stopped', () => {
  const s = run(initialState(), { type: 'STREAM_START' }, ev(stop('agent')));
  assert.equal(s.status, 'stopped');
  assert.equal(isRunning(s), false);
});

test('StopEvent for a failed completion request moves to error status', () => {
  const s = run(initialState(), { type: 'STREAM_START' }, ev(stop('agent', QUERY_ERROR_REASON)));
  assert.equal(s.status, 'error');
  assert.equal(s.error, QUERY_ERROR_REASON);
});

test('STREAM_ERROR appends an error block and resets transient state', () => {
  const s = run(initialState(),
    { type: 'STREAM_START' },
    ev(toolCall('c1', 'terminal', { command: 'ls' })),
    { type: 'STREAM_ERROR', message: 'connection lost' },
  );
  assert.equal(s.status, 'error');
  assert.equal(s.pendingToolCalls, 0);
  assert.equal(s.enqueuedMessage, false);
  const last = s.blocks[s.blocks.length - 1];
  assert.equal(last.type, 'error');
  assert.equal(last.type === 'error' && last.message, 'connection lost');
});

// --- command output ---------------------------------------------------------

test('LIST_TOOLS appends a settled tool list block', () => {
  const list = [{ name: 'terminal', requires_confirmation: true, capabilities: [] }];
  const s = run(initialState(), { type: 'LIST_TOOLS', tools: list });
  assert.deepEqual(s.blocks, [{ type: 'tool_list', id: 'blk-1', tools: list }]);
  assert.equal(s.status, 'idle');
  assert.equal(settledCount(s), 1);
});

test('LIST_SKILLS appends a settled skill list block after existing ones', () => {
  const s = run(initialState(),
    { type: 'SUBMIT_PROMPT', content: 'hi' },
    { type: 'LIST_SKILLS', skills: ['web-enumeration'] },
  );
  assert.deepEqual(s.blocks, [
    { type: 'user', id: 'blk-1', content: 'hi' },
    { type: 'skill_list', id: 'blk-2', skills: ['web-enumeration'] },
  ]);
  assert.equal(s.status, 'idle');
  assert.equal(settledCount(s), 2);
});

test('COMMAND_ERROR appends an error block without disturbing the run', () => {
  const before = run(initialState(),
    { type: 'STREAM_START' },
    { type: 'ENQUEUE_MESSAGE', content: 'next' },
    ev(toolCall('c1', 'terminal', { command: 'ls' }, true)),
  );
  const after = run(before, { type: 'COMMAND_ERROR', message: '/tools: network' });
  const last = after.blocks[after.blocks.length - 1];
  assert.equal(last.type === 'error' && last.message, '/tools: network');
  // Everything but the transcript (and its id counter) is untouched.
  assert.deepEqual({ ...after, blocks: before.blocks, seq: before.seq }, before);
});

// --- chat_completion rendering ----------------------------------------------

test('a chat_completion with content renders one finalized text block', () => {
  const s = run(initialState(), ev(text('hello world')));
  const b = s.blocks[0] as TextBlock;
  assert.equal(b.type, 'text');
  assert.equal(b.content, 'hello world');
  assert.equal(b.streaming, false);
  assert.equal(s.openTextId, null);
});

test('a chat_completion with reasoning_content renders one reasoning block', () => {
  const s = run(initialState(), ev(reasoning('let me think')));
  const reasoningBlocks = s.blocks.filter((b) => b.type === 'reasoning');
  assert.equal(reasoningBlocks.length, 1);
  assert.equal((reasoningBlocks[0] as { content: string }).content, 'let me think');
  assert.equal(s.openReasoningId, null);
});

test('a chat_completion carrying both renders reasoning before the answer', () => {
  const s = run(initialState(), ev(chatCompletion({ reasoning_content: 'thinking', content: 'answer' })));
  assert.equal(s.blocks.length, 2);
  assert.equal(s.blocks[0].type, 'reasoning');
  assert.equal(s.blocks[1].type, 'text');
});

test('a chat_completion with empty or null content adds no text block', () => {
  const nullContent = run(initialState(), ev(chatCompletion({ content: null })));
  assert.equal(nullContent.blocks.length, 0);
  const emptyContent = run(initialState(), ev(chatCompletion({ content: '' })));
  assert.equal(emptyContent.blocks.length, 0);
});

test('two chat_completions produce two separate text blocks', () => {
  const s = run(initialState(), ev(text('first')), ev(text('second')));
  const textBlocks = s.blocks.filter((b) => b.type === 'text');
  assert.equal(textBlocks.length, 2);
});

// --- tool call / result correlation -----------------------------------------

test('tool_result attaches to the matching tool_call by call_id', () => {
  let s = run(initialState(),
    { type: 'STREAM_START' },
    ev(toolCall('c1', 'terminal', { command: 'ls' })),
  );
  assert.equal(s.pendingToolCalls, 1);
  assert.equal(tools(s)[0].status, 'pending');

  s = run(s, ev(toolResult('c1', 'terminal', { session_id: 's', command: 'ls', allowed: true, status: 0, output: 'f' })));
  assert.equal(s.pendingToolCalls, 0);
  const t = tools(s)[0];
  assert.equal(t.status, 'done');
  assert.equal((t.result as { output: string }).output, 'f');
});

test('tool_error attaches error to the matching tool_call', () => {
  let s = run(initialState(),
    { type: 'STREAM_START' },
    ev(toolCall('c1', 'terminal', { command: 'ls' })),
    ev(toolError('c1', 'terminal', 'execution_error', 'exploded')),
  );
  const t = tools(s)[0];
  assert.equal(t.status, 'error');
  assert.equal(t.error?.failure, 'execution_error');
  assert.equal(t.error?.message, 'exploded');
  assert.equal(s.pendingToolCalls, 0);
});

test('two tool calls track pending count independently', () => {
  let s = run(initialState(),
    { type: 'STREAM_START' },
    ev(toolCall('c1', 'terminal', { command: 'ls' })),
    ev(toolCall('c2', 'terminal', { command: 'pwd' })),
  );
  assert.equal(s.pendingToolCalls, 2);
  s = run(s, ev(toolResult('c1', 'terminal', { session_id: 's', command: 'ls', allowed: true, status: 0 })));
  assert.equal(s.pendingToolCalls, 1);
  s = run(s, ev(toolResult('c2', 'terminal', { session_id: 's', command: 'pwd', allowed: true, status: 0 })));
  assert.equal(s.pendingToolCalls, 0);
});

// --- confirmation flow ------------------------------------------------------

test('a confirmation-required tool_call enters awaiting-confirmation and grabs focus', () => {
  const s = run(initialState(),
    { type: 'STREAM_START' },
    ev(toolCall('c1', 'terminal', { command: 'rm -rf /' }, true)),
  );
  assert.equal(s.status, 'awaiting-confirmation');
  assert.equal(s.inputMode, 'confirmation');
  assert.equal(activeConfirmation(s), 'c1');
  assert.equal(tools(s)[0].status, 'awaiting-confirmation');
});

test('CONFIRMATION_SENT returns focus to input and resumes running', () => {
  let s = run(initialState(),
    { type: 'STREAM_START' },
    ev(toolCall('c1', 'terminal', { command: 'rm -rf /' }, true)),
    { type: 'CONFIRMATION_SENT', callId: 'c1', approved: true },
  );
  assert.equal(s.status, 'running');
  assert.equal(s.inputMode, 'input');
  assert.equal(activeConfirmation(s), null);
  assert.equal(tools(s)[0].status, 'pending');
  assert.equal(s.acknowledged['c1'], true);
});

test('acknowledged confirmation result is marked done, not timed out', () => {
  let s = run(initialState(),
    { type: 'STREAM_START' },
    ev(toolCall('c1', 'terminal', { command: 'nmap x' }, true)),
    { type: 'CONFIRMATION_SENT', callId: 'c1', approved: true },
    ev(toolResult('c1', 'terminal', { session_id: 's', command: 'nmap x', allowed: true, status: 0 })),
  );
  assert.equal(tools(s)[0].status, 'done');
});

test('unacknowledged confirmation result is labeled rejected-timeout', () => {
  // A result arrives for a confirmation-required call the user never answered.
  let s = run(initialState(),
    { type: 'STREAM_START' },
    ev(toolCall('c1', 'terminal', { command: 'rm -rf /' }, true)),
    ev(toolResult('c1', 'terminal', { session_id: 's', command: 'rm -rf /', allowed: false })),
  );
  assert.equal(tools(s)[0].status, 'rejected-timeout');
});

test('a non-confirmation result is never labeled rejected-timeout', () => {
  let s = run(initialState(),
    { type: 'STREAM_START' },
    ev(toolCall('c1', 'terminal', { command: 'ls' }, false)),
    ev(toolResult('c1', 'terminal', { session_id: 's', command: 'ls', allowed: true, status: 0 })),
  );
  assert.equal(tools(s)[0].status, 'done');
});

// --- multiple confirmations (queue) -----------------------------------------

test('two confirmation-required calls queue in order of arrival', () => {
  const s = run(initialState(),
    { type: 'STREAM_START' },
    ev(toolCall('c1', 'terminal', { command: 'rm a' }, true)),
    ev(toolCall('c2', 'terminal', { command: 'rm b' }, true)),
  );
  assert.equal(s.status, 'awaiting-confirmation');
  assert.equal(s.inputMode, 'confirmation');
  assert.deepEqual(s.confirmationQueue, ['c1', 'c2']);
  // The head (first to arrive) is shown; both tool blocks are awaiting.
  assert.equal(activeConfirmation(s), 'c1');
  assert.equal(tools(s)[0].status, 'awaiting-confirmation');
  assert.equal(tools(s)[1].status, 'awaiting-confirmation');
});

test('answering the head advances to the next queued confirmation', () => {
  let s = run(initialState(),
    { type: 'STREAM_START' },
    ev(toolCall('c1', 'terminal', { command: 'rm a' }, true)),
    ev(toolCall('c2', 'terminal', { command: 'rm b' }, true)),
    { type: 'CONFIRMATION_SENT', callId: 'c1', approved: true },
  );
  // Still blocked on the user for the second one.
  assert.equal(s.status, 'awaiting-confirmation');
  assert.equal(s.inputMode, 'confirmation');
  assert.equal(activeConfirmation(s), 'c2');
  assert.equal(tools(s)[0].status, 'pending'); // c1 proceeding
  assert.equal(tools(s)[1].status, 'awaiting-confirmation'); // c2 still waiting

  s = run(s, { type: 'CONFIRMATION_SENT', callId: 'c2', approved: false });
  assert.equal(s.status, 'running');
  assert.equal(s.inputMode, 'input');
  assert.equal(activeConfirmation(s), null);
  assert.deepEqual(s.confirmationQueue, []);
});

test('a backend-timeout result for the head advances the queue without user input', () => {
  // c1 times out server-side: its result arrives while c1 is the active form.
  let s = run(initialState(),
    { type: 'STREAM_START' },
    ev(toolCall('c1', 'terminal', { command: 'rm a' }, true)),
    ev(toolCall('c2', 'terminal', { command: 'rm b' }, true)),
    ev(toolResult('c1', 'terminal', { session_id: 's', command: 'rm a', allowed: false })),
  );
  // c1 is dropped from the queue and labeled rejected-timeout; c2 now shown.
  assert.equal(tools(s)[0].status, 'rejected-timeout');
  assert.equal(activeConfirmation(s), 'c2');
  assert.equal(s.status, 'awaiting-confirmation');
  assert.equal(s.inputMode, 'confirmation');

  // Then c2 also times out: queue empties, focus returns to the input.
  s = run(s, ev(toolResult('c2', 'terminal', { session_id: 's', command: 'rm b', allowed: false })));
  assert.equal(tools(s)[1].status, 'rejected-timeout');
  assert.equal(activeConfirmation(s), null);
  assert.equal(s.status, 'running');
  assert.equal(s.inputMode, 'input');
});

test('a result for the head clears the form even without a second queued call', () => {
  // Regression: a lone confirmation that times out server-side must not leave
  // the UI stuck in confirmation mode.
  const s = run(initialState(),
    { type: 'STREAM_START' },
    ev(toolCall('c1', 'terminal', { command: 'rm a' }, true)),
    ev(toolResult('c1', 'terminal', { session_id: 's', command: 'rm a', allowed: false })),
  );
  assert.equal(tools(s)[0].status, 'rejected-timeout');
  assert.equal(s.inputMode, 'input');
  assert.equal(s.status, 'running');
  assert.deepEqual(s.confirmationQueue, []);
});

test('a tool_error for a queued confirmation also advances the queue', () => {
  const s = run(initialState(),
    { type: 'STREAM_START' },
    ev(toolCall('c1', 'terminal', { command: 'rm a' }, true)),
    ev(toolCall('c2', 'terminal', { command: 'rm b' }, true)),
    ev(toolError('c1', 'terminal', 'execution_error', 'died')),
  );
  assert.equal(tools(s)[0].status, 'error');
  assert.equal(activeConfirmation(s), 'c2');
  assert.equal(s.inputMode, 'confirmation');
});

test('answering out of order removes the specific call from the queue', () => {
  // Defensive: if a confirmation for a non-head call arrives, that call is
  // removed and the remaining head stays active.
  const s = run(initialState(),
    { type: 'STREAM_START' },
    ev(toolCall('c1', 'terminal', { command: 'rm a' }, true)),
    ev(toolCall('c2', 'terminal', { command: 'rm b' }, true)),
    { type: 'CONFIRMATION_SENT', callId: 'c2', approved: true },
  );
  assert.deepEqual(s.confirmationQueue, ['c1']);
  assert.equal(activeConfirmation(s), 'c1');
  assert.equal(s.inputMode, 'confirmation');
});

test('SET_INPUT_MODE cannot steal focus from a pending confirmation', () => {
  let s = run(initialState(),
    { type: 'STREAM_START' },
    ev(toolCall('c1', 'terminal', { command: 'rm -rf /' }, true)),
    { type: 'SET_INPUT_MODE', mode: 'completion' },
  );
  assert.equal(s.inputMode, 'confirmation');
});

test('SET_INPUT_MODE toggles completion when no confirmation is pending', () => {
  const s = run(initialState(), { type: 'SET_INPUT_MODE', mode: 'completion' });
  assert.equal(s.inputMode, 'completion');
});

// --- enqueue / drain --------------------------------------------------------

test('ENQUEUE_MESSAGE blocks new prompts and renders the user block', () => {
  let s = run(initialState(),
    { type: 'STREAM_START' },
    ev(toolCall('c1', 'terminal', { command: 'ls' })),
    { type: 'ENQUEUE_MESSAGE', content: 'also check ports' },
  );
  assert.equal(s.enqueuedMessage, true);
  assert.equal(canSubmitPrompt(s), false);
  const last = s.blocks[s.blocks.length - 1];
  assert.equal(last.type, 'user');
  assert.equal(last.type === 'user' && last.content, 'also check ports');
});

test('enqueued message clears once pending tool calls drain to zero', () => {
  let s = run(initialState(),
    { type: 'STREAM_START' },
    ev(toolCall('c1', 'terminal', { command: 'ls' })),
    { type: 'ENQUEUE_MESSAGE', content: 'next' },
  );
  assert.equal(s.enqueuedMessage, true);
  s = run(s, ev(toolResult('c1', 'terminal', { session_id: 's', command: 'ls', allowed: true, status: 0 })));
  assert.equal(s.enqueuedMessage, false);
  assert.equal(canSubmitPrompt(s), true);
});

test('enqueued message clears on stop even with no pending tool calls', () => {
  let s = run(initialState(),
    { type: 'STREAM_START' },
    ev(text('working')),
    { type: 'ENQUEUE_MESSAGE', content: 'next' },
    ev(stop('agent')),
  );
  assert.equal(s.enqueuedMessage, false);
});

test('SUBMIT_PROMPT renders a user block without blocking further prompts', () => {
  const s = run(initialState(), { type: 'SUBMIT_PROMPT', content: 'scan the host' });
  assert.equal(s.blocks[0].type, 'user');
  assert.equal(s.enqueuedMessage, false);
  assert.equal(canSubmitPrompt(s), true);
});

// --- stop block rendering ---------------------------------------------------

test('an agent stop with an empty reason adds no visible block', () => {
  const s = run(initialState(), { type: 'STREAM_START' }, ev(stop('agent')));
  assert.equal(s.blocks.filter((b) => b.type === 'stop').length, 0);
});

test('a user stop and an agent stop with a reason add a stop block', () => {
  const userStop = run(initialState(), { type: 'STREAM_START' }, ev(stop('user')));
  assert.equal(userStop.blocks.filter((b) => b.type === 'stop').length, 1);

  const turnLimit = run(initialState(), { type: 'STREAM_START' }, ev(stop('agent', 'Reached turn limit')));
  assert.equal(turnLimit.status, 'stopped');
  const sb = turnLimit.blocks.find((b) => b.type === 'stop');
  assert.ok(sb && sb.type === 'stop' && sb.reason === 'Reached turn limit');
});

// --- resume (LOAD_EVENTS) ---------------------------------------------------

test('LOAD_EVENTS renders historical events and settles into idle', () => {
  const s = run(initialState(), {
    type: 'LOAD_EVENTS',
    events: [
      { kind: 'user_message', content: 'hi' },
      text('the answer'),
      stop('agent'),
    ],
  });
  assert.equal(s.status, 'idle');
  assert.equal(s.inputMode, 'input');
  assert.equal(s.blocks[0].type, 'user');
  assert.equal(s.blocks[1].type, 'text');
});

test('LOAD_EVENTS does not enter confirmation for a historical confirmation call', () => {
  const s = run(initialState(), {
    type: 'LOAD_EVENTS',
    events: [
      { kind: 'user_message', content: 'do it' },
      toolCall('c1', 'terminal', { command: 'rm -rf /' }, true),
      toolResult('c1', 'terminal', { session_id: 's', command: 'rm -rf /', allowed: false }),
      stop('agent'),
    ],
  });
  assert.equal(s.status, 'idle');
  assert.equal(s.inputMode, 'input');
  assert.equal(activeConfirmation(s), null);
  // Historical replay does not apply timeout labeling.
  assert.equal(tools(s)[0].status, 'done');
});

// --- memoization: identity preservation -------------------------------------

test('appending a block preserves identity of prior blocks', () => {
  const s1 = run(initialState(), ev(text('first')));
  const first = s1.blocks[0];
  const s2 = run(s1, ev(text('second')));
  assert.equal(s2.blocks[0], first, 'unchanged block must keep the same reference');
  assert.notEqual(s2.blocks, s1.blocks, 'blocks array is a new reference');
});

test('updating one block does not change references of others', () => {
  let s = run(initialState(),
    { type: 'STREAM_START' },
    ev(text('answer')),
    ev(toolCall('c1', 'terminal', { command: 'ls' })),
  );
  const textBlockBefore = s.blocks.find((b) => b.type === 'text')!;
  const toolBefore = s.blocks.find((b) => b.type === 'tool')!;
  s = run(s, ev(toolResult('c1', 'terminal', { session_id: 's', command: 'ls', allowed: true, status: 0 })));
  const textBlockAfter = s.blocks.find((b) => b.type === 'text')!;
  const toolAfter = s.blocks.find((b) => b.type === 'tool')!;
  assert.equal(textBlockAfter, textBlockBefore, 'unrelated text block keeps identity');
  assert.notEqual(toolAfter, toolBefore, 'the affected tool block is a new reference');
});

test('reducer never mutates the input state object', () => {
  const s0 = initialState();
  const frozen = Object.freeze({ ...s0, blocks: Object.freeze([...s0.blocks]) as Block[] });
  // Freezing would throw on mutation; a pure reducer returns a new object.
  const s1 = sessionReducer(frozen, ev(text('x')));
  assert.notEqual(s1, frozen);
  assert.equal(frozen.blocks.length, 0);
});

// --- full happy-path sequence ----------------------------------------------

test('a full run: prompt -> reasoning -> tool -> result -> text -> stop', () => {
  let s = initialState();
  s = run(s, { type: 'SET_MODEL', model: { provider: 'openai', modelId: 'gpt-4o', maxContextLength: 8000 } });
  s = run(s, { type: 'SET_SESSION', shortId: 1, mode: 'supervised' });
  s = run(s, { type: 'SUBMIT_PROMPT', content: 'enumerate the host' });
  s = run(s, { type: 'STREAM_START' });
  s = run(s, ev(reasoning('I should scan')));
  s = run(s, ev(toolCall('c1', 'terminal', { command: 'nmap -sV host' })));
  s = run(s, ev(toolResult('c1', 'terminal', { session_id: 's', command: 'nmap -sV host', allowed: true, status: 0, output: '80/tcp open' })));
  s = run(s, ev(text('Found an open web port.')));
  s = run(s, ev(stop('agent')));

  assert.equal(s.status, 'stopped');
  const kinds = s.blocks.map((b) => b.type);
  assert.deepEqual(kinds, ['user', 'reasoning', 'tool', 'text']);
  assert.equal(s.pendingToolCalls, 0);
  assert.equal(canSubmitPrompt(s), true);
});

// --- settled / live split ---------------------------------------------------

test('settledCount includes a finalized chat_completion text block', () => {
  let s = initialState();
  s = run(s, { type: 'SUBMIT_PROMPT', content: 'hi' }, { type: 'STREAM_START' });
  s = run(s, ev(text('the answer')));
  // chat_completion renders a finalized (non-streaming) block, so it settles at
  // once; only pending/awaiting-confirmation tool blocks stay live.
  assert.equal(settledCount(s), s.blocks.length, 'a finalized text block is settled');
});

test('settledCount excludes a tool call awaiting confirmation', () => {
  let s = initialState();
  s = run(s, { type: 'STREAM_START' });
  s = run(s, ev(toolCall('c1', 'terminal', { command: 'rm -rf /' }, true)));
  assert.equal(settledCount(s), 0);
});

test('settledCount is a prefix: a settled block behind a pending one stays live', () => {
  let s = initialState();
  s = run(s, { type: 'STREAM_START' });
  s = run(s, ev(toolCall('c1', 'terminal', { command: 'slow' })));
  s = run(s, ev(toolCall('c2', 'terminal', { command: 'fast' })));
  s = run(s, ev(toolResult('c2', 'terminal', { session_id: 's', command: 'fast', allowed: true, status: 0, output: 'ok' })));

  // c2 is final, but c1 ahead of it is not, so nothing may be written yet:
  // static output is ordered and append-only.
  assert.equal(s.blocks.length, 2);
  assert.equal(settledCount(s), 0);

  s = run(s, ev(toolResult('c1', 'terminal', { session_id: 's', command: 'slow', allowed: true, status: 0, output: 'ok' })));
  assert.equal(settledCount(s), 2, 'both settle once the blocker resolves');
});
