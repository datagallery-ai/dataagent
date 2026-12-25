import React from 'react';
import assert from 'node:assert/strict';
import { PassThrough } from 'node:stream';
import { afterEach, it } from 'node:test';
import { stripVTControlCharacters } from 'node:util';
import { render } from 'ink';
import type { BaseEvent } from '@ag-ui/core';
import type { AgentEvent } from '../protocol/agui-events.js';
import { App } from './App.js';
import { store } from '../state/store.js';
import { getMessageTextContent } from '../state/message-history.js';
import { SessionClient } from '../protocol/session-client.js';
import { ConfigClient, type RunDefaults } from '../config/index.js';
import type { AgentClient, RunAgentInput } from '../protocol/types.js';

/** Success envelope used by every /api/v1 JSON route. */
const ok = (data: unknown) => Response.json({ success: true, data });
/** Saved run record served to the terminal-reconciliation fetch after a run settles. */
const traceOk = (url: URL | RequestInfo) => ok({
  runId: decodeURIComponent(String(url).split('/traces/')[1] ?? 'trace-run'),
  nativeRunId: 'native',
  threadId: 'ui-test',
  status: 'completed',
  errorMessage: null,
  startedAt: null,
  endedAt: null,
  durationMs: 0,
  model: null,
  usage: null,
  totals: { modelCalls: 0, modelRounds: 0, toolCalls: 0, toolRounds: 0, subagentRuns: 0 },
  steps: [],
});

const views: Array<ReturnType<typeof render>> = [];
const tick = () => new Promise<void>((resolve) => setImmediate(resolve));

function view(client: AgentClient, columns = 80, rows = 24, sessions?: SessionClient, configClient?: ConfigClient) {
  store.setWorkspaceConfig({ llm: [], db: [], skill: [], kb: [], mcp: [] });
  store.startNewSession('ui-test');
  store.setConnectionStatus('connected');
  const stdin = Object.assign(new PassThrough(), {
    isTTY: true, isRaw: false,
    setRawMode(mode: boolean) { this.isRaw = mode; },
    ref() { return this; }, unref() { return this; },
  });
  const stdout = Object.assign(new PassThrough(), { isTTY: true, columns, rows });
  const stderr = Object.assign(new PassThrough(), { isTTY: true, columns, rows });
  const frames: string[] = [];
  stdout.on('data', (chunk) => frames.push(String(chunk)));
  const result = render(<App client={client} configClient={configClient} datasourceId={undefined} tui={{
    model: 'GLM-5.2', home: '/tmp/tui-home',
    contextWindow: { maxInputTokens: 1000000, summaryThreshold: 850000 },
    sessions: sessions ?? new SessionClient('http://127.0.0.1:8790', async () => { throw new Error('Unexpected session call'); }),
  }} />, {
    stdin: stdin as unknown as NodeJS.ReadStream,
    stdout: stdout as unknown as NodeJS.WriteStream,
    stderr: stderr as unknown as NodeJS.WriteStream,
    debug: true, interactive: true, exitOnCtrlC: false, patchConsole: false,
  });
  views.push(result);
  return { ...result, stdin, stdout, frames };
}

async function until(predicate: () => boolean) {
  const deadline = Date.now() + 3000;
  while (!predicate() && Date.now() < deadline) await new Promise((resolve) => setTimeout(resolve, 10));
  assert.ok(predicate(), 'Expected UI state before timeout');
}

afterEach(() => {
  for (const current of views.splice(0)) { current.unmount(); current.cleanup(); }
});

it('Ink submits Chinese text, renders a streamed answer once and shows total duration', async () => {
  const requests: RunAgentInput[] = [];
  const client: AgentClient = {
    async *runAgent(input) {
      requests.push(input);
      const events = [
        { type: 'RUN_STARTED', threadId: input.threadId, runId: input.runId },
        { type: 'TEXT_MESSAGE_CONTENT', messageId: 'a', delta: '平均值是 2。' },
        { type: 'TEXT_MESSAGE_END', messageId: 'a' },
        { type: 'MESSAGES_SNAPSHOT', messages: [{ id: 'a', role: 'assistant', content: '平均值是 2。' }] },
        { type: 'RUN_FINISHED', threadId: input.threadId, runId: input.runId, metadata: { durationMs: 1250 } },
      ];
      for (const event of events) yield event as BaseEvent;
    },
  };
  const current = view(client);
  await tick();
  current.stdin.write('请统计这些数字');
  await tick();
  current.stdin.write('\r');
  await until(() => store.getState().runStatus === 'completed');
  assert.equal(requests.length, 1);
  assert.equal(requests[0]?.messages.length, 1);
  assert.equal(requests[0]?.messages[0]?.content, '请统计这些数字');
  assert.deepEqual(requests[0]?.state, {});
  const text = store.getState().messages.map(getMessageTextContent).join('\n');
  assert.equal(text.match(/平均值是 2。/g)?.length, 1);
  assert.doesNotMatch(text, /Completed in/);
  assert.equal(store.getState().messages.at(-1)?.runSummary?.status, 'completed');
  assert.ok(store.getState().messages.at(-1)!.runSummary!.durationMs < 1250);
  await until(() => current.frames.join('').includes('Run completed'));
  assert.doesNotMatch(current.frames.join(''), /Choose a datasource to get started/);
  assert.doesNotMatch(current.frames.join(''), /no datasource/);
});

it('updates the context footer and open details during a run, then clears the sample on a new thread', async () => {
  let next: () => void = () => {};
  const waitForResult = new Promise<void>(resolve => { next = resolve; });
  const measurement = { model: 'GLM-5.2', maxInputTokens: 1000000, summaryThreshold: 850000 };
  const current = view({
    async *runAgent(input) {
      yield { type: 'RUN_STARTED', runId: input.runId, threadId: input.threadId } as BaseEvent;
      yield { type: 'CUSTOM', name: 'context_usage', value: {
        ...measurement, inputTokens: 862000, source: 'estimated', compacting: true,
      }} as BaseEvent;
      await waitForResult;
      yield { type: 'CUSTOM', name: 'context_usage', value: {
        ...measurement, inputTokens: 24200, source: 'reported', compacting: false,
      }} as BaseEvent;
      yield { type: 'RUN_FINISHED', runId: input.runId, threadId: input.threadId } as BaseEvent;
    },
  });
  const submit = async (text: string) => {
    current.stdin.write(text);
    await tick();
    current.stdin.write('\r');
  };
  const frame = () => latestOutputFrame(current);
  await until(() => frame().includes('—/1m tokens'));
  await submit('sales');
  await until(() => frame().includes('≈862k/1m tokens (86%) · 压缩中'));
  await submit('/context');
  await until(() => frame().includes('862,000 tokens · 后端估算'));
  next();
  await until(() => frame().includes('24,200 tokens · 模型回传'));
  current.stdin.write('q');
  await until(() => !frame().includes('常规摘要阈值') && frame().includes('24.2k/1m tokens (2%)'));
  await submit('/clear');
  await until(() => frame().includes('—/1m tokens'));
});

for (const [label, savedModel, oldLimit, savedTokens, expectedInput] of [
  ['previously unknown limit', 'GLM-5.2', null, 24000, '24k'],
  ['changed limit', 'GLM-5.2', 64000, 24000, '24k'],
  ['changed model', 'old-model', 64000, 24000, '—'],
  ['legacy reported zero', 'GLM-5.2', 64000, 0, '—'],
] as const) {
  it(`resumes with current context limits: ${label}`, async () => {
    const sessions = new SessionClient('http://127.0.0.1:8790', async () => ok({
      threadId: 'saved', title: 'Saved', createdAt: '', updatedAt: '', status: 'completed',
      hasCheckpoint: true, notice: null, messages: [],
      contextUsage: { model: savedModel, maxInputTokens: oldLimit, summaryThreshold: oldLimit ? 54400 : 170000,
        inputTokens: savedTokens, source: 'reported', compacting: false },
    }));
    const current = view(outputClient([]), 100, 28, sessions);
    await tick();
    await submit(current, '/resume saved');
    await until(() => store.getState().threadId === 'saved');
    const frame = () => latestOutputFrame(current);
    const percent = expectedInput === '—' ? '' : ' (2%)';
    await until(() => frame().includes(`Context ${expectedInput}/1m tokens${percent}`));
    await submit(current, '/context');
    await until(() => frame().includes('850,000 tokens') && frame().includes('1,000,000 tokens'));
    assert.match(frame(), expectedInput === '—' ? /暂无用量/ : /24,000 tokens · 模型回传/);
  });
}

for (const [model, numerator, detail] of [
  ['GLM-5.2', '24k', '24,000 tokens · 模型回传'],
  ['new-deployment', '—', '暂无用量'],
] as const) {
  it(`uses the restarted backend limits on resume with model ${model}`, async () => {
    const sessions = new SessionClient('http://127.0.0.1:8790', async () => ok({
      threadId: 'saved', title: 'Saved', createdAt: '', updatedAt: '', status: 'completed',
      hasCheckpoint: true, notice: null, messages: [],
      model, contextWindow: { maxInputTokens: 128000, summaryThreshold: 108800, limitSource: 'config' },
      contextUsage: { model: 'GLM-5.2', maxInputTokens: 64000, summaryThreshold: 54400,
        inputTokens: 24000, source: 'reported', compacting: false },
    }));
    const current = view(outputClient([]), 100, 28, sessions);
    await tick();
    await submit(current, '/resume saved');
    const frame = () => current.frames.map(stripVTControlCharacters).at(-1) ?? '';
    await until(() => frame().includes(model) && frame().includes(`${numerator}/128k tokens`));
    await submit(current, '/context');
    await until(() => frame().includes(detail) && frame().includes('128,000 tokens · 模型配置'));
    assert.match(frame(), /108,800 tokens/);
  });
}

for (const path of ['/outputs/report.csv', '/tmp/销售 报告.csv', '/report.csv']) {
  it(`Ink sends ${path} as a chat message`, async () => {
    const requests: RunAgentInput[] = [];
    const current = view(outputClient(requests));
    await tick();
    await submit(current, path);
    await until(() => requests.length > 0 || latestOutputFrame(current).includes('not supported'));
    assert.doesNotMatch(latestOutputFrame(current), /This command is not supported/);
    assert.doesNotMatch(current.frames.join(''), /No matching commands/);
    assert.equal(requests.length, 1);
    assert.equal(requests[0]?.messages.at(-1)?.content, path);
  });
}

it('Ink preserves partial output on stream failure and never retries', async () => {
  let attempts = 0;
  const current = view({
    async *runAgent() {
      attempts++;
      yield { type: 'TEXT_MESSAGE_CONTENT', messageId: 'a', delta: 'Partial answer' } as BaseEvent;
      throw new Error('INCOMPLETE_STREAM: connection ended');
    },
  }, 60, 24);
  await tick();
  current.stdin.write('Hello');
  await tick();
  current.stdin.write('\r');
  await until(() => store.getState().runStatus === 'failed');
  const text = store.getState().messages.map(getMessageTextContent).join('\n');
  assert.match(text, /Partial answer/);
  assert.match(text, /INCOMPLETE_STREAM/);
  assert.doesNotMatch(text, /Completed in|Retrying/);
  assert.equal(attempts, 1);
  current.stdout.columns = 80;
  current.stdout.emit('resize');
  await tick();
  assert.equal(store.getState().runStatus, 'failed');
});

it('Ink uses a final snapshot when the provider emits no text deltas', async () => {
  const current = view({
    async *runAgent(input) {
      yield { type: 'MESSAGES_SNAPSHOT', messages: [...input.messages, { id: 'a', role: 'assistant', content: 'Snapshot answer' }] } as BaseEvent;
      yield { type: 'RUN_FINISHED', threadId: input.threadId, runId: input.runId } as BaseEvent;
    },
  });
  await tick();
  current.stdin.write('Hello');
  await tick();
  current.stdin.write('\r');
  await until(() => store.getState().runStatus === 'completed');
  assert.match(store.getState().messages.map(getMessageTextContent).join('\n'), /Snapshot answer/);
});


it('Ink resumes native saved messages, rejects unsupported commands, and clears to a new thread', async () => {
  const requests: string[] = [];
  const sessions = new SessionClient('http://127.0.0.1:8790', async (url) => {
    requests.push(String(url));
    if (String(url).endsWith('/outputs')) {
      assert.equal(String(url), 'http://127.0.0.1:8790/api/v1/sessions/saved-thread/outputs');
      return ok({ files: [{ path: 'restored.csv', size: 10, modifiedAt: '2026-09-23T00:00:00Z' }] });
    }
    return ok({
      threadId: 'saved-thread', title: 'Saved statistics', createdAt: '', updatedAt: '',
      status: 'interrupted', hasCheckpoint: true,
      notice: 'Restored the last successful checkpoint; no work was replayed.',
      messages: [
        { id: 'saved-user', role: 'user', content: 'Previous question' },
        { id: 'saved-answer', role: 'assistant', content: 'Previous answer' },
      ],
    });
  });
  const current = view({ async *runAgent() { throw new Error('Commands must not invoke the model'); } }, 80, 24, sessions);
  const submit = async (text: string) => {
    current.stdin.write(text);
    await tick();
    current.stdin.write('\r');
    await tick();
  };
  await tick();
  await submit('/resume saved-thread');
  await until(() => store.getState().threadId === 'saved-thread');
  assert.equal(store.getState().messages.length, 2);
  assert.match(getMessageTextContent(store.getState().messages.at(-1)!), /Previous answer/);
  assert.deepEqual(requests, ['http://127.0.0.1:8790/api/v1/sessions/saved-thread']);
  await until(() => current.frames.join('').includes('no work was replayed'));
  await submit('/outputs');
  // Frames are Ink diff chunks; the last matching frame is not guaranteed to
  // repaint the file rows, so assert on the accumulated output instead.
  await until(() => current.frames.join('').includes('restored.csv'));
  assert.equal(store.getState().artifacts.length, 0);
  current.stdin.write('\x1b');
  await until(() => latestOutputFrame(current).includes('GLM-5.2'));
  await submit('/model');
  await until(() => current.frames.join('').includes('not supported'));
  await submit('/clear');
  await until(() => store.getState().threadId !== 'saved-thread');
  assert.equal(store.getState().messages.length, 0);
});

