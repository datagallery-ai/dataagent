import React from 'react';
import assert from 'node:assert/strict';
import { PassThrough } from 'node:stream';
import { afterEach, it } from 'node:test';
import { stripVTControlCharacters } from 'node:util';
import { render } from 'ink';
import { RunRecordsView } from './RunRecordsView.js';
import { traceDetail, traceSummary, type TraceRunDetail, type TraceRunSummary } from '../protocol/session-client.js';

const RUN: TraceRunSummary = {
  runId: 'run-1',
  nativeRunId: 'native-1',
  threadId: 'thread-1',
  status: 'completed',
  errorMessage: null,
  startedAt: '2026-12-23T10:00:00Z',
  endedAt: '2026-12-23T10:00:02Z',
  durationMs: 2000,
  model: 'GLM-5.2',
  usage: null,
  totals: { modelCalls: 2, modelRounds: 2, toolCalls: 1, toolRounds: 1, subagentRuns: 0 },
};

const DETAIL: TraceRunDetail = {
  ...RUN,
  steps: [
    {
      kind: 'model',
      status: 'ok',
      errorMessage: null,
      startedAt: RUN.startedAt!,
      endedAt: RUN.startedAt!,
      durationMs: 800,
      calls: [
        {
          model: 'GLM-5.2',
          status: 'ok',
          durationMs: 800,
          usage: null,
        },
      ],
    },
  ],
};

const views: Array<ReturnType<typeof render>> = [];
const tick = () => new Promise<void>((resolve) => setImmediate(resolve));

function view(list: () => Promise<TraceRunSummary[]>, detail: (runId: string) => Promise<TraceRunDetail>) {
  const cancels: string[] = [];
  const stdin = Object.assign(new PassThrough(), {
    isTTY: true,
    isRaw: false,
    setRawMode(mode: boolean) {
      this.isRaw = mode;
    },
    ref() { return this; },
    unref() { return this; },
  });
  const stdout = Object.assign(new PassThrough(), { isTTY: true, columns: 80, rows: 24 });
  const frames: string[] = [];
  stdout.on('data', (chunk) => frames.push(String(chunk)));
  const result = render(
    <RunRecordsView
      columns={80}
      rows={24}
      list={list}
      detail={detail}
      onCancel={() => cancels.push('close')}
    />,
    {
      stdin: stdin as unknown as NodeJS.ReadStream,
      stdout: stdout as unknown as NodeJS.WriteStream,
      debug: true,
      interactive: true,
      exitOnCtrlC: false,
      patchConsole: false,
    },
  );
  views.push(result);
  return { stdin, frames, cancels };
}

async function until(predicate: () => boolean) {
  const deadline = Date.now() + 3000;
  while (!predicate() && Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
  assert.ok(predicate(), 'Expected UI state before timeout');
}

const text = (frames: string[]) => stripVTControlCharacters(frames.join(''));

afterEach(() => {
  for (const current of views.splice(0)) {
    current.unmount();
    current.cleanup();
  }
});

it('Enter expands a run into its timeline; Esc goes back to the list before closing', async () => {
  const current = view(
    async () => [RUN],
    async () => DETAIL,
  );
  // Wait for the list view (not the initial "Loading…" frame) so the event
  // loop yields and ink attaches its stdin listener before we write keys.
  await until(() => text(current.frames).includes('Enter expand'));
  current.stdin.write('\r');
  await until(() => text(current.frames).includes('Run run-1'));
  await until(() => text(current.frames).includes('Model calls'));
  assert.deepEqual(current.cancels, []);
  current.stdin.write('\x1b');
  await until(() => current.frames.length > 0 && text(current.frames.slice(-1)).includes('Enter expand'));
  assert.deepEqual(current.cancels, []);
  current.stdin.write('\x1b');
  await until(() => current.cancels.length === 1);
});

it('a failed detail fetch shows the error instead of silently dropping back to the list', async () => {
  const current = view(
    async () => [RUN],
    async () => {
      throw new Error('trace detail fetch failed');
    },
  );
  await until(() => text(current.frames).includes('Enter expand'));
  current.stdin.write('\r');
  // The regression: detailRun stays null and detailLoading turns false, so
  // only the error state keeps the detail branch alive — the message must be
  // visible, not swallowed by a silent return to the list.
  await until(() => text(current.frames).includes('trace detail fetch failed'));
  assert.match(text(current.frames), /Esc back/);
  assert.deepEqual(current.cancels, []);
  // Esc from the error screen goes back to the list, not through onCancel.
  current.stdin.write('\x1b');
  await until(() => text(current.frames.slice(-1)).includes('Enter expand'));
  assert.deepEqual(current.cancels, []);
  current.stdin.write('\x1b');
  await until(() => current.cancels.length === 1);
});

it('keeps the ❯ cursor on screen when the selection scrolls past the first page', async () => {
  const runs = Array.from({ length: 40 }, (_, index) => ({
    ...RUN,
    runId: `run-${index}`,
    nativeRunId: `native-${index}`,
    // Row marker in a fixed early column: the row tail is wrap="truncate-end"
    // and formatClock renders in local time, so neither is a stable match.
    durationMs: index * 1000,
  }));
  const opened: string[] = [];
  const current = view(
    async () => runs,
    async (runId) => {
      opened.push(runId);
      return DETAIL;
    },
  );
  await until(() => text(current.frames).includes('Enter expand'));
  // rows=24 leaves 21 visible rows; step the selection well below the first
  // page. Regression: a fixed top window dropped the cursor row from the
  // render, so the ❯ marker and the selected run disappeared.
  for (let step = 0; step < 30; step += 1) {
    current.stdin.write('\x1b[B');
    await tick();
  }
  await until(() => {
    const last = text(current.frames.slice(-1));
    return last.includes('30.0s') && last.includes('❯');
  });
  // The window scrolled with the selection: rows above remain reachable (^).
  assert.match(text(current.frames.slice(-1)), /\^ /);
  // Enter opens the run the cursor marks, not a stale invisible selection.
  current.stdin.write('\r');
  await until(() => opened.length === 1);
  assert.equal(opened[0], 'run-30');
});

it('displays a paused run and tool from the saved trace response', async () => {
  const run = traceSummary.parse({ ...RUN, status: 'waiting_for_input' });
  const detail = traceDetail.parse({
    ...run,
    steps: [{
      kind: 'tools', status: 'waiting_for_input', durationMs: 20,
      calls: [{ name: 'request_human_feedback', status: 'waiting_for_input', durationMs: 19 }],
    }],
  });
  const current = view(async () => [run], async () => detail);
  await until(() => text(current.frames).includes('Waiting for input'));
  current.stdin.write('\r');
  await until(() => text(current.frames).includes('Waiting for input request_human_feedback'));
});
