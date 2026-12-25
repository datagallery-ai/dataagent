import assert from 'node:assert/strict';
import { it } from 'node:test';
import { selectCurrentRunStats, StateStore } from './store.js';
import { loadWorkspaceConfig } from './data-task-state.js';
import type { LiveTraceRecord } from './live-run-state.js';

function newStore(): StateStore {
  return new StateStore(loadWorkspaceConfig());
}

function traceRecord(runId: string): LiveTraceRecord {
  return {
    runId,
    source: 'trace',
    status: 'completed',
    durationMs: 1200,
    usage: { inputTokens: 10, outputTokens: 5, totalTokens: 15 },
    totals: { modelCalls: 2, modelRounds: 2, toolCalls: 1, toolRounds: 1, subagentRuns: 0 },
  };
}

function runTurn(store: StateStore, runId: string): void {
  store.handleLiveRunEvent({ type: 'RUN_STARTED', runId });
  store.handleLiveRunEvent({
    type: 'TOOL_CALL_START', toolCallId: `tool-${runId}`, toolCallName: 'query_ds',
  });
  store.handleLiveRunEvent({ type: 'RUN_FINISHED', runId });
}

it('counts a trace record that lands after a newer run started', () => {
  const s = newStore();
  s.setThreadId('t1');
  runTurn(s, 'r1');
  s.handleLiveRunEvent({ type: 'RUN_STARTED', runId: 'r2' });

  s.setTraceRecord('t1', traceRecord('r1'));

  const stats = s.getState().sessionStats;
  assert.equal(stats.runCount, 1);
  assert.equal(stats.completedRuns, 1);
  assert.equal(stats.tokens.inputTokens, 10);
  assert.equal(s.getState().traceRecord, undefined, 'late record must not own the live slot');
  assert.equal(s.getState().runId, 'r2');
  assert.equal(s.getState().traceAccumulatedRunId, undefined);
});

it('ignores a duplicate late record so the run is counted once', () => {
  const s = newStore();
  s.setThreadId('t1');
  runTurn(s, 'r1');
  s.handleLiveRunEvent({ type: 'RUN_STARTED', runId: 'r2' });

  s.setTraceRecord('t1', traceRecord('r1'));
  s.setTraceRecord('t1', traceRecord('r1'));

  assert.equal(s.getState().sessionStats.runCount, 1);
});

it('counts a settled run from its snapshot when all retries fail', () => {
  const s = newStore();
  s.setThreadId('t1');
  runTurn(s, 'r1');
  s.handleLiveRunEvent({ type: 'RUN_STARTED', runId: 'r2' });

  s.setTraceRecord('t1', { runId: 'r1', source: 'unavailable' });

  assert.equal(s.getState().sessionStats.runCount, 1);
  assert.equal(s.getState().sessionStats.completedRuns, 1);
});

it('counts a suspended run\'s tokens without counting the run', () => {
  const s = newStore();
  s.setThreadId('t1');
  s.handleLiveRunEvent({ type: 'RUN_STARTED', runId: 'r1' });
  s.handleLiveRunEvent({
    type: 'RUN_FINISHED', runId: 'r1', metadata: { status: 'waiting_for_input' },
  });
  assert.equal(s.getState().runStatus, 'suspended');

  s.setTraceRecord('t1', traceRecord('r1'));

  // Pre-answer usage joins the totals; the task completes with its resume
  // turn, so run counts stay untouched here.
  assert.equal(s.getState().sessionStats.runCount, 0);
  assert.equal(s.getState().sessionStats.completedRuns, 0);
  assert.equal(s.getState().sessionStats.tokens.inputTokens, 10);
  assert.equal(s.getState().traceAccumulatedRunId, 'r1');

  // The resume turn completes the task: full accumulation on its own record,
  // and the total usage adds up across both segments.
  s.handleLiveRunEvent({ type: 'RUN_STARTED', runId: 'r2' });
  s.handleLiveRunEvent({ type: 'RUN_FINISHED', runId: 'r2' });
  s.setTraceRecord('t1', traceRecord('r2'));
  assert.equal(s.getState().sessionStats.runCount, 1);
  assert.equal(s.getState().sessionStats.completedRuns, 1);
  assert.deepEqual(s.getState().sessionStats.tokens, { inputTokens: 20, outputTokens: 10 });
});