it('Ink keeps the saved thread when the session has no checkpoint', async () => {
  const sessions = new SessionClient('http://127.0.0.1:8790', async () => ok({
    threadId: 'saved-thread', title: 'Unfinished', createdAt: '', updatedAt: '',
    status: 'interrupted', hasCheckpoint: false,
    notice: 'No checkpoint was saved. Continue this conversation.',
    messages: [{ id: 'kept-user', role: 'user', content: 'Kept question' }],
  }));
  const current = view({ async *runAgent() { throw new Error('Resume must not invoke the model'); } }, 80, 24, sessions);
  await tick();
  current.stdin.write('/resume saved-thread');
  await tick();
  current.stdin.write('\r');
  await until(() => store.getState().threadId === 'saved-thread');
  assert.match(getMessageTextContent(store.getState().messages[0]!), /Kept question/);
  assert.match(current.frames.join(''), /Continue this conversation/);
});

it('/stop cancels the active run and stays on this thread', async () => {
  let release: () => void = () => {};
  const hanging = new Promise<void>((resolve) => { release = resolve; });
  const cancels: string[] = [];
  const stopped: string[] = [];
  const sessions = new SessionClient('http://127.0.0.1:8790', async (url, init) => {
    cancels.push(`${init?.method ?? 'GET'} ${String(url)}`);
    if (String(url).includes('/cancel')) return new Response(null, { status: 204 });
    throw new Error(`Unexpected session call ${String(url)}`);
  });
  const current = view({
    cancelRun(runId) { stopped.push(runId); release(); },
    async *runAgent() {
      await hanging;
    },
  }, 80, 24, sessions);
  await tick();
  current.stdin.write('keep going');
  await tick();
  current.stdin.write('\r');
  await until(() => store.getState().runStatus === 'running');
  const threadId = store.getState().threadId;
  const runId = store.getState().runId;
  assert.ok(runId);
  current.stdin.write('/stop');
  await tick();
  current.stdin.write('\r');
  await until(() => store.getState().runStatus !== 'running');
  assert.deepEqual(stopped, [runId]);
  assert.equal(store.getState().threadId, threadId);
  assert.equal(cancels[0], `POST http://127.0.0.1:8790/api/v1/runs/${runId}/cancel`);
  const text = store.getState().messages.map(getMessageTextContent).join('\n');
  assert.match(text, /keep going/);
  assert.doesNotMatch(text, /INCOMPLETE_STREAM/);
  assert.equal(store.getState().messages.at(-1)?.runSummary?.status, 'interrupted');
});

it('/stop leaves a queued run alone when its cancel returns after the original stream ends', async () => {
  let releaseOriginal!: () => void;
  const originalGate = new Promise<void>((resolve) => { releaseOriginal = resolve; });
  let cancelStarted!: () => void;
  const cancelSeen = new Promise<void>((resolve) => { cancelStarted = resolve; });
  let releaseCancel!: () => void;
  const cancelGate = new Promise<void>((resolve) => { releaseCancel = resolve; });
  let releaseQueued!: () => void;
  const queuedGate = new Promise<void>((resolve) => { releaseQueued = resolve; });
  const stopped: string[] = [];
  const runs: string[] = [];
  const sessions = new SessionClient('http://127.0.0.1:8790', async (url) => {
    if (String(url).includes('/cancel')) {
      cancelStarted();
      await cancelGate;
      return new Response(null, { status: 204 });
    }
    throw new Error(`Unexpected session call ${String(url)}`);
  });
  const current = view({
    cancelRun(runId) { stopped.push(runId); },
    async *runAgent(input) {
      runs.push(input.runId);
      if (runs.length === 1) {
        await originalGate;
        yield { type: 'RUN_FINISHED', threadId: input.threadId, runId: input.runId } as BaseEvent;
        return;
      }
      await queuedGate;
      yield { type: 'TEXT_MESSAGE_CONTENT', messageId: 'queued', delta: 'Queued answer' } as BaseEvent;
      yield { type: 'RUN_FINISHED', threadId: input.threadId, runId: input.runId } as BaseEvent;
    },
  }, 80, 24, sessions);
  await tick();
  await submit(current, 'first question');
  await until(() => store.getState().runStatus === 'running');
  const originalRunId = store.getState().runId;
  await submit(current, 'queued question');
  await submit(current, '/stop');
  await cancelSeen;
  releaseOriginal();
  await until(() => runs.length === 2 && store.getState().runId !== originalRunId && store.getState().runStatus === 'running');
  releaseCancel();
  await tick();
  assert.deepEqual(stopped, []);
  releaseQueued();
  await until(() => store.getState().runStatus === 'completed');
  const text = store.getState().messages.map(getMessageTextContent).join('\n');
  assert.match(text, /Queued answer/);
  assert.doesNotMatch(text, /CANCELLED|The run was cancelled/);
  assert.equal(store.getState().messages.at(-1)?.runSummary?.status, 'completed');
});

it('/resume list opens the picker and does not load a session id named list', async () => {
  const requests: string[] = [];
  const sessions = new SessionClient('http://127.0.0.1:8790', async (url) => {
    requests.push(String(url));
    const href = String(url);
    if (href.includes('/sessions?')) {
      return ok({ sessions: [{
        threadId: 'saved-thread', title: 'Saved statistics', createdAt: '', updatedAt: '',
        status: 'completed', hasCheckpoint: true,
      }] });
    }
    if (href.endsWith('/sessions/saved-thread')) {
      return ok({
        threadId: 'saved-thread', title: 'Saved statistics', createdAt: '', updatedAt: '',
        status: 'completed', hasCheckpoint: true, notice: null,
        messages: [{ id: 'saved-user', role: 'user', content: 'Previous question' }],
      });
    }
    return Response.json({ success: false, error: { code: 'RESOURCE_NOT_FOUND', message: 'missing' } }, { status: 404 });
  });
  const current = view({ async *runAgent() { throw new Error('Commands must not invoke the model'); } }, 80, 24, sessions);
  const shown = () => current.frames.map(stripVTControlCharacters).filter((frame) =>
    frame.includes('Resume Session') || frame.includes('GLM-5.2') || frame.includes('Resume failed')).at(-1) ?? '';
  await tick();
  await submit(current, '/resume list');
  await until(() => shown().includes('Resume Session') && shown().includes('Saved statistics'));
  assert.equal(store.getState().threadId, 'ui-test');
  assert.ok(requests.some((url) => url.includes('/sessions?limit=50')));
  assert.ok(requests.every((url) => !url.includes('/sessions/list')));
  current.stdin.write('\x1b');
  await until(() => shown().includes('GLM-5.2') && !shown().includes('Resume Session'));
  requests.length = 0;
  await submit(current, '/resume');
  await until(() => shown().includes('Resume Session'));
  assert.ok(requests.some((url) => url.includes('/sessions?limit=50')));
  assert.equal(store.getState().threadId, 'ui-test');
  current.stdin.write('\x1b');
  await until(() => shown().includes('GLM-5.2') && !shown().includes('Resume Session'));
  requests.length = 0;
  await submit(current, '/resume missing-id');
  await until(() => shown().includes('Resume failed'));
  assert.ok(requests.some((url) => url.endsWith('/sessions/missing-id')));
  assert.equal(store.getState().threadId, 'ui-test');
  requests.length = 0;
  await submit(current, '/resume latest');
  await until(() => store.getState().threadId === 'saved-thread');
  assert.ok(requests.some((url) => url.includes('/sessions?limit=1')));
  assert.ok(requests.some((url) => url.endsWith('/sessions/saved-thread')));
});

it('Ink accepts Chinese multiline input and Shift+Enter does not submit', async () => {
  const requests: RunAgentInput[] = [];
  const current = view({ async *runAgent(input) {
    requests.push(input);
    yield { type: 'RUN_FINISHED', threadId: input.threadId, runId: input.runId } as BaseEvent;
  } });
  await tick();
  current.stdin.write('你好');
  await tick();
  current.stdin.write('\x1b[13;2u');
  await tick();
  assert.equal(requests.length, 0);
  current.stdin.write('世界');
  await tick();
  current.stdin.write('\r');
  await until(() => store.getState().runStatus === 'completed');
  assert.equal(requests[0]?.messages[0]?.content, '你好\n世界');
});

it('Ink reconciles failed tool status from the authoritative final snapshot', async () => {
  const current = view({ async *runAgent(input) {
    yield { type: 'TOOL_CALL_START', toolCallId: 'bad-call', toolCallName: 'common__summarize_numbers' } as BaseEvent;
    yield { type: 'TOOL_CALL_RESULT', toolCallId: 'bad-call', messageId: 't', content: 'Invalid input' } as BaseEvent;
    yield { type: 'MESSAGES_SNAPSHOT', messages: [
      ...input.messages,
      { id: 'a', role: 'assistant', toolCalls: [{ id: 'bad-call', type: 'function', function: { name: 'common__summarize_numbers', arguments: '{}' } }] },
      { id: 't', role: 'tool', toolCallId: 'bad-call', content: 'Invalid input', error: 'error' },
      { id: 'answer', role: 'assistant', content: 'Please provide a list of numbers.' },
    ] } as BaseEvent;
    yield { type: 'RUN_FINISHED', threadId: input.threadId, runId: input.runId } as BaseEvent;
  } });
  await tick();
  current.stdin.write('Test error');
  await tick();
  current.stdin.write('\r');
  await until(() => store.getState().runStatus === 'completed');
  assert.equal(store.getState().toolCalls[0]?.status, 'failed');
  assert.match(store.getState().messages.map(getMessageTextContent).join('\n'), /Please provide a list/);
});

for (const error of [null, 'Query failed']) {
  it(`Ink keeps nl2sql outcome stable through result, snapshot and completion (error=${error})`, async () => {
    let releaseSnapshot!: () => void;
    let releaseFinish!: () => void;
    const snapshotGate = new Promise<void>((resolve) => { releaseSnapshot = resolve; });
    const finishGate = new Promise<void>((resolve) => { releaseFinish = resolve; });
    const content = JSON.stringify({ row_count: error ? 0 : 5, error });
    const expected = error ? 'failed' : 'success';
    const current = view({ async *runAgent(input) {
      yield { type: 'TOOL_CALL_START', toolCallId: 'nl2sql-call', toolCallName: 'task' } as BaseEvent;
      yield { type: 'TOOL_CALL_ARGS', toolCallId: 'nl2sql-call', delta: '{"subagent_type":"nl2sql"}' } as BaseEvent;
      yield { type: 'TOOL_CALL_END', toolCallId: 'nl2sql-call' } as BaseEvent;
      yield { type: 'TOOL_CALL_RESULT', toolCallId: 'nl2sql-call', messageId: 't', content } as BaseEvent;
      await snapshotGate;
      yield { type: 'MESSAGES_SNAPSHOT', messages: [
        ...input.messages,
        { id: 'a', role: 'assistant', toolCalls: [{ id: 'nl2sql-call', type: 'function', function: { name: 'task', arguments: '{"subagent_type":"nl2sql"}' } }] },
        { id: 't', role: 'tool', toolCallId: 'nl2sql-call', content },
        { id: 'answer', role: 'assistant', content: 'Query response' },
      ] } as BaseEvent;
      await finishGate;
      yield { type: 'RUN_FINISHED', threadId: input.threadId, runId: input.runId } as BaseEvent;
    } });
    const checkStatus = () => {
      assert.equal(store.getState().toolCalls[0]?.status, expected);
      const tool = store.getState().messages.flatMap((message) => message.elements)
        .find((element) => element.type === 'tool_call');
      assert.equal(tool?.toolCall?.status, expected, 'inline transcript badge');
    };
    await tick();
    try {
      await submit(current, '数据源有几个表');
      await until(() => store.getState().toolCalls[0]?.result === content);
      checkStatus();
      releaseSnapshot();
      await until(() => transcript().includes('Query response'));
      checkStatus();
      releaseFinish();
      await until(() => store.getState().runStatus === 'completed');
      checkStatus();
    } finally {
      releaseSnapshot();
      releaseFinish();
    }
  });
}

async function submit(current: ReturnType<typeof view>, text: string) {
  current.stdin.write(text);
  await tick();
  current.stdin.write('\r');
  await tick();
}
const transcript = () => store.getState().messages.map(getMessageTextContent).join('\n');

it('HITL: pre-answer usage joins session totals and the task counts once', async () => {
  const requests: RunAgentInput[] = [];
  const sessions = new SessionClient('http://127.0.0.1:8790', async (url) => {
    const runId = decodeURIComponent(String(url).split('/traces/')[1] ?? '');
    return ok({
      runId,
      nativeRunId: runId,
      threadId: 'ui-test',
      status: 'completed',
      errorMessage: null,
      startedAt: null,
      endedAt: null,
      durationMs: 10,
      model: null,
      // The question turn spent 14 tokens; the answer turn 26.
      usage: requests[0]?.runId === runId
        ? { inputTokens: 10, outputTokens: 4, totalTokens: 14, reasoningTokens: null, cacheReadTokens: null }
        : { inputTokens: 20, outputTokens: 6, totalTokens: 26, reasoningTokens: null, cacheReadTokens: null },
      totals: { modelCalls: 1, modelRounds: 1, toolCalls: 0, toolRounds: 0, subagentRuns: 0 },
      steps: [],
    });
  });
  const current = view({ async *runAgent(input) {
    requests.push(input);
    yield { type: 'RUN_STARTED', threadId: input.threadId, runId: input.runId } as BaseEvent;
    if (!input.answers) {
      yield { type: 'CUSTOM', name: 'human_feedback', value: [{
        type: 'human_feedback', interruptId: 'approve', message: 'Proceed?', options: ['yes'],
      }] } as BaseEvent;
      yield { type: 'RUN_FINISHED', runId: input.runId, metadata: { status: 'waiting_for_input' } } as BaseEvent;
    } else {
      yield { type: 'TEXT_MESSAGE_CONTENT', messageId: 'done', delta: 'done' } as BaseEvent;
      yield { type: 'TEXT_MESSAGE_END', messageId: 'done' } as BaseEvent;
      yield { type: 'RUN_FINISHED', runId: input.runId, metadata: { status: 'completed' } } as BaseEvent;
    }
  } }, 80, 24, sessions);
  await tick();
  await submit(current, 'Run it');
  await until(() => store.getState().runStatus === 'suspended');
  await submit(current, 'yes');
  await until(() => requests.length === 2 && store.getState().runStatus === 'completed');
  // Both segments' records land (the question turn's fetch starts while it
  // is still suspended; the answer turn fetches after settling).
  await until(() => store.getState().sessionStats.tokens.inputTokens === 30);
  const stats = store.getState().sessionStats;
  assert.equal(stats.runCount, 1, 'the HITL round is one task, not two');
  assert.equal(stats.completedRuns, 1);
  assert.deepEqual(stats.tokens, { inputTokens: 30, outputTokens: 10 });
});
const summaries = () => store.getState().messages.filter((message) => message.runSummary);

it('shows native child progress before the task, expands steps and keeps child output out of the answer', async () => {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => { release = resolve; });
  const current = view({ async *runAgent(input) {
    const events = [
      { type: 'SUBAGENT_STARTED', subagentRunId: 'child', parentToolCallId: 'delegate', name: 'nl2sql' },
      { type: 'STEP_STARTED', subagentRunId: 'child', stepName: 'perceptor' },
      { type: 'STEP_FINISHED', subagentRunId: 'child', stepName: 'perceptor' },
      { type: 'STEP_STARTED', subagentRunId: 'child', stepName: 'generator' },
      { type: 'TEXT_MESSAGE_CONTENT', subagentRunId: 'child', messageId: 'private', delta: 'child-private-answer' },
      { type: 'REASONING_MESSAGE_CONTENT', subagentRunId: 'child', messageId: 'private-reasoning', delta: 'child-private-reasoning' },
      { type: 'TOOL_CALL_START', subagentRunId: 'child', toolCallId: 'child-tool', toolCallName: 'read_file' },
    ];
    for (const event of events) yield event as AgentEvent;
    await gate;
    for (const event of [
      { type: 'SUBAGENT_FINISHED', subagentRunId: 'child' },
      { type: 'TOOL_CALL_START', toolCallId: 'delegate', toolCallName: 'task' },
      { type: 'TOOL_CALL_ARGS', toolCallId: 'delegate', delta: '{"subagent_type":"nl2sql"}' },
      { type: 'TOOL_CALL_RESULT', toolCallId: 'delegate', messageId: 'result', content: '{"error":"Query failed"}' },
      { type: 'TEXT_MESSAGE_CONTENT', messageId: 'root-answer', delta: 'Root answer' },
      { type: 'RUN_FINISHED', threadId: input.threadId, runId: input.runId },
    ]) yield event as AgentEvent;
  } }, 80, 34);
  await tick();
  try {
    await submit(current, 'How many tables?');
    await until(() => current.frames.join('').includes('generator'));
    assert.equal(store.getState().toolCalls.length, 1);
    assert.equal(store.getState().toolCalls[0]?.id, 'delegate');
    assert.equal(store.getState().runStatus, 'running');
    const before = store.getState().toolCalls[0]?.progress;
    store.handleLiveRunEvent({ type: 'SUBAGENT_ERROR', subagentRunId: 'child', message: 'stale', _clientRunId: 'old-run' });
    assert.equal(store.getState().toolCalls[0]?.progress, before, 'old stream cannot update current progress');
    current.stdin.write('draft');
    await tick();
    current.stdin.write('\x0f');
    await until(() => current.frames.join('').includes('perceptor'));
    assert.doesNotMatch(transcript(), /child-private/);
    assert.doesNotMatch(current.frames.join(''), /child-private|child-tool/);
    release();
    await until(() => store.getState().runStatus === 'completed');
    assert.equal(store.getState().toolCalls.length, 1);
    assert.equal(store.getState().toolCalls[0]?.status, 'failed');
    assert.equal(store.getState().toolCalls[0]?.progress?.steps.length, 2);
    assert.equal(summaries().length, 1);
    assert.match(transcript(), /Root answer/);
    assert.doesNotMatch(transcript(), /child-private/);
    await until(() => latestOutputFrame(current).includes('draft'));
  } finally {
    release();
  }
});

it('keeps repeated deltas and interleaved tools once across repeated snapshots', async () => {
  const current = view({ async *runAgent(input) {
    yield { type: 'TEXT_MESSAGE_CONTENT', messageId: 'a', delta: '哈哈' } as BaseEvent;
    yield { type: 'TEXT_MESSAGE_CONTENT', messageId: 'a', delta: '哈哈' } as BaseEvent;
    yield { type: 'TOOL_CALL_START', toolCallId: 't', toolCallName: 'read_file' } as BaseEvent;
    yield { type: 'TOOL_CALL_RESULT', toolCallId: 't', messageId: 'tool', content: 'ok' } as BaseEvent;
    yield { type: 'TEXT_MESSAGE_CONTENT', messageId: 'b', delta: 'Done' } as BaseEvent;
    const snapshot = { type: 'MESSAGES_SNAPSHOT', messages: [...input.messages,
      { id: 'a', role: 'assistant', content: '哈哈哈哈' },
      { id: 'b', role: 'assistant', content: 'Done' },
      { id: 'c', role: 'assistant', content: 'Extra' },
      { id: 'd', role: 'assistant', content: 'Extra' },
    ] } as BaseEvent;
    yield snapshot;
    yield snapshot;
    yield { type: 'RUN_FINISHED', threadId: input.threadId, runId: input.runId } as BaseEvent;
  } });
  await tick();
  await submit(current, 'Test');
  await until(() => summaries().length === 1);
  assert.equal(transcript().match(/哈哈/g)?.length, 2);
  assert.equal(transcript().match(/Done/g)?.length, 1);
  assert.equal(transcript().match(/Extra/g)?.length, 2, 'different message IDs may have identical text');
  assert.equal(store.getState().toolCalls[0]?.id, 't');
  assert.ok(transcript().indexOf('Done') < transcript().indexOf('Extra'));
});

it('second-round snapshot fallback uses the submitted user ID and preserves every new assistant ID', async () => {
  let previous: unknown[] = [];
  let count = 0;
  const current = view({ async *runAgent(input) {
    count++;
    const answers = count === 1 ? [{ id: 'old-a', role: 'assistant', content: 'Old answer' }]
      : [{ id: 'new-a', role: 'assistant', content: 'New one' }, { id: 'new-b', role: 'assistant', content: 'New two' }];
    const messages = [...previous, ...input.messages, ...answers];
    yield { type: 'MESSAGES_SNAPSHOT', messages } as BaseEvent;
    yield { type: 'RUN_FINISHED', threadId: input.threadId, runId: input.runId } as BaseEvent;
    previous = messages;
  } });
  await tick();
  await submit(current, 'First');
  await until(() => summaries().length === 1);
  await submit(current, 'Second');
  await until(() => summaries().length === 2);
  for (const answer of ['Old answer', 'New one', 'New two']) assert.equal(transcript().split(answer).length, 2);
});

it('a missing snapshot user boundary cannot reuse a historical answer', async () => {
  const current = view({ async *runAgent(input) {
    yield { type: 'MESSAGES_SNAPSHOT', messages: [{ id: 'old', role: 'assistant', content: 'Stale answer' }] } as BaseEvent;
    yield { type: 'RUN_FINISHED', threadId: input.threadId, runId: input.runId } as BaseEvent;
  } });
  await tick();
  await submit(current, 'New question');
  await until(() => summaries().length === 1);
  assert.doesNotMatch(transcript(), /Stale answer/);
});

it('dispatch time survives delayed duplicate starts and early completion snapshots until a real terminal', async () => {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => { release = resolve; });
  const current = view({ async *runAgent(input) {
    yield { type: 'TOOL_CALL_START', toolCallId: 't', toolCallName: 'read_file' } as BaseEvent;
    await new Promise((resolve) => setTimeout(resolve, 50));
    yield { type: 'RUN_STARTED', runId: input.runId, threadId: input.threadId } as BaseEvent;
    yield { type: 'RUN_STARTED', runId: input.runId, threadId: input.threadId } as BaseEvent;
    yield { type: 'TEXT_MESSAGE_CONTENT', messageId: 'a', delta: 'Answer' } as BaseEvent;
    yield { type: 'TEXT_MESSAGE_END', messageId: 'a' } as BaseEvent;
    yield { type: 'STATE_SNAPSHOT', snapshot: { runStatus: 'completed' } } as BaseEvent;
    await gate;
    yield { type: 'RUN_FINISHED', runId: input.runId, threadId: input.threadId } as BaseEvent;
  } });
  await tick();
  await submit(current, 'Wait');
  const dispatchTime = store.getState().runStartedAt;
  try {
    await until(() => transcript().includes('Answer'));
    await new Promise((resolve) => setTimeout(resolve, 3000));
    assert.equal(store.getState().runStatus, 'running');
    assert.equal(store.getState().runStartedAt, dispatchTime);
    assert.equal(store.getState().toolCalls[0]?.id, 't');
    assert.equal(summaries().length, 0);
    assert.match(current.frames.join(''), /Running/);
    assert.doesNotMatch(current.frames.join(''), /Run completed|working\.\.\./);
  } finally { release(); }
  await until(() => summaries().length === 1);
  assert.ok(summaries()[0]!.runSummary!.durationMs >= 3000);
});

for (const partial of [false, true]) it(`RUN_ERROR preserves exact code/message (partial=${partial})`, async () => {
  const current = view({ async *runAgent() {
    if (partial) yield { type: 'TEXT_MESSAGE_CONTENT', messageId: 'a', delta: 'Partial text' } as BaseEvent;
    yield { type: 'RUN_ERROR', code: 'MODEL_QUOTA', message: 'Provider connection quota reached' } as BaseEvent;
  } });
  await tick();
  await submit(current, 'Test');
  await until(() => summaries().length === 1);
  assert.match(transcript(), /Error \[MODEL_QUOTA\]: Provider connection quota reached/);
  if (partial) assert.match(transcript(), /Partial text/);
  assert.equal(summaries()[0]?.runSummary?.status, 'failed');
});

it('queued rounds retain separate summaries and ignore stale root events', async () => {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => { release = resolve; });
  const inputs: RunAgentInput[] = [];
  const current = view({ async *runAgent(input) {
    inputs.push(input);
    if (inputs.length === 1) await gate;
    else yield { type: 'RUN_FINISHED', threadId: input.threadId, runId: inputs[0]!.runId } as BaseEvent;
    yield { type: 'TEXT_MESSAGE_CONTENT', messageId: input.runId, delta: `Answer ${inputs.length}` } as BaseEvent;
    yield { type: 'RUN_FINISHED', threadId: input.threadId, runId: input.runId } as BaseEvent;
  } });
  await tick();
  await submit(current, 'First');
  await submit(current, 'Second');
  assert.equal(inputs.length, 1);
  release();
  await until(() => summaries().length === 2);
  assert.equal(inputs.length, 2);
  assert.notEqual(summaries()[0]?.id, summaries()[1]?.id);
  assert.match(transcript(), /Answer 1[\s\S]*Answer 2/);
  assert.deepEqual(inputs.map((input) => input.messages.length), [1, 1]);
  const last = summaries()[1]!;
  store.addRunSummary(inputs[1]!.threadId, inputs[1]!.runId, 'completed', 1);
  assert.equal(summaries().length, 2);
  store.startNewSession('new-thread');
  store.addRunSummary(inputs[1]!.threadId, inputs[1]!.runId, 'completed', 1);
  assert.equal(summaries().length, 0);
  assert.ok(last.runSummary);
});