it('counts a suspended run\'s tokens from its snapshot after the resume turn started', () => {
  const s = newStore();
  s.setThreadId('t1');
  s.handleLiveRunEvent({ type: 'RUN_STARTED', runId: 'r1' });
  s.handleLiveRunEvent({
    type: 'RUN_FINISHED', runId: 'r1', metadata: { status: 'waiting_for_input' },
  });
  // The user answers before the suspended run's record landed.
  s.handleLiveRunEvent({ type: 'RUN_STARTED', runId: 'r2' });

  s.setTraceRecord('t1', traceRecord('r1'));

  assert.equal(s.getState().sessionStats.runCount, 0);
  assert.equal(s.getState().sessionStats.tokens.inputTokens, 10);
  assert.equal(s.getState().traceRecord, undefined, 'must not claim the new run\'s slot');
});

it('counts once when the record lands while the run is still current', () => {
  const s = newStore();
  s.setThreadId('t1');
  runTurn(s, 'r1');

  s.setTraceRecord('t1', traceRecord('r1'));
  s.setTraceRecord('t1', traceRecord('r1'));

  const stats = s.getState().sessionStats;
  assert.equal(stats.runCount, 1);
  assert.equal(stats.tokens.inputTokens, 10);
  assert.equal(s.getState().traceRecord?.runId, 'r1');
  assert.equal(s.getState().traceAccumulatedRunId, 'r1');
});

it('ignores a late record for an unknown run without a settled snapshot', () => {
  const s = newStore();
  s.setThreadId('t1');
  runTurn(s, 'r1');

  s.setTraceRecord('t1', traceRecord('no-such-run'));

  assert.equal(s.getState().sessionStats.runCount, 0);
});

it('current-run stats use the reconciled record, not wall-clock estimates', () => {
  const s = newStore();
  s.setThreadId('t1');
  runTurn(s, 'r1');
  s.setTraceRecord('t1', traceRecord('r1'));

  const stats = selectCurrentRunStats(s.getState());

  // Record values (durationMs=1200, inputTokens=10) win over the ~0ms
  // wall-clock gap and the unset live tokenUsage of this test run.
  assert.equal(stats.durationMs, 1200);
  assert.equal(stats.tokens.inputTokens, 10);
  assert.equal(stats.tokenUsageReported, true);
});

it('upgrades an unavailable record for the current run to the saved record', () => {
  const s = newStore();
  s.setThreadId('t1');
  s.handleLiveRunEvent({ type: 'RUN_STARTED', runId: 'r1' });
  s.handleLiveRunEvent({
    type: 'CUSTOM', name: 'token_usage',
    value: { input_tokens: 100, output_tokens: 5, step_number: 1 },
  });
  s.handleLiveRunEvent({ type: 'RUN_FINISHED', runId: 'r1' });

  // Retry window exhausted: the estimate (100/5) feeds session totals and
  // the run keeps its unavailable placeholder.
  s.setTraceRecord('t1', { runId: 'r1', source: 'unavailable' });
  assert.deepEqual(s.getState().sessionStats.tokens, { inputTokens: 100, outputTokens: 5 });
  assert.equal(s.getState().traceRecord?.source, 'unavailable');
  assert.deepEqual(s.pendingTraceUpgrades('t1'), ['r1']);

  // The record lands later: the contribution swaps to the authoritative
  // delta (10/5) without counting the run twice.
  s.setTraceRecord('t1', traceRecord('r1'));
  assert.deepEqual(s.getState().sessionStats.tokens, { inputTokens: 10, outputTokens: 5 });
  assert.equal(s.getState().sessionStats.runCount, 1);
  assert.equal(s.getState().traceRecord?.source, 'trace');
  assert.equal(s.getState().traceRecord?.usage?.inputTokens, 10);
  assert.deepEqual(s.pendingTraceUpgrades('t1'), []);

  // A duplicate record after the upgrade is a no-op.
  s.setTraceRecord('t1', traceRecord('r1'));
  assert.equal(s.getState().sessionStats.runCount, 1);
  assert.deepEqual(s.getState().sessionStats.tokens, { inputTokens: 10, outputTokens: 5 });
});