for (const [columns, rows] of [[60, 24], [80, 24], [160, 40]] as const) it(`home/chat composer stays at the floor at ${columns}x${rows}`, async () => {
  const { stripVTControlCharacters } = await import('node:util');
  const { textWidth } = await import('./text-width.js');
  const current = view({ async *runAgent(input) {
    yield { type: 'TEXT_MESSAGE_CONTENT', messageId: 'answer', delta: 'A short answer.' } as BaseEvent;
    yield { type: 'RUN_FINISHED', runId: input.runId, threadId: input.threadId } as BaseEvent;
  } }, columns, rows);
  const frame = () => stripVTControlCharacters(current.frames.filter((frame) => frame.includes('GLM-5.2')).at(-1) ?? '');
  const checkFrame = (width: number, height: number) => {
    const lines = frame().trimEnd().split('\n');
    assert.equal(lines.length, height);
    assert.match(lines.at(-1)!, /GLM-5.2/);
    assert.ok(lines.every((line) => textWidth(line) <= width), 'no horizontal overflow');
  };
  await tick(); await tick();
  checkFrame(columns, rows);
  assert.match(frame(), /Try statistics|Summarize the numbers/);
  current.stdin.write('\x1b[200~one\ntwo\nthree\nfour\nfive\nsix\x1b[201~');
  await tick(); await tick();
  checkFrame(columns, rows);
  assert.match(frame(), /Try statistics|Summarize the numbers/);
  current.stdin.write('\r');
  await until(() => summaries().length === 1);
  await tick();
  checkFrame(columns, rows);
  const composerColumns = columns > 120 ? columns - 42 : columns;
  const promptLine = frame().split('\n').find((line) => line.includes('› Ask a question'));
  assert.ok(promptLine?.startsWith('   › '), 'composer prompt shares the transcript inset');
  assert.ok(promptLine && promptLine.slice(0, composerColumns).includes('Ask a question'), 'composer fits the chat pane');
  current.stdin.write('\x1b[200~one\ntwo\nthree\nfour\nfive\nsix\x1b[201~');
  await tick(); await tick();
  checkFrame(columns, rows);
  current.stdout.columns = 60;
  current.stdout.rows = 24;
  current.stdout.emit('resize');
  await tick(); await tick();
  checkFrame(60, 24);
});

it('renders streamed tool targets and Ctrl+O reveals the hidden output without another request', async () => {
  const { stripVTControlCharacters } = await import('node:util');
  let requests = 0;
  const current = view({ async *runAgent(input) {
    requests++;
    yield { type: 'RUN_STARTED', threadId: input.threadId, runId: input.runId } as BaseEvent;
    yield { type: 'TOOL_CALL_START', toolCallId: 'read', toolCallName: 'read_file' } as BaseEvent;
    for (const delta of ['{"file_path":', '"/tmp/数据.md"}']) {
      yield { type: 'TOOL_CALL_ARGS', toolCallId: 'read', delta } as BaseEvent;
    }
    yield { type: 'TOOL_CALL_END', toolCallId: 'read' } as BaseEvent;
    yield { type: 'TOOL_CALL_RESULT', toolCallId: 'read', messageId: 'result',
      content: Array.from({ length: 8 }, (_, i) => `Output line ${i + 1}`).join('\n') } as BaseEvent;
    yield { type: 'RUN_FINISHED', threadId: input.threadId, runId: input.runId } as BaseEvent;
  } });
  const frame = () => stripVTControlCharacters(current.frames.filter((value) => value.includes('GLM-5.2')).at(-1) ?? '');
  await tick();
  current.stdin.write('Read the file');
  await tick();
  current.stdin.write('\r');
  await until(() => frame().includes('Run completed'));
  assert.match(frame(), /Read \/tmp\/数据.md/);
  assert.match(frame(), /Ctrl\+O details/);
  assert.doesNotMatch(frame(), /Output line 8/);
  current.stdin.write('\x0f');
  await until(() => frame().includes('Output line 8'));
  current.stdin.write('\x0f');
  await until(() => !frame().includes('Output line 8'));
  assert.equal(requests, 1);
});

it('slash menu, completion and help expose only supported commands including outputs', async () => {
  const current = view({ async *runAgent() { throw new Error('Must not call the model'); } });
  await tick();
  current.stdin.write('/');
  await tick(); await tick();
  const menu = current.frames.at(-1)!;
  for (const command of ['help', 'clear', 'resume', 'outputs', 'exit']) assert.match(menu, new RegExp(command));
  assert.doesNotMatch(menu, /\/model|\/datasource|\/skill|\/login/);
  current.stdin.write('mo');
  await tick();
  current.stdin.write('\t');
  await tick();
  assert.doesNotMatch(current.frames.at(-1)!, /\/model/);
});

function latestOutputFrame(current: ReturnType<typeof view>): string {
  return current.frames.map(stripVTControlCharacters).filter((frame) =>
    frame.includes('GLM-5.2') || frame.includes('Outputs (') || frame.includes('Outputs /')).at(-1) ?? '';
}

function outputClient(requests: RunAgentInput[]): AgentClient {
  return { async *runAgent(input) {
    requests.push(input);
    yield { type: 'TEXT_MESSAGE_CONTENT', messageId: 'answer', delta: 'Report ready.' } as BaseEvent;
    yield { type: 'RUN_FINISHED', threadId: input.threadId, runId: input.runId } as BaseEvent;
  } };
}

for (const columns of [60, 80, 160]) it(`/outputs opens and closes the full view without a sidebar at ${columns} columns`, async () => {
  const requests: RunAgentInput[] = [];
  const calls: string[] = [];
  const sessions = new SessionClient('http://127.0.0.1:8790', async (url) => {
    calls.push(String(url));
    if (String(url).includes('/outputs/preview?')) {
      return ok({ type: 'file', path: '销售报告.md', content: '# Sales\n\nTotal: 42' });
    }
    if (String(url).includes('/traces/')) {
      // Terminal reconciliation fetches the saved run record after RUN_FINISHED.
      return ok({
        runId: 'trace-run', nativeRunId: 'trace-native', threadId: 'ui-test',
        status: 'completed', errorMessage: null, startedAt: null, endedAt: null,
        durationMs: 0, model: null, usage: null,
        totals: { modelCalls: 0, modelRounds: 0, toolCalls: 0, toolRounds: 0, subagentRuns: 0 },
        steps: [],
      });
    }
    assert.equal(String(url), 'http://127.0.0.1:8790/api/v1/sessions/ui-test/outputs');
    return ok({ files: [{ path: '销售报告.md', size: 20, modifiedAt: '2026-09-23T00:00:00Z' }] });
  });
  const current = view(outputClient(requests), columns, 24, sessions);
  const frame = () => latestOutputFrame(current);
  await tick();
  assert.doesNotMatch(frame(), /Outputs 0|Ctrl\+G/);
  await submit(current, 'Generate a report');
  await until(() => frame().includes('Run completed'));
  assert.equal(store.getState().artifacts.length, 0); // Native writes have no artifact event.
  assert.doesNotMatch(frame(), /Outputs 1|Ctrl\+G/);
  await submit(current, '/outputs');
  await until(() => frame().includes('Outputs (1)'));
  assert.doesNotMatch(frame(), /GLM-5.2/);
  current.stdin.write('\r');
  await until(() => frame().includes('Total: 42'));
  current.stdin.write('\x1b');
  await until(() => frame().includes('Outputs (1)'));
  current.stdin.write('\x1b');
  await until(() => frame().includes('GLM-5.2'));
  assert.match(frame(), /Report ready/);
  assert.doesNotMatch(frame(), /Outputs 1|Ctrl\+G/);
  assert.equal(requests.length, 1);
  // outputs list + trace record (terminal reconciliation) + outputs preview.
  assert.equal(calls.length, 3);
  await submit(current, '/outputs');
  await until(() => frame().includes('Outputs (1)'));
  assert.equal(calls.length, 4); // Reopening refreshes files instead of caching the list.
});

it('/outputs opens the empty view and q returns to the home composer', async () => {
  const sessions = new SessionClient('http://127.0.0.1:8790', async () => ok({ files: [] }));
  const current = view({ async *runAgent() { throw new Error('Must not call the model'); } }, 160, 24, sessions);
  const frame = () => latestOutputFrame(current);
  await tick();
  await submit(current, '/outputs');
  await until(() => frame().includes('Outputs (0)'));
  current.stdin.write('q');
  await until(() => frame().includes('GLM-5.2'));
  assert.doesNotMatch(frame(), /Outputs \(0\)|Ctrl\+G/);
});

it('/outputs reports backend failures instead of displaying an empty list', async () => {
  const sessions = new SessionClient('http://127.0.0.1:8790', async () =>
    Response.json({ success: false, error: { code: 'INTERNAL_ERROR', message: 'Unable to list session outputs' } }, { status: 500 }));
  const current = view({ async *runAgent() { throw new Error('Must not call the model'); } }, 160, 24, sessions);
  await tick();
  await submit(current, '/outputs');
  await until(() => latestOutputFrame(current).includes('Unable to list session outputs'));
  assert.doesNotMatch(latestOutputFrame(current), /Outputs \(0\)/);
});

it('discards output responses from a session that has been cleared', async () => {
  let finish!: (response: Response) => void;
  const response = new Promise<Response>((resolve) => { finish = resolve; });
  const sessions = new SessionClient('http://127.0.0.1:8790', async () => response);
  const current = view({ async *runAgent() { throw new Error('Must not call the model'); } }, 160, 24, sessions);
  await tick();
  await submit(current, '/outputs');
  await until(() => latestOutputFrame(current).includes('Loading session outputs'));
  await submit(current, '/clear');
  await until(() => store.getState().threadId !== 'ui-test');
  finish(ok({ files: [{ path: 'old.txt', size: 4, modifiedAt: '2026-09-23T00:00:00Z' }] }));
  await tick();
  await tick();
  assert.doesNotMatch(latestOutputFrame(current), /Outputs \(1\)|old.txt/);
});

for (const status of [401, 403, 409, 422]) it(`HTTP ${status} produces one failure summary without retry or login UI`, async () => {
  const { AguiClientError } = await import('../protocol/agui-client.js');
  let attempts = 0;
  const current = view({ async *runAgent() { attempts++; throw new AguiClientError('Rejected request', 'HTTP_ERROR', status); } });
  await tick();
  await submit(current, 'Test rejection');
  await until(() => summaries().length === 1);
  assert.equal(summaries()[0]?.runSummary?.status, 'failed');
  assert.match(transcript(), /Error \[HTTP_ERROR\]: Rejected request/);
  assert.doesNotMatch(transcript(), /Retrying|register|login|Run completed/);
  assert.equal(attempts, 1);
});

it('low-height fallback remains usable at 60 columns and allows exit', async () => {
  const current = view({ async *runAgent() { throw new Error('Must not call the model'); } }, 60, 18);
  await tick();
  assert.match(current.frames.join(''), /Terminal too small/);
  assert.match(current.frames.join(''), /60x19/);
  current.stdin.write('\x03');
  await tick();
  current.stdin.write('\x03');
  await current.waitUntilExit();
});

for (const selected of ['拒绝执行', '/tmp/data']) it(`Ink submits the selected HITL button ${selected} using arrows and Enter`, async () => {
  const requests: RunAgentInput[] = [];
  const current = view({ async *runAgent(input) {
    requests.push(input);
    yield { type: 'RUN_STARTED', threadId: input.threadId, runId: input.runId } as BaseEvent;
    yield { type: 'CUSTOM', name: 'human_feedback', value: input.answers ? [] : [{
      type: 'human_feedback', interruptId: 'approve', message: 'Authorize this command?',
      options: ['允许执行', selected, '重新规划'],
    }] } as BaseEvent;
    yield { type: 'RUN_FINISHED', threadId: input.threadId, runId: input.runId,
      metadata: { status: input.answers ? 'completed' : 'waiting_for_input' } } as BaseEvent;
  } });
  await tick();
  await submit(current, 'Run the command');
  await until(() => store.getState().runStatus === 'suspended');
  current.stdin.write('\r');
  await tick();
  assert.equal(requests.length, 1);
  current.stdin.write('\x1b[B');
  await tick();
  current.stdin.write('\x1b[B');
  await tick();
  current.stdin.write('\r');
  await until(() => requests.length === 2 && store.getState().runStatus === 'completed');
  assert.deepEqual(requests[1]?.answers, { approve: selected });
  assert.deepEqual(requests[1]?.messages, []);
  assert.equal(requests[1]?.threadId, requests[0]?.threadId);
  assert.match(current.frames.join(''), /上下键选择/);
});

it('Ink answers HITL in the same thread without sending a new user message', async () => {
  const requests: RunAgentInput[] = [];
  const client: AgentClient = {
    async *runAgent(input) {
      requests.push(input);
      yield { type: 'RUN_STARTED', threadId: input.threadId, runId: input.runId } as BaseEvent;
      if (!input.answers) {
        yield { type: 'CUSTOM', name: 'human_feedback', value: [{ type: 'human_feedback', interruptId: 'ask-1', message: 'Which identity?', options: ['user_id'] }] } as BaseEvent;
        yield { type: 'RUN_FINISHED', threadId: input.threadId, runId: input.runId, metadata: { status: 'waiting_for_input' } } as BaseEvent;
      } else {
        yield { type: 'CUSTOM', name: 'human_feedback', value: [] } as BaseEvent;
        yield { type: 'TEXT_MESSAGE_CONTENT', messageId: 'answer', delta: 'SQL ready' } as BaseEvent;
        yield { type: 'TEXT_MESSAGE_END', messageId: 'answer' } as BaseEvent;
        yield { type: 'RUN_FINISHED', threadId: input.threadId, runId: input.runId, metadata: { status: 'completed' } } as BaseEvent;
      }
    },
  };
  const current = view(client);
  await tick(); current.stdin.write('SQL'); await tick(); current.stdin.write('\r');
  await until(() => store.getState().runStatus === 'suspended');
  current.stdin.write('user_id'); await tick(); current.stdin.write('\r');
  await until(() => requests.length === 2 && store.getState().runStatus === 'completed');
  assert.deepEqual(requests[1]?.answers, { 'ask-1': 'user_id' });
  assert.deepEqual(requests[1]?.messages, []);
  assert.equal(requests[0]?.threadId, requests[1]?.threadId);
});

for (const [columns, rows] of [[60, 19], [80, 24]] as const) it(`long HITL questions stay scrollable without squeezing the composer at ${columns}x${rows}`, async () => {
  const question = Array.from({ length: 12 }, (_, i) => `问题第 ${i + 1} 项：请确认统计口径和字段的选择。`).join('\n');
  const current = view({ async *runAgent(input) {
    yield { type: 'TEXT_MESSAGE_CONTENT', messageId: 'before-question', delta: '请先确认以下统计口径。' } as BaseEvent;
    yield { type: 'CUSTOM', name: 'human_feedback', value: [{
      type: 'human_feedback', interruptId: 'long-question', message: question,
      options: ['user_id', 'device_id', 'account_id'],
    }] } as BaseEvent;
    yield { type: 'RUN_FINISHED', runId: input.runId, metadata: { status: 'waiting_for_input' } } as BaseEvent;
  } }, columns, rows);
  const frame = () => stripVTControlCharacters(current.frames.filter(value => value.includes('GLM-5.2')).at(-1) ?? '');
  await tick();
  await submit(current, 'Ask me a detailed question');
  await until(() => store.getState().runStatus === 'suspended');
  await tick(); await tick();
  assert.ok(transcript().includes(question), 'the complete question belongs in the scrollable conversation');
  assert.equal(transcript().match(/请先确认以下统计口径。/g)?.length, 1, 'buffered model text must not overwrite the question');
  assert.match(transcript(), /user_id.*device_id.*account_id/);
  current.stdin.write('\x1b[200~第一行\n第二行\n第三行\x1b[201~');
  await tick(); await tick();
  const lines = frame().trimEnd().split('\n');
  assert.equal(lines.length, rows);
  assert.match(lines.at(-1)!, /GLM-5.2/);
  assert.match(frame(), /› 第一行/);
  assert.match(frame(), /第二行/);
  assert.match(frame(), /第三行/);
  assert.match(frame(), /请回答上方问题/);
});

for (const emitResult of [true, false]) it(`HITL resume completes the original inline tool and stops its timer (result event=${emitResult})`, async () => {
  let finish!: () => void;
  const finishGate = new Promise<void>(resolve => { finish = resolve; });
  let snapshotSeen = false;
  let savedMessages: unknown[] = [];
  const current = view({ async *runAgent(input) {
    if (!input.answers) {
      savedMessages = [...input.messages, { id: 'ask-message', role: 'assistant', toolCalls: [{
        id: 'ask-tool', type: 'function', function: { name: 'request_human_feedback', arguments: '{"question":"Which ID?"}' },
      }] }];
      yield { type: 'TOOL_CALL_START', toolCallId: 'ask-tool', toolCallName: 'request_human_feedback' } as BaseEvent;
      yield { type: 'TOOL_CALL_END', toolCallId: 'ask-tool' } as BaseEvent;
      yield { type: 'CUSTOM', name: 'human_feedback', value: [{ type: 'human_feedback', interruptId: 'ask', message: 'Which ID?' }] } as BaseEvent;
      yield { type: 'MESSAGES_SNAPSHOT', messages: savedMessages } as unknown as BaseEvent;
      yield { type: 'RUN_FINISHED', runId: input.runId, metadata: { status: 'waiting_for_input' } } as BaseEvent;
    } else {
      if (emitResult) yield { type: 'TOOL_CALL_RESULT', toolCallId: 'ask-tool', messageId: 'reply', content: 'user_id' } as BaseEvent;
      yield { type: 'CUSTOM', name: 'human_feedback', value: [] } as BaseEvent;
      yield { type: 'MESSAGES_SNAPSHOT', messages: [...savedMessages,
        { id: 'reply', role: 'tool', toolCallId: 'ask-tool', content: 'user_id' },
      ] } as unknown as BaseEvent;
      snapshotSeen = true;
      await finishGate;
      yield { type: 'RUN_FINISHED', runId: input.runId } as BaseEvent;
    }
  } });
  const inlineTools = () => store.getState().messages.flatMap(message => message.elements)
    .flatMap(element => element.type === 'tool_call' && element.toolCallId === 'ask-tool' ? [element] : []);
  await tick();
  await submit(current, 'Ask me');
  await until(() => store.getState().runStatus === 'suspended');
  const startedAt = inlineTools()[0]?.toolCall?.startedAtMs;
  try {
    await submit(current, 'user_id');
    await until(() => snapshotSeen);
    assert.equal(inlineTools().length, 1, 'resume must update the original tool instead of adding another badge');
    const completed = inlineTools()[0]!.toolCall!;
    assert.equal(completed.name, 'request_human_feedback');
    assert.equal(completed.status, 'success');
    assert.equal(completed.result, 'user_id');
    assert.equal(completed.startedAtMs, startedAt);
    assert.ok(completed.finishedAtMs !== undefined && completed.finishedAtMs >= startedAt!);
    const stoppedAt = completed.finishedAtMs;
    finish();
    await until(() => store.getState().runStatus === 'completed');
    assert.equal(inlineTools()[0]?.toolCall?.finishedAtMs, stoppedAt, 'later completion must not restart the tool clock');
  } finally {
    finish();
  }
});

it('queued prompts wait for an explicit HITL reply and resume afterwards', async () => {
  let release!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  const requests: RunAgentInput[] = [];
  const current = view({ async *runAgent(input) {
    requests.push(input);
    if (requests.length === 1) {
      await gate;
      yield { type: 'CUSTOM', name: 'human_feedback', value: [{ type: 'human_feedback', interruptId: 'approval', message: 'Approve?' }] } as BaseEvent;
      yield { type: 'RUN_FINISHED', runId: input.runId, metadata: { status: 'waiting_for_input' } } as BaseEvent;
    } else {
      yield { type: 'CUSTOM', name: 'human_feedback', value: [] } as BaseEvent;
      yield { type: 'RUN_FINISHED', runId: input.runId, metadata: { status: 'completed' } } as BaseEvent;
    }
  } });
  await tick();
  await submit(current, 'First task');
  await submit(current, 'Queued task');
  release();
  await until(() => store.getState().runStatus === 'suspended');
  await tick(); await tick();
  assert.equal(requests.length, 1);
  await submit(current, 'yes');
  await until(() => requests.length === 3 && store.getState().runStatus === 'completed');
  assert.deepEqual(requests[1]?.answers, { approval: 'yes' });
  assert.equal(requests[2]?.answers, undefined);
  assert.equal(requests[2]?.messages[0]?.content, 'Queued task');
});

for (const failure of ['RUN_ERROR', 'disconnect', 'stop'] as const) {
  it(`HITL answer recovery clears a consumed interrupt after ${failure}`, async () => {
    const requests: RunAgentInput[] = [];
    let release!: () => void;
    const gate = new Promise<void>(resolve => { release = resolve; });
    let refreshes = 0;
    const sessions = new SessionClient('http://127.0.0.1:8790', async (url) => {
      if (String(url).endsWith('/cancel')) return new Response(null, { status: 204 });
      if (String(url).includes('/traces/')) return traceOk(url);
      refreshes++;
      return ok({ threadId: 'ui-test', title: 'Task', createdAt: '', updatedAt: '',
        status: 'interrupted', hasCheckpoint: true, notice: null, messages: [], pendingInteractions: [] });
    });
    const current = view({
      cancelRun() { release(); },
      async *runAgent(input) {
        requests.push(input);
        yield { type: 'RUN_STARTED', threadId: input.threadId, runId: input.runId } as BaseEvent;
        if (requests.length === 1) {
          yield { type: 'CUSTOM', name: 'human_feedback', value: [{
            type: 'human_feedback', interruptId: 'consumed', message: 'Approve?',
          }] } as BaseEvent;
          yield { type: 'RUN_FINISHED', runId: input.runId, metadata: { status: 'waiting_for_input' } } as BaseEvent;
        } else if (requests.length === 2) {
          if (failure === 'stop') await gate;
          if (failure === 'RUN_ERROR') {
            yield { type: 'RUN_ERROR', runId: input.runId, code: 'MODEL_ERROR', message: 'Model failed' } as BaseEvent;
          } else {
            throw new Error(failure === 'stop' ? 'The run was cancelled' : 'Connection lost');
          }
        } else {
          yield { type: 'RUN_FINISHED', runId: input.runId } as BaseEvent;
        }
      },
    }, 80, 24, sessions);
    await tick();
    await submit(current, 'First task');
    await until(() => store.getState().runStatus === 'suspended');
    await submit(current, 'yes');
    await until(() => requests.length === 2);
    if (failure === 'stop') await submit(current, '/stop');
    // stop also merges the interrupted checkpoint (pending + replies) from
    // the same session read the refresh uses; count it as a refresh.
    await until(() => refreshes >= 1 && store.getState().runStatus !== 'running');
    await submit(current, 'Continue the task');
    await until(() => requests.length === 3 && store.getState().runStatus === 'completed');
    assert.deepEqual(requests[1]?.answers, { consumed: 'yes' });
    assert.equal(requests[2]?.answers, undefined);
    assert.equal(requests[2]?.messages[0]?.content, 'Continue the task');
    assert.equal(requests[2]?.threadId, 'ui-test');
  });
}

for (const recovery of ['offline', 'still-running'] as const) {
  it(`HITL answer recovery retries synchronization before sending when ${recovery}`, async () => {
    const requests: RunAgentInput[] = [];
    let refreshes = 0;
    const sessions = new SessionClient('http://127.0.0.1:8790', async (url) => {
      if (String(url).includes('/traces/')) return traceOk(url);
      refreshes++;
      if (refreshes === 1 && recovery === 'offline') throw new Error('Offline');
      return ok({ threadId: 'ui-test', title: 'Task', createdAt: '', updatedAt: '',
        status: refreshes === 1 ? 'running' : 'interrupted', hasCheckpoint: true,
        notice: null, messages: [], pendingInteractions: [] });
    });
    const current = view({ async *runAgent(input) {
      requests.push(input);
      if (requests.length === 1) {
        yield { type: 'CUSTOM', name: 'human_feedback', value: [{
          type: 'human_feedback', interruptId: 'old', message: 'Approve?',
        }] } as BaseEvent;
        yield { type: 'RUN_FINISHED', runId: input.runId, metadata: { status: 'waiting_for_input' } } as BaseEvent;
      } else if (requests.length === 2) {
        throw new Error('Disconnected');
      } else {
        yield { type: 'RUN_FINISHED', runId: input.runId } as BaseEvent;
      }
    } }, 80, 24, sessions);
    await tick();
    await submit(current, 'Task');
    await until(() => store.getState().runStatus === 'suspended');
    await submit(current, 'yes');
    await until(() => current.frames.join('').includes(recovery === 'offline' ? 'Unable to refresh' : 'still stopping'));
    assert.equal(requests.length, 2);
    await submit(current, 'Continue');
    await until(() => requests.length === 3 && store.getState().runStatus === 'completed');
    assert.equal(refreshes, 2);
    assert.equal(requests[2]?.answers, undefined);
    assert.equal(requests[2]?.messages[0]?.content, 'Continue');
  });
}

for (const interruptId of ['old', 'remaining']) {
  it(`HITL answer recovery retains the authoritative pending interrupt ${interruptId}`, async () => {
    const requests: RunAgentInput[] = [];
    let refreshed = false;
    const sessions = new SessionClient('http://127.0.0.1:8790', async (url) => {
      if (String(url).includes('/traces/')) return traceOk(url);
      refreshed = true;
      return ok({ threadId: 'ui-test', title: 'Task', createdAt: '', updatedAt: '',
        status: 'interrupted', hasCheckpoint: true, notice: null, messages: [],
        pendingInteractions: [{ type: 'human_feedback', interruptId, message: 'Confirm again?' }] });
    });
    const current = view({ async *runAgent(input) {
      requests.push(input);
      if (requests.length === 1) {
        yield { type: 'CUSTOM', name: 'human_feedback', value: [{
          type: 'human_feedback', interruptId: 'old', message: 'Approve?',
        }] } as BaseEvent;
        yield { type: 'RUN_FINISHED', runId: input.runId, metadata: { status: 'waiting_for_input' } } as BaseEvent;
      } else if (requests.length === 2) {
        yield { type: 'RUN_ERROR', runId: input.runId, code: 'FAILED', message: 'Failed' } as BaseEvent;
      } else {
        yield { type: 'CUSTOM', name: 'human_feedback', value: [] } as BaseEvent;
        yield { type: 'RUN_FINISHED', runId: input.runId } as BaseEvent;
      }
    } }, 80, 24, sessions);
    await tick();
    await submit(current, 'Task');
    await until(() => store.getState().runStatus === 'suspended');
    await submit(current, 'yes');
    await until(() => refreshed && transcript().includes('Confirm again?'));
    await submit(current, 'retry');
    await until(() => requests.length === 3 && store.getState().runStatus === 'completed');
    assert.deepEqual(requests[2]?.answers, { [interruptId]: 'retry' });
    assert.deepEqual(requests[2]?.messages, []);
  });
}