it('upgrades an unavailable record for a run superseded by a newer run', () => {
  const s = newStore();
  s.setThreadId('t1');
  s.handleLiveRunEvent({ type: 'RUN_STARTED', runId: 'r1' });
  s.handleLiveRunEvent({
    type: 'CUSTOM', name: 'token_usage',
    value: { input_tokens: 100, output_tokens: 5, step_number: 1 },
  });
  s.handleLiveRunEvent({ type: 'RUN_FINISHED', runId: 'r1' });
  s.setTraceRecord('t1', { runId: 'r1', source: 'unavailable' });

  // A newer turn takes over the live slot before the record lands.
  s.handleLiveRunEvent({ type: 'RUN_STARTED', runId: 'r2' });
  assert.deepEqual(s.pendingTraceUpgrades('t1'), ['r1']);

  s.setTraceRecord('t1', traceRecord('r1'));
  // Upgraded from the stashed snapshot: authoritative delta, run counted once,
  // and the current run's live slot untouched.
  assert.deepEqual(s.getState().sessionStats.tokens, { inputTokens: 10, outputTokens: 5 });
  assert.equal(s.getState().sessionStats.runCount, 1);
  assert.equal(s.getState().runId, 'r2');
  assert.equal(s.getState().traceRecord, undefined);

  // The next run accumulates on top of the corrected totals.
  runTurn(s, 'r2');
  s.setTraceRecord('t1', traceRecord('r2'));
  assert.equal(s.getState().sessionStats.runCount, 2);
  assert.deepEqual(s.getState().sessionStats.tokens, { inputTokens: 20, outputTokens: 10 });
});

it('an upgrade from no-estimate unavailable marks session tokens visible', () => {
  const s = newStore();
  s.setThreadId('t1');
  // No live token_usage events: the unavailable fallback reports nothing, so
  // tokenUsageReported stays false while the placeholder is counted.
  runTurn(s, 'r1');
  s.setTraceRecord('t1', { runId: 'r1', source: 'unavailable' });
  assert.equal(s.getState().sessionStats.tokenUsageReported, false);

  // /trace reopens and the record lands: the totals become visible in /stats
  // without counting the task twice.
  s.setTraceRecord('t1', traceRecord('r1'));
  const stats = s.getState().sessionStats;
  assert.equal(stats.runCount, 1);
  assert.deepEqual(stats.tokens, { inputTokens: 10, outputTokens: 5 });
  assert.equal(stats.tokenUsageReported, true);
});

it('restoreSession clears the previous session\'s trace record and upgrade state', () => {
  const s = newStore();
  s.setThreadId('t1');
  runTurn(s, 'r1');
  s.setTraceRecord('t1', traceRecord('r1'));
  assert.equal(s.getState().traceRecord?.runId, 'r1');

  // /resume into another conversation: the reconciled slot must not leak the
  // previous session's run into the idle session's /stats.
  s.restoreSession({ threadId: 't2', messages: [] });
  const stats = selectCurrentRunStats(s.getState());
  assert.equal(stats.durationMs, undefined);
  assert.equal(stats.tokens.inputTokens, 0);
  assert.equal(s.getState().traceRecord, undefined);
  assert.equal(s.getState().traceAccumulatedRunId, undefined);
  assert.deepEqual(s.pendingTraceUpgrades('t2'), []);
});

it('an upgrade pending before restoreSession cannot debit the reset session totals', () => {
  const s = newStore();
  s.setThreadId('t1');
  s.handleLiveRunEvent({ type: 'RUN_STARTED', runId: 'r1' });
  s.handleLiveRunEvent({
    type: 'CUSTOM', name: 'token_usage',
    value: { input_tokens: 100, output_tokens: 5, step_number: 1 },
  });
  s.handleLiveRunEvent({ type: 'RUN_FINISHED', runId: 'r1' });
  s.setTraceRecord('t1', { runId: 'r1', source: 'unavailable' });
  assert.deepEqual(s.pendingTraceUpgrades('t1'), ['r1']);

  // /resume back into the same thread: session totals restart at zero, and
  // the stashed estimate (100) must not be subtracted from them when /trace
  // later upgrades the record.
  s.restoreSession({ threadId: 't1', messages: [] });
  assert.equal(s.getState().sessionStats.tokens.inputTokens, 0);

  s.setTraceRecord('t1', traceRecord('r1'));
  assert.ok(s.getState().sessionStats.tokens.inputTokens >= 0);
  assert.equal(s.getState().sessionStats.runCount, 0);
});