it('HITL answer recovery blocks queued messages until pending interactions are synchronized', async () => {
  const requests: RunAgentInput[] = [];
  let failAnswer!: () => void;
  const answerGate = new Promise<void>(resolve => { failAnswer = resolve; });
  let finishRefresh!: () => void;
  const refreshGate = new Promise<void>(resolve => { finishRefresh = resolve; });
  let refreshing = false;
  const sessions = new SessionClient('http://127.0.0.1:8790', async (url) => {
    if (String(url).includes('/traces/')) return traceOk(url);
    refreshing = true;
    await refreshGate;
    return ok({ threadId: 'ui-test', title: 'Task', createdAt: '', updatedAt: '',
      status: 'error', hasCheckpoint: true, notice: null, messages: [], pendingInteractions: [] });
  });
  const current = view({ async *runAgent(input) {
    requests.push(input);
    if (requests.length === 1) {
      yield { type: 'CUSTOM', name: 'human_feedback', value: [{
        type: 'human_feedback', interruptId: 'old', message: 'Approve?',
      }] } as BaseEvent;
      yield { type: 'RUN_FINISHED', runId: input.runId, metadata: { status: 'waiting_for_input' } } as BaseEvent;
    } else if (requests.length === 2) {
      await answerGate;
      yield { type: 'RUN_ERROR', runId: input.runId, code: 'FAILED', message: 'Failed' } as BaseEvent;
    } else {
      yield { type: 'RUN_FINISHED', runId: input.runId } as BaseEvent;
    }
  } }, 80, 24, sessions);
  await tick();
  await submit(current, 'Task');
  await until(() => store.getState().runStatus === 'suspended');
  await submit(current, 'yes');
  await until(() => requests.length === 2 && store.getState().runStatus === 'running');
  await submit(current, 'Queued task');
  failAnswer();
  await until(() => refreshing && store.getState().runStatus === 'failed');
  await tick(); await tick();
  assert.equal(requests.length, 2);
  finishRefresh();
  await until(() => requests.length === 3 && store.getState().runStatus === 'completed');
  assert.equal(requests[2]?.answers, undefined);
  assert.equal(requests[2]?.messages[0]?.content, 'Queued task');
});

it('HITL manual recovery holds queued prompts while preparing the manual run', async () => {
  const requests: RunAgentInput[] = [];
  let failAnswer!: () => void;
  const answerGate = new Promise<void>(resolve => { failAnswer = resolve; });
  let finishDefaults!: () => void;
  const defaultsGate = new Promise<void>(resolve => { finishDefaults = resolve; });
  let finishManual!: () => void;
  const manualGate = new Promise<void>(resolve => { finishManual = resolve; });
  let preparingManual = false;
  let defaultsRequested = false;
  class DefaultsClient extends ConfigClient {
    override async listSkills() { return []; }
    override async getRunDefaults(): Promise<RunDefaults> {
      if (!preparingManual) throw new Error('No defaults available');
      defaultsRequested = true;
      await defaultsGate;
      return { enabledDatasourceIds: [], enabledKnowledgeIds: [], enabledMcpServerIds: [] };
    }
  }
  let refreshes = 0;
  const sessions = new SessionClient('http://127.0.0.1:8790', async (url) => {
    if (String(url).includes('/traces/')) return traceOk(url);
    if (++refreshes === 1) throw new Error('Offline');
    preparingManual = true;
    return ok({ threadId: 'ui-test', title: 'Task', createdAt: '', updatedAt: '',
      status: 'error', hasCheckpoint: true, notice: null, messages: [], pendingInteractions: [] });
  });
  const current = view({ async *runAgent(input) {
    requests.push(input);
    if (requests.length === 1) {
      yield { type: 'CUSTOM', name: 'human_feedback', value: [{
        type: 'human_feedback', interruptId: 'old', message: 'Approve?',
      }] } as BaseEvent;
      yield { type: 'RUN_FINISHED', runId: input.runId, metadata: { status: 'waiting_for_input' } } as BaseEvent;
    } else if (requests.length === 2) {
      await answerGate;
      throw new Error('Disconnected');
    } else {
      if (requests.length === 3) await manualGate;
      yield { type: 'RUN_FINISHED', runId: input.runId } as BaseEvent;
    }
  } }, 80, 24, sessions, new DefaultsClient({ baseUrl: 'http://127.0.0.1:8790' }));
  await tick();
  await submit(current, 'Task');
  await until(() => store.getState().runStatus === 'suspended');
  await until(() => current.frames.join('').includes('请回答上方问题'));
  await new Promise(resolve => setTimeout(resolve, 30));
  await submit(current, 'yes');
  await until(() => requests.length === 2 && store.getState().runStatus === 'running');
  await submit(current, 'Queued task');
  failAnswer();
  await until(() => current.frames.join('').includes('Unable to refresh'));
  await submit(current, 'Manual continuation');
  await until(() => defaultsRequested);
  // Allow React renders/effects to flush while datasource preparation is pending.
  await tick(); await tick();
  assert.equal(requests.length, 2);
  assert.doesNotMatch(transcript(), /Queued task/);
  finishDefaults();
  await until(() => requests.length === 3);
  assert.equal(requests[2]?.messages[0]?.content, 'Manual continuation');
  assert.equal(requests[2]?.answers, undefined);
  await tick();
  assert.equal(requests.length, 3);
  finishManual();
  await until(() => requests.length === 4 && store.getState().runStatus === 'completed');
  assert.equal(requests[3]?.messages[0]?.content, 'Queued task');
});

it('/resume restores HITL and renders all new snapshot replies exactly once', async () => {
  const saved = [
    { id: 'old-user', role: 'user', content: 'SQL' },
    { id: 'old-assistant', role: 'assistant', content: 'Saved analysis' },
  ];
  const sessions = new SessionClient('http://127.0.0.1:8790', async () => ok({
    threadId: 'saved-hitl', title: 'SQL', createdAt: '', updatedAt: '',
    status: 'waiting_for_input', hasCheckpoint: true, notice: null, messages: saved,
    pendingInteractions: [{ type: 'human_feedback', interruptId: 'saved-ask', message: 'Which ID?' }],
  }));
  let request: RunAgentInput | undefined;
  const current = view({ async *runAgent(input) {
    request = input;
    yield { type: 'CUSTOM', name: 'human_feedback', value: [] } as BaseEvent;
    yield { type: 'MESSAGES_SNAPSHOT', messages: [...saved,
      { id: 'new-first', role: 'assistant', content: 'Fresh analysis' },
      { id: 'new-last', role: 'assistant', content: 'Final SQL' },
    ] } as unknown as BaseEvent;
    yield { type: 'RUN_FINISHED', runId: input.runId } as BaseEvent;
  } }, 80, 24, sessions);
  await tick();
  await submit(current, '/resume saved-hitl');
  await until(() => store.getState().runStatus === 'suspended');
  await submit(current, 'user_id');
  await until(() => store.getState().runStatus === 'completed');
  assert.equal(request?.threadId, 'saved-hitl');
  assert.deepEqual(request?.answers, { 'saved-ask': 'user_id' });
  assert.equal(transcript().match(/Saved analysis/g)?.length, 1);
  assert.equal(transcript().match(/Fresh analysis/g)?.length, 1);
  assert.equal(transcript().match(/Final SQL/g)?.length, 1);
});

it('token_usage events surface live, then reconcile the summary with the record', async () => {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => { release = resolve; });
  let seenRunId: string | undefined;
  const sessions = new SessionClient('http://127.0.0.1:8790', async (url) => {
    if (String(url).includes('/traces/')) {
      // Record values deliberately differ from the live estimate; the record
      // echoes the run's own id so the strict store guard accepts it.
      return ok({
        runId: seenRunId ?? 'trace-run', nativeRunId: 'native', threadId: 'ui-test',
        status: 'completed', errorMessage: null, startedAt: null, endedAt: null,
        durationMs: 4100, model: 'record-model',
        usage: { inputTokens: 5000, outputTokens: 200, totalTokens: 5200, reasoningTokens: null, cacheReadTokens: null, modelCalls: 2, modelCallsWithUsage: 2 },
        totals: { modelCalls: 2, modelRounds: 1, toolCalls: 1, toolRounds: 1, subagentRuns: 0 },
        steps: [],
      });
    }
    throw new Error('Unexpected session call');
  });
  const current = view({ async *runAgent(input) {
    seenRunId = input.runId;
    yield { type: 'RUN_STARTED', threadId: input.threadId, runId: input.runId } as BaseEvent;
    yield { type: 'TEXT_MESSAGE_CONTENT', messageId: 'a', delta: 'Working…' } as BaseEvent;
    yield {
      type: 'CUSTOM', name: 'token_usage',
      value: { input_tokens: 1200, output_tokens: 40, total_tokens: 1240, step_number: 1 },
    } as BaseEvent;
    await gate;
    yield { type: 'RUN_FINISHED', threadId: input.threadId, runId: input.runId } as BaseEvent;
  } }, 80, 24, sessions);
  await tick();
  await submit(current, 'Probe tokens');
  await until(() => (store.getState().tokenUsage?.inputTokens ?? 0) === 1200);
  // The running line must render the estimate while the run is in flight.
  await until(() => current.frames.map(stripVTControlCharacters).join('').includes('1.2k tokens'));
  release();
  await until(() => store.getState().runStatus === 'completed');
  const completedFrames = () => current.frames.map(stripVTControlCharacters).join('');
  // The completion line reconciles to the saved record (tokens and duration).
  // The transient live estimate may be replaced within the same tick, so only
  // the reconciled values are asserted.
  await until(() => /Run completed[^\n]*4\.1s · 5\.2k tokens/.test(completedFrames()));
  // /stats shows the session total accumulated from reconciled records.
  await submit(current, '/stats');
  await until(() => current.frames.map(stripVTControlCharacters).join('').includes('Session Total'));
  const statsFrame = current.frames.map(stripVTControlCharacters).at(-1)!;
  assert.match(statsFrame, /Session Total/);
  assert.match(statsFrame, /5,200/);
});

it('/trace keeps its list fetch stable across unrelated store notifications', async () => {
  // Regression: the list/detail callbacks were inline closures, so every App
  // re-render (each store notification during streaming) re-ran the list
  // effect, cancelled the in-flight fetch and started a new one.
  let listCalls = 0;
  const gates: Array<() => void> = [];
  const sessions = new SessionClient('http://127.0.0.1:8790', async (url) => {
    const u = String(url);
    if (u.endsWith('/traces')) {
      listCalls += 1;
      return new Promise<Response>((resolve) => {
        gates.push(() => resolve(ok({
          threadId: 'ui-test',
          runs: [{
            runId: 'run-001', nativeRunId: 'native-001', threadId: 'ui-test',
            status: 'completed', errorMessage: null,
            startedAt: '2026-12-04T03:17:16.388Z', endedAt: '2026-12-04T03:17:17.999Z',
            durationMs: 1612, model: 'test-model',
            usage: { inputTokens: 5960, outputTokens: 20, totalTokens: 5980, reasoningTokens: null, cacheReadTokens: null, modelCalls: 1, modelCallsWithUsage: 1 },
            totals: { modelCalls: 1, modelRounds: 1, toolCalls: 2, toolRounds: 1, subagentRuns: 0 },
          }],
        })));
      });
    }
    if (u.includes('/traces/')) return traceOk(url);
    throw new Error(`Unexpected session call: ${u}`);
  });
  const current = view({ async *runAgent() { throw new Error('Must not call the model'); } }, 80, 24, sessions);
  await tick();
  await submit(current, '/trace');
  await until(() => listCalls >= 1 && current.frames.join('').includes('Loading'));
  // Store notifications re-render App (as streaming updates do), spaced so
  // each one lands in its own commit. None of them may re-fetch the list.
  for (const noise of ['noise-1', 'noise-2']) {
    store.addAssistantMessage(noise, true);
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  await tick(); await tick();
  assert.equal(listCalls, 1, 'unrelated store notifications must not re-fetch the /trace list');
  // The single in-flight response is still accepted once released.
  for (const gate of gates.splice(0)) gate();
  const plainFrames = () => current.frames.map(stripVTControlCharacters).join('');
  await until(() => plainFrames().includes('2 tools / 1 rounds'));
  assert.equal(listCalls, 1, 'the released response renders without a refetch');
});

it('Esc interrupts a running run, merges persisted interrupt results and never duplicates partial text', async () => {
  const requests: RunAgentInput[] = [];
  let streamStarted!: () => void;
  const gate = new Promise<void>((resolve) => { streamStarted = resolve; });
  let cancelled = false;
  let sessionFetches = 0;
  // The checkpoint echoes the submitted user message back under the client's
  // id, so the merge resolves this turn's boundary the way the server does.
  let submittedUserId = '';
  const sessions = new SessionClient('http://127.0.0.1:8790', async (url) => {
    if (String(url).endsWith('/cancel')) return new Response(null, { status: 204 });
    if (String(url).includes('/traces/')) return traceOk(url);
    sessionFetches += 1;
    return ok({
      threadId: 'ui-test', title: 'Task', createdAt: '', updatedAt: '',
      status: 'interrupted', hasCheckpoint: true,
      notice: 'This run was interrupted. Partial results were kept; continue on this conversation.',
      messages: [
        { id: submittedUserId, role: 'user', content: 'Run a long task' },
        // The server persists the interrupted partial under the stream's
        // message id (here 'a'): id-based dedupe recognizes it as this run's
        // streamed message.
        { id: 'a', role: 'assistant', content: 'partial answer streamed' },
        { id: 'srv-tool', role: 'assistant', content: '', toolCalls: [{ id: 'call-1', type: 'function', function: { name: 'run_sql_readonly', arguments: '{}' } }] },
        { id: 'srv-result', role: 'tool', content: '{"rows": 3}', toolCallId: 'call-1' },
      ],
      pendingInteractions: [],
    });
  });
  const current = view({
    cancelRun() { cancelled = true; },
    async *runAgent(input) {
      requests.push(input);
      submittedUserId = input.messages[0]?.id ?? '';
      yield { type: 'RUN_STARTED', threadId: input.threadId, runId: input.runId } as BaseEvent;
      yield { type: 'TEXT_MESSAGE_START', messageId: 'a', role: 'assistant' } as BaseEvent;
      yield { type: 'TEXT_MESSAGE_CONTENT', messageId: 'a', delta: 'partial answer streamed' } as BaseEvent;
      yield { type: 'TOOL_CALL_START', toolCallId: 'call-1', toolCallName: 'run_sql_readonly' } as BaseEvent;
      streamStarted();
      // Stall guard: if the test fails before Esc, the 5ms poll timers would
      // keep the process alive forever (node:test has no default timeout).
      const stallDeadline = Date.now() + 5_000;
      while (!cancelled && Date.now() < stallDeadline) {
        await new Promise((resolve) => setTimeout(resolve, 5));
      }
      if (!cancelled) return;
      throw new Error('The run was cancelled');
    },
  }, 80, 24, sessions);
  await tick();
  await submit(current, 'Run a long task');
  await until(() => store.getState().runStatus === 'running');

  current.stdin.write('\x1b');
  await until(() => summaries().some((summary) => summary.runSummary?.status === 'interrupted'));
  assert.equal(store.getState().runStatus, 'failed');
  // The tool result the server recorded after the last snapshot lands locally;
  // server truth upgrades the cancel-time "cancelled" guess.
  await until(() => store.getState().toolCalls.find((call) => call.id === 'call-1')?.status === 'success');
  assert.equal(sessionFetches, 1, 'the cancel path refetches the checkpoint once');
  // The streamed partial text stays single: the server persisted it under the
  // stream's message id and the merge dedupes it by id.
  assert.equal(transcript().match(/partial answer streamed/g)?.length, 1);
  assert.equal(store.getState().toolCalls.find((call) => call.id === 'call-1')?.result, '{"rows": 3}');
});

it('a server-confirmed cancel merges the final checkpoint after the stream ends, waiting out a settling server', async () => {
  let sessionFetches = 0;
  let stopRequested = false;
  let releaseStream!: () => void;
  const streamGate = new Promise<void>((resolve) => { releaseStream = resolve; });
  let submittedUserId = '';
  const sessions = new SessionClient('http://127.0.0.1:8790', async (url) => {
    if (String(url).endsWith('/cancel')) return new Response(null, { status: 204 });
    if (String(url).includes('/traces/')) return traceOk(url);
    sessionFetches += 1;
    // First GET races the server's own settle (status still running, stale
    // messages); the retry after the bounded wait reads the final state.
    const settling = sessionFetches === 1;
    return ok({
      threadId: 'ui-test', title: 'Task', createdAt: '', updatedAt: '',
      status: settling ? 'running' : 'interrupted', hasCheckpoint: true, notice: null,
      pendingInteractions: [],
      messages: settling ? [
        { id: submittedUserId, role: 'user', content: 'Run a long task' },
      ] : [
        { id: submittedUserId, role: 'user', content: 'Run a long task' },
        { id: 'srv-partial', role: 'assistant', content: 'server partial kept' },
      ],
    });
  });
  const current = view({
    cancelRun() { stopRequested = true; },
    async *runAgent(input) {
      submittedUserId = input.messages[0]?.id ?? '';
      yield { type: 'RUN_STARTED', threadId: input.threadId, runId: input.runId } as BaseEvent;
      yield { type: 'TEXT_MESSAGE_START', messageId: 'a', role: 'assistant' } as BaseEvent;
      yield { type: 'TEXT_MESSAGE_CONTENT', messageId: 'a', delta: 'live partial' } as BaseEvent;
      const stallDeadline = Date.now() + 5_000;
      while (!stopRequested && Date.now() < stallDeadline) {
        await new Promise((resolve) => setTimeout(resolve, 5));
      }
      yield { type: 'RUN_ERROR', runId: input.runId, code: 'CANCELLED', message: 'Run was cancelled' } as BaseEvent;
      // The terminal is on the wire but the SSE stream is still open: the
      // server settles its row and checkpoint at this point.
      await streamGate;
    },
  }, 80, 24, sessions);
  await tick();
  await submit(current, 'Run a long task');
  await until(() => store.getState().runStatus === 'running');

  await submit(current, '/stop');
  await until(() => summaries().some((summary) => summary.runSummary?.status === 'interrupted'));
  // The merge must not fire at terminal-event time: the stream is still open.
  assert.equal(sessionFetches, 0, 'no checkpoint pull before the stream ends');

  releaseStream();
  await until(() => transcript().includes('server partial kept'));
  assert.equal(sessionFetches, 2, 'the merge waited out the settling server and read the final state');
  assert.equal(transcript().match(/live partial/g)?.length, 1);
  assert.equal(transcript().match(/server partial kept/g)?.length, 1);
});

it('a cancelled run surfaces the pending question the stream never delivered', async () => {
  // The server committed an interrupt before the cancel; the TUI never saw
  // the human_feedback event. The post-cancel merge must surface the pending
  // question from the same settled snapshot, or the next plain message 409s.
  let stopRequested = false;
  let releaseStream!: () => void;
  const streamGate = new Promise<void>((resolve) => { releaseStream = resolve; });
  const requests: RunAgentInput[] = [];
  const sessions = new SessionClient('http://127.0.0.1:8790', async (url) => {
    if (String(url).endsWith('/cancel')) return new Response(null, { status: 204 });
    return ok({
      threadId: 'ui-test', title: 'Task', createdAt: '', updatedAt: '',
      status: 'interrupted', hasCheckpoint: true, notice: null,
      pendingInteractions: [{ type: 'human_feedback', interruptId: 'ask-1', message: 'Proceed?' }],
      messages: [
        { id: 'u-1', role: 'user', content: 'Run a long task' },
      ],
    });
  });
  const current = view({
    cancelRun() { stopRequested = true; },
    async *runAgent(input) {
      requests.push(input);
      yield { type: 'RUN_STARTED', threadId: input.threadId, runId: input.runId } as BaseEvent;
      if (requests.length === 1) {
        const stallDeadline = Date.now() + 5_000;
        while (!stopRequested && Date.now() < stallDeadline) {
          await new Promise((resolve) => setTimeout(resolve, 5));
        }
        yield { type: 'RUN_ERROR', runId: input.runId, code: 'CANCELLED', message: 'Run was cancelled' } as BaseEvent;
        await streamGate;
        return;
      }
      yield { type: 'RUN_FINISHED', runId: input.runId } as BaseEvent;
    },
  }, 80, 24, sessions);
  await tick();
  await submit(current, 'Run a long task');
  await until(() => store.getState().runStatus === 'running');
  await submit(current, '/stop');
  await until(() => summaries().some((summary) => summary.runSummary?.status === 'interrupted'));
  releaseStream();
  await until(() => store.getState().messages.some((message) => getMessageTextContent(message).includes('Proceed?')));
  // The surfaced question routes the next submit as an answer, not a plain
  // message that the server would 409.
  await submit(current, 'yes');
  await until(() => requests.length === 2);
  assert.deepEqual(requests[1]?.answers, { 'ask-1': 'yes' });
});

it('an interrupted merge completes a partially streamed message with its missing suffix', async () => {
  // A slow consumer saw only "First" of a message the checkpoint holds as
  // "First second" under the same stream id: the merge must complete the
  // streamed bubble instead of dropping the whole message as a duplicate.
  let stopRequested = false;
  let releaseStream!: () => void;
  const streamGate = new Promise<void>((resolve) => { releaseStream = resolve; });
  let submittedUserId = '';
  const sessions = new SessionClient('http://127.0.0.1:8790', async (url) => {
    if (String(url).endsWith('/cancel')) return new Response(null, { status: 204 });
    return ok({
      threadId: 'ui-test', title: 'Task', createdAt: '', updatedAt: '',
      status: 'interrupted', hasCheckpoint: true, notice: null,
      pendingInteractions: [],
      messages: [
        { id: submittedUserId, role: 'user', content: 'Run a long task' },
        { id: 'a', role: 'assistant', content: 'First second' },
      ],
    });
  });
  const current = view({
    cancelRun() { stopRequested = true; },
    async *runAgent(input) {
      submittedUserId = input.messages[0]?.id ?? '';
      yield { type: 'RUN_STARTED', threadId: input.threadId, runId: input.runId } as BaseEvent;
      yield { type: 'TEXT_MESSAGE_START', messageId: 'a', role: 'assistant' } as BaseEvent;
      yield { type: 'TEXT_MESSAGE_CONTENT', messageId: 'a', delta: 'First' } as BaseEvent;
      const stallDeadline = Date.now() + 5_000;
      while (!stopRequested && Date.now() < stallDeadline) {
        await new Promise((resolve) => setTimeout(resolve, 5));
      }
      yield { type: 'RUN_ERROR', runId: input.runId, code: 'CANCELLED', message: 'Run was cancelled' } as BaseEvent;
      await streamGate;
    },
  }, 80, 24, sessions);
  await tick();
  await submit(current, 'Run a long task');
  await until(() => store.getState().runStatus === 'running');
  await until(() => transcript().includes('First'));

  await submit(current, '/stop');
  await until(() => summaries().some((summary) => summary.runSummary?.status === 'interrupted'));
  releaseStream();
  await until(() => transcript().includes('First second'));
  assert.equal(transcript().match(/First second/g)?.length, 1, 'the suffix completes the one bubble, no duplicate');
});

it('Esc does nothing when no run is active', async () => {
  let runCount = 0;
  const current = view({ async *runAgent(input) {
    runCount += 1;
    yield { type: 'RUN_STARTED', threadId: input.threadId, runId: input.runId } as BaseEvent;
    yield { type: 'RUN_FINISHED', runId: input.runId } as BaseEvent;
  } });
  await tick();
  current.stdin.write('\x1b');
  await tick(); await tick();
  assert.equal(runCount, 0);
  assert.equal(store.getState().runStatus, 'idle');
  assert.equal(summaries().length, 0);
});

it('Esc with an open slash popover closes the menu first; a second Esc interrupts', async () => {
  let cancelled = false;
  const sessions = new SessionClient('http://127.0.0.1:8790', async (url) => {
    if (String(url).endsWith('/cancel')) return new Response(null, { status: 204 });
    return ok({ threadId: 'ui-test', title: 'Task', createdAt: '', updatedAt: '',
      status: 'interrupted', hasCheckpoint: true, notice: null, messages: [], pendingInteractions: [] });
  });
  const current = view({
    cancelRun() { cancelled = true; },
    async *runAgent(input) {
      yield { type: 'RUN_STARTED', threadId: input.threadId, runId: input.runId } as BaseEvent;
      yield { type: 'TEXT_MESSAGE_CONTENT', messageId: 'a', delta: 'working' } as BaseEvent;
      // Stall guard: if the test fails before Esc, the 5ms poll timers would
      // keep the process alive forever (node:test has no default timeout).
      const stallDeadline = Date.now() + 5_000;
      while (!cancelled && Date.now() < stallDeadline) {
        await new Promise((resolve) => setTimeout(resolve, 5));
      }
      if (!cancelled) return;
      throw new Error('The run was cancelled');
    },
  }, 80, 24, sessions);
  await tick();
  await submit(current, 'Run a long task');
  await until(() => store.getState().runStatus === 'running');

  // Opening the command menu keeps Esc for the menu: the run must keep going.
  current.stdin.write('/');
  await until(() => stripVTControlCharacters(current.frames.at(-1) ?? '').includes('Clear chat history'));
  current.stdin.write('\x1b');
  // Ink needs real time to flush the keystroke and re-render; three
  // setImmediate ticks proved too few on slower machines, so poll the frame.
  await until(() =>
    !stripVTControlCharacters(current.frames.at(-1) ?? '').includes('Clear chat history'),
  );
  assert.equal(cancelled, false, 'the menu-owned Esc must not interrupt the run');
  assert.equal(store.getState().runStatus, 'running');

  // With the menu closed, Esc reaches the interrupt control again.
  current.stdin.write('\x1b');
  await until(() => summaries().some((summary) => summary.runSummary?.status === 'interrupted'));
  assert.equal(cancelled, true);
});

it('Esc interrupt returns the queued prompt to the input box instead of dispatching it', async () => {
  const requests: RunAgentInput[] = [];
  let cancelled = false;
  const sessions = new SessionClient('http://127.0.0.1:8790', async (url) => {
    if (String(url).endsWith('/cancel')) return new Response(null, { status: 204 });
    return ok({ threadId: 'ui-test', title: 'Task', createdAt: '', updatedAt: '',
      status: 'interrupted', hasCheckpoint: true, notice: null, messages: [], pendingInteractions: [] });
  });
  const current = view({
    cancelRun() { cancelled = true; },
    async *runAgent(input) {
      requests.push(input);
      yield { type: 'RUN_STARTED', threadId: input.threadId, runId: input.runId } as BaseEvent;
      yield { type: 'TEXT_MESSAGE_CONTENT', messageId: 'a', delta: 'working' } as BaseEvent;
      // Stall guard: if the test fails before Esc, the 5ms poll timers would
      // keep the process alive forever (node:test has no default timeout).
      const stallDeadline = Date.now() + 5_000;
      while (!cancelled && Date.now() < stallDeadline) {
        await new Promise((resolve) => setTimeout(resolve, 5));
      }
      if (!cancelled) return;
      throw new Error('The run was cancelled');
    },
  }, 80, 24, sessions);
  await tick();
  await submit(current, 'First task');
  await until(() => store.getState().runStatus === 'running');
  await submit(current, 'Queued task');
  await tick(); await tick();
  current.stdin.write('\x1b');
  await until(() => summaries().some((summary) => summary.runSummary?.status === 'interrupted'));
  await tick(); await tick(); await tick();
  assert.equal(requests.length, 1, 'the queued prompt must not auto-dispatch after an interrupt');
  const screen = stripVTControlCharacters(current.frames.at(-1) ?? '');
  assert.ok(screen.includes('Queued task'), 'the queued prompt returns to the input box');
});

it('an interrupted merge keeps a fresh short reply that repeats an older turn, without duplicating the partial text', async () => {
  let cancelled = false;
  let secondUserId = '';
  const sessions = new SessionClient('http://127.0.0.1:8790', async (url) => {
    if (String(url).endsWith('/cancel')) return new Response(null, { status: 204 });
    return ok({
      threadId: 'ui-test', title: 'Task', createdAt: '', updatedAt: '',
      status: 'interrupted', hasCheckpoint: true, notice: null,
      messages: [
        { id: 'h-user-1', role: 'user', content: 'First task' },
        // A prior turn whose long answer contains the short reply the next
        // interrupt will persist: content matching against the whole
        // transcript would swallow the fresh "Done.".
        { id: 'h-answer-1', role: 'assistant', content: 'Analysis finished. Done.' },
        { id: secondUserId, role: 'user', content: 'Second task' },
        // The server persists this run's partial under its stream id ('b1').
        { id: 'b1', role: 'assistant', content: 'partial answer two' },
        { id: 'srv-short', role: 'assistant', content: 'Done.' },
      ],
      pendingInteractions: [],
    });
  });
  let runs = 0;
  const current = view({
    cancelRun() { cancelled = true; },
    async *runAgent(input) {
      runs += 1;
      if (runs === 1) {
        yield { type: 'RUN_STARTED', threadId: input.threadId, runId: input.runId } as BaseEvent;
        yield { type: 'TEXT_MESSAGE_START', messageId: 'a1', role: 'assistant' } as BaseEvent;
        yield { type: 'TEXT_MESSAGE_CONTENT', messageId: 'a1', delta: 'Analysis finished. Done.' } as BaseEvent;
        yield { type: 'TEXT_MESSAGE_END', messageId: 'a1' } as BaseEvent;
        yield { type: 'RUN_FINISHED', threadId: input.threadId, runId: input.runId } as BaseEvent;
        return;
      }
      secondUserId = input.messages[0]?.id ?? '';
      yield { type: 'RUN_STARTED', threadId: input.threadId, runId: input.runId } as BaseEvent;
      yield { type: 'TEXT_MESSAGE_START', messageId: 'b1', role: 'assistant' } as BaseEvent;
      yield { type: 'TEXT_MESSAGE_CONTENT', messageId: 'b1', delta: 'partial answer two' } as BaseEvent;
      // Stall guard: if the test fails before Esc, the 5ms poll timers would
      // keep the process alive forever (node:test has no default timeout).
      const stallDeadline = Date.now() + 5_000;
      while (!cancelled && Date.now() < stallDeadline) {
        await new Promise((resolve) => setTimeout(resolve, 5));
      }
      if (!cancelled) return;
      throw new Error('The run was cancelled');
    },
  }, 80, 24, sessions);
  await tick();
  await submit(current, 'First task');
  await until(() => summaries().some((summary) => summary.runSummary?.status === 'completed'));
  await submit(current, 'Second task');
  await until(() => store.getState().runStatus === 'running');

  current.stdin.write('\x1b');
  await until(() => summaries().some((summary) => summary.runSummary?.status === 'interrupted'));
  // "Done." is a substring of the first turn's answer, but it was never
  // streamed this run: it must land in the transcript, not be deduped away.
  assert.equal(transcript().match(/Done\./g)?.length, 2);
  // This run's partial text stays single: content-deduped against the raw
  // delta stream of this run only.
  assert.equal(transcript().match(/partial answer two/g)?.length, 1);
  assert.equal(transcript().match(/Analysis finished\./g)?.length, 1);
});

it('an interrupted checkpoint without the current user boundary replays no history', async () => {
  let cancelled = false;
  const sessions = new SessionClient('http://127.0.0.1:8790', async (url) => {
    if (String(url).endsWith('/cancel')) return new Response(null, { status: 204 });
    return ok({
      threadId: 'ui-test', title: 'Task', createdAt: '', updatedAt: '',
      status: 'interrupted', hasCheckpoint: true, notice: null,
      // No message echoes the submitted user id, so the boundary is missing.
      messages: [
        { id: 'h-user-1', role: 'user', content: 'Old question' },
        { id: 'h-answer-1', role: 'assistant', content: 'Stale answer' },
        { id: 'srv-partial', role: 'assistant', content: 'partial text' },
      ],
      pendingInteractions: [],
    });
  });
  const current = view({
    cancelRun() { cancelled = true; },
    async *runAgent(input) {
      yield { type: 'RUN_STARTED', threadId: input.threadId, runId: input.runId } as BaseEvent;
      yield { type: 'TEXT_MESSAGE_START', messageId: 'a', role: 'assistant' } as BaseEvent;
      yield { type: 'TEXT_MESSAGE_CONTENT', messageId: 'a', delta: 'partial text' } as BaseEvent;
      // Stall guard: if the test fails before Esc, the 5ms poll timers would
      // keep the process alive forever (node:test has no default timeout).
      const stallDeadline = Date.now() + 5_000;
      while (!cancelled && Date.now() < stallDeadline) {
        await new Promise((resolve) => setTimeout(resolve, 5));
      }
      if (!cancelled) return;
      throw new Error('The run was cancelled');
    },
  }, 80, 24, sessions);
  await tick();
  await submit(current, 'New question');
  await until(() => store.getState().runStatus === 'running');

  current.stdin.write('\x1b');
  await until(() => summaries().some((summary) => summary.runSummary?.status === 'interrupted'));
  assert.doesNotMatch(transcript(), /Stale answer/);
  assert.equal(transcript().match(/partial text/g)?.length, 1);
});

it('a slow interrupted-checkpoint refetch never splices into a newer run', async () => {
  const cancelledRuns = new Set<string>();
  let releaseMerge!: () => void;
  const mergeGate = new Promise<void>((resolve) => { releaseMerge = resolve; });
  let mergeFetchResolved = false;
  let firstUserId = '';
  let sessionFetches = 0;
  const sessions = new SessionClient('http://127.0.0.1:8790', async (url) => {
    if (String(url).endsWith('/cancel')) return new Response(null, { status: 204 });
    if (String(url).includes('/traces/')) return traceOk(url);
    sessionFetches += 1;
    if (sessionFetches === 1) {
      // The interrupt refetch stalls until a newer run has taken over.
      await mergeGate;
      mergeFetchResolved = true;
    }
    return ok({
      threadId: 'ui-test', title: 'Task', createdAt: '', updatedAt: '',
      status: 'interrupted', hasCheckpoint: true, notice: null,
      messages: [
        { id: firstUserId, role: 'user', content: 'First task' },
        { id: 'srv-partial', role: 'assistant', content: 'Done.' },
        { id: 'srv-tool', role: 'assistant', content: '', toolCalls: [{ id: 'call-1', type: 'function', function: { name: 'run_sql_readonly', arguments: '{}' } }] },
        { id: 'srv-result', role: 'tool', content: '{"rows": 3}', toolCallId: 'call-1' },
      ],
      pendingInteractions: [],
    });
  });
  let runs = 0;
  const current = view({
    cancelRun(runId) { cancelledRuns.add(runId); },
    async *runAgent(input) {
      runs += 1;
      yield { type: 'RUN_STARTED', threadId: input.threadId, runId: input.runId } as BaseEvent;
      if (runs === 1) {
        firstUserId = input.messages[0]?.id ?? '';
        yield { type: 'TEXT_MESSAGE_START', messageId: 'a1', role: 'assistant' } as BaseEvent;
        yield { type: 'TEXT_MESSAGE_CONTENT', messageId: 'a1', delta: 'first answer streaming' } as BaseEvent;
        yield { type: 'TOOL_CALL_START', toolCallId: 'call-1', toolCallName: 'run_sql_readonly' } as BaseEvent;
        // Stall guard: if the test fails before Esc, the 5ms poll timers would
        // keep the process alive forever (node:test has no default timeout).
        const stallDeadline = Date.now() + 5_000;
        while (!cancelledRuns.has(input.runId) && Date.now() < stallDeadline) {
          await new Promise((resolve) => setTimeout(resolve, 5));
        }
        if (!cancelledRuns.has(input.runId)) return;
        throw new Error('The run was cancelled');
      }
      yield { type: 'TEXT_MESSAGE_CONTENT', messageId: 'a2', delta: 'second answer streaming' } as BaseEvent;
      yield { type: 'TEXT_MESSAGE_END', messageId: 'a2' } as BaseEvent;
      yield { type: 'RUN_FINISHED', threadId: input.threadId, runId: input.runId } as BaseEvent;
    },
  }, 80, 24, sessions);
  await tick();
  await submit(current, 'First task');
  await until(() => store.getState().runStatus === 'running');

  current.stdin.write('\x1b');
  await until(() => summaries().some((summary) => summary.runSummary?.status === 'interrupted'));
  // The user immediately continues: the second run takes over the store
  // while the first run's checkpoint refetch is still in flight.
  await submit(current, 'Second task');
  await until(() => summaries().some((summary) => summary.runSummary?.status === 'completed'));

  releaseMerge();
  await until(() => mergeFetchResolved);
  await tick(); await tick();
  // The stale checkpoint would append "Done." after the second run's answer
  // and rewind checkpointMessageIds to the pre-interrupt snapshot: the
  // currency guard skips the whole merge instead.
  assert.doesNotMatch(transcript(), /Done\./);
  assert.equal(store.getState().runStatus, 'completed');
  assert.equal(sessionFetches, 1, 'only the interrupted run refetches the checkpoint');
});

it('remounting the composer after an interrupt does not pop a newly queued prompt', async () => {
  let released = false;
  const releaseThird = () => { released = true; };
  const sessions = new SessionClient('http://127.0.0.1:8790', async (url) => {
    if (String(url).endsWith('/cancel')) return new Response(null, { status: 204 });
    if (String(url).includes('/outputs')) return ok({ files: [] });
    return ok({
      threadId: 'ui-test', title: 'Task', createdAt: '', updatedAt: '',
      status: 'interrupted', hasCheckpoint: true, notice: null, messages: [],
      pendingInteractions: [],
    });
  });
  let runs = 0;
  const requests: string[] = [];
  const current = view({
    cancelRun() { cancelledNow = true; },
    async *runAgent(input) {
      runs += 1;
      requests.push(typeof input.messages[0]?.content === 'string' ? input.messages[0]?.content : '');
      yield { type: 'RUN_STARTED', threadId: input.threadId, runId: input.runId } as BaseEvent;
      if (runs === 1) {
        yield { type: 'TEXT_MESSAGE_CONTENT', messageId: 'a', delta: 'working' } as BaseEvent;
        // Stall guard: if the test fails before Esc, the 5ms poll timers would
        // keep the process alive forever (node:test has no default timeout).
        const stallDeadline = Date.now() + 5_000;
        while (!cancelledNow && Date.now() < stallDeadline) {
          await new Promise((resolve) => setTimeout(resolve, 5));
        }
        if (!cancelledNow) return;
        throw new Error('The run was cancelled');
      }
      if (runs === 3) {
        // The third run finishes only when the test releases it.
        const stallDeadline = Date.now() + 5_000;
        while (!released && Date.now() < stallDeadline) {
          await new Promise((resolve) => setTimeout(resolve, 5));
        }
      }
      yield { type: 'TEXT_MESSAGE_CONTENT', messageId: 'b', delta: `answer ${runs}` } as BaseEvent;
      yield { type: 'TEXT_MESSAGE_END', messageId: 'b' } as BaseEvent;
      yield { type: 'RUN_FINISHED', threadId: input.threadId, runId: input.runId } as BaseEvent;
    },
  }, 80, 24, sessions);
  let cancelledNow = false;
  await tick();

  // First interrupt fires the restore signal (queued prompt -> input box).
  await submit(current, 'First task');
  await until(() => store.getState().runStatus === 'running');
  await submit(current, 'Queued task');
  await tick(); await tick();
  current.stdin.write('\x1b');
  await until(() => summaries().some((summary) => summary.runSummary?.status === 'interrupted'));
  const screenAfterInterrupt = stripVTControlCharacters(current.frames.at(-1) ?? '');
  assert.ok(screenAfterInterrupt.includes('Queued task'), 'the queued prompt returns to the input box');
  await submit(current, 'Queued task');
  await until(() => runs === 2 && store.getState().runStatus === 'completed');

  // A fresh run collects a new queued prompt, then /outputs unmounts the
  // composer and closing it remounts with the stale restore signal.
  await submit(current, 'Second task');
  await until(() => store.getState().runStatus === 'running');
  await submit(current, 'Third task');
  await tick(); await tick();
  await submit(current, '/outputs');
  await until(() => stripVTControlCharacters(current.frames.at(-1) ?? '').includes('Esc/q close'));
  current.stdin.write('\x1b');
  await until(() => !stripVTControlCharacters(current.frames.at(-1) ?? '').includes('Esc/q close'));
  const screenAfterRemount = stripVTControlCharacters(current.frames.at(-1) ?? '');
  assert.ok(screenAfterRemount.includes('Queued follow-ups'),
    'a remount after the interrupt must keep the prompt in the queue display');

  // The queue contract survives: when the run ends, the queued prompt
  // auto-dispatches instead of sitting in the composer.
  releaseThird();
  await until(() => runs === 3);
  await until(() => requests.includes('Third task'));
  assert.equal(store.getState().messages.at(-1)?.runSummary?.status, 'completed');
});
