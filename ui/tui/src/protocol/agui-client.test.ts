import assert from "node:assert/strict";
import { describe, it } from "node:test";
import type { AgentEvent } from "./agui-events.js";
import { AguiClient } from "./agui-client.js";
import type { RunAgentInput } from "./types.js";

const input: RunAgentInput = {
  threadId: "thread", runId: "run", messages: [
    { id: "old", role: "user", content: "old" },
    { id: "answer", role: "assistant", content: "old answer" },
    { id: "new", role: "user", content: "中文输入" },
  ], state: { injected: true }, context: [{ description: "ignored", value: "ignored" }],
};
const started = { type: "RUN_STARTED", threadId: "thread", runId: "run" };
const finished = { type: "RUN_FINISHED", threadId: "thread", runId: "run" };

it('preserves native subagent identity and lifecycle through chunked SSE', async () => {
  const events = [started,
    { type: 'SUBAGENT_STARTED', subagentRunId: 'child', name: 'nl2sql', parentToolCallId: 'task' },
    { type: 'STEP_STARTED', subagentRunId: 'child', stepName: 'generator' },
    { type: 'STEP_FINISHED', subagentRunId: 'child', stepName: 'generator' },
    { type: 'SUBAGENT_STARTED', subagentRunId: 'nested', name: '校验', parentSubagentRunId: 'child' },
    { type: 'SUBAGENT_ERROR', subagentRunId: 'nested', message: 'Query failed', code: 'QueryError' },
    { type: 'SUBAGENT_FINISHED', subagentRunId: 'child', outcome: { type: 'success' } }, finished,
  ];
  const client = new AguiClient('http://127.0.0.1/stream', async () => stream(events, true));
  const seen: AgentEvent[] = [];
  for await (const event of client.runAgent(input)) seen.push(event);
  assert.deepEqual(seen, events);
});

it('rejects malformed native lifecycle instead of silently losing progress', async () => {
  const client = new AguiClient('http://127.0.0.1/stream', async () => stream([
    started, { type: 'SUBAGENT_STARTED', name: 'nl2sql' }, finished,
  ]));
  const seen: AgentEvent[] = [];
  await assert.rejects(async () => {
    for await (const event of client.runAgent(input)) seen.push(event);
  }, { code: 'STREAM_ERROR' });
  assert.deepEqual(seen, [started]);
});

function stream(events: object[], byteByByte = false) {
  const bytes = new TextEncoder().encode(events.map((event) => `data: ${JSON.stringify(event)}\r\n\r\n`).join(""));
  return new Response(new ReadableStream({
    start(controller) {
      if (byteByByte) for (const byte of bytes) controller.enqueue(Uint8Array.of(byte));
      else controller.enqueue(bytes);
      controller.close();
    },
  }), { headers: { "content-type": "text/event-stream" } });
}

describe("Direct AG-UI transport", () => {
  it("sends HITL answers without requiring or replaying a user message", async () => {
    let payload: unknown;
    const client = new AguiClient("http://127.0.0.1/api/v1/runs", async (_url, init) => {
      payload = JSON.parse(String(init?.body));
      return stream([started, finished]);
    });
    for await (const _event of client.runAgent({ ...input, messages: [], answers: { ask: 'user_id' } })) { /* drain */ }
    assert.deepEqual(payload, { threadId: 'thread', runId: 'run', messages: [], answers: { ask: 'user_id' }, tools: [], context: [], state: {}, forwardedProps: {} });
  });
  it("sends only the newest user message and handles split UTF-8 / CRLF", async () => {
    let payload: unknown;
    const client = new AguiClient("http://127.0.0.1:8787/api/v1/runs", async (_url, init) => {
      payload = JSON.parse(String(init?.body));
      return stream([started,
        { type: "TEXT_MESSAGE_START", messageId: "a", role: "assistant" },
        { type: "TEXT_MESSAGE_CONTENT", messageId: "a", delta: "你好" },
        { type: "TEXT_MESSAGE_END", messageId: "a" }, finished], true);
    });
    const events = [];
    for await (const event of client.runAgent(input)) events.push(event);
    assert.deepEqual(payload, { threadId: "thread", runId: "run", messages: [input.messages[2]], tools: [], context: [], state: {}, forwardedProps: {} });
    assert.equal(events[2]?.type, "TEXT_MESSAGE_CONTENT");
    assert.equal(events.at(-1)?.type, "RUN_FINISHED");
  });

  it("does not retry incomplete streams and preserves yielded text", async () => {
    let requests = 0;
    const client = new AguiClient("http://127.0.0.1:8787/api/v1/runs", async () => {
      requests++;
      return stream([started, { type: "TEXT_MESSAGE_CONTENT", messageId: "a", delta: "partial" }]);
    });
    const seen = [];
    await assert.rejects(async () => {
      for await (const event of client.runAgent(input)) seen.push(event);
    }, /INCOMPLETE_STREAM/);
    assert.equal(requests, 1);
    assert.equal(seen.length, 2);
  });

  it("waits past the old client deadline and forwards the Server's timeout", async (t) => {
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const timeout = { type: "RUN_ERROR", code: "TIMEOUT", message: "Server run timed out" };
    const encoder = new TextEncoder();
    let signal: AbortSignal | null | undefined;
    let endRun!: () => void;
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(encoder.encode(`data: ${JSON.stringify(started)}\n\n`));
        endRun = () => {
          controller.enqueue(encoder.encode(`data: ${JSON.stringify(timeout)}\n\n`));
          controller.close();
        };
      },
    });
    const client = new AguiClient("http://127.0.0.1:8787/api/v1/runs", async (_url, options) => {
      signal = options?.signal;
      return new Response(body, { headers: { "content-type": "text/event-stream" } });
    });
    const run = client.runAgent(input);
    try {
      assert.deepEqual((await run.next()).value, started);
      t.mock.timers.tick(191_000);
      assert.equal(signal?.aborted, false);
      endRun();
      assert.deepEqual((await run.next()).value, timeout);
      assert.equal((await run.next()).done, true);
    } finally {
      await run.return(undefined);
    }
  });

  it("rejects duplicate terminal events before reporting success", async () => {
    const client = new AguiClient("http://127.0.0.1:8787/api/v1/runs", async () => stream([started, finished, finished]));
    const events: AgentEvent[] = [];
    await assert.rejects(async () => {
      for await (const event of client.runAgent(input)) events.push(event);
    }, /after the terminal/);
    assert.deepEqual(events.map((event) => event.type), ["RUN_STARTED"]);
  });
});

it('retains identical Chinese deltas through byte-by-byte UTF-8 transport', async () => {
  let requests = 0;
  const client = new AguiClient('http://127.0.0.1/stream', async () => {
    requests++;
    return stream([started,
      { type: 'TEXT_MESSAGE_CONTENT', messageId: 'a', delta: '哈哈' },
      { type: 'TEXT_MESSAGE_CONTENT', messageId: 'a', delta: '哈哈' }, finished], true);
  });
  const events = [];
  for await (const event of client.runAgent(input)) events.push(event);
  assert.equal(events.filter((event) => event.type === 'TEXT_MESSAGE_CONTENT').map((event) => event.delta).join(''), '哈哈哈哈');
  assert.equal(requests, 1);
});

for (const [name, data, code] of [
  ['invalid JSON', 'data: {bad}\n\n', 'STREAM_ERROR'],
  ['partial trailing frame', `data: ${JSON.stringify(finished)}\n\ndata: {`, 'INCOMPLETE_STREAM'],
  ['event after terminal', `data: ${JSON.stringify(finished)}\n\ndata: ${JSON.stringify(started)}\n\n`, 'STREAM_ERROR'],
] as const) it(`rejects ${name} without yielding success`, async () => {
  let attempts = 0;
  const client = new AguiClient('http://127.0.0.1/stream', async () => {
    attempts++;
    return new Response(data, { headers: { 'content-type': 'text/event-stream' } });
  });
  const events = [];
  await assert.rejects(async () => { for await (const event of client.runAgent(input)) events.push(event); }, { code });
  assert.equal(events.length, 0);
  assert.equal(attempts, 1);
});

for (const status of [401, 403, 409, 422]) it(`preserves HTTP ${status} without retry`, async () => {
  let attempts = 0;
  const client = new AguiClient('http://127.0.0.1/stream', async () => {
    attempts++;
    return Response.json({ success: false, error: { code: 'CONFLICT', message: 'Rejected run' } }, { status });
  });
  await assert.rejects(async () => { for await (const _event of client.runAgent(input)) {} }, {
    code: 'HTTP_ERROR', statusCode: status, message: 'Rejected run',
  });
  assert.equal(attempts, 1);
});

it('cleans and releases the reader on dispose', async () => {
  let signal: AbortSignal | undefined;
  let body: ReadableStream<Uint8Array> | undefined;
  let readStarted!: () => void;
  const reading = new Promise<void>((resolve) => { readStarted = resolve; });
  const client = new AguiClient('http://127.0.0.1/stream', async (_url, options) => {
    signal = options?.signal ?? undefined;
    body = new ReadableStream({ start(controller) {
      signal?.addEventListener('abort', () => controller.error(new DOMException('Aborted', 'AbortError')));
      readStarted();
    } });
    return new Response(body, { headers: { 'content-type': 'text/event-stream' } });
  });
  const consuming = (async () => { for await (const _event of client.runAgent(input)) {} })();
  await reading;
  client.dispose();
  await assert.rejects(consuming, { code: 'CANCELLED' });
  assert.equal(signal?.aborted, true);
  assert.equal(body?.locked, false);
});

it('cancelRun aborts only the named run', async () => {
  const signals = new Map<string, AbortSignal>();
  let opened!: () => void;
  let pending = 2;
  const bothOpen = new Promise<void>((resolve) => { opened = resolve; });
  const client = new AguiClient('http://127.0.0.1/stream', async (_url, options) => {
    const runId = (JSON.parse(String(options?.body)) as { runId: string }).runId;
    const signal = options?.signal;
    if (signal) signals.set(runId, signal);
    const body = new ReadableStream({ start(controller) {
      signal?.addEventListener('abort', () => controller.error(new DOMException('Aborted', 'AbortError')));
      pending -= 1;
      if (pending === 0) opened();
    } });
    return new Response(body, { headers: { 'content-type': 'text/event-stream' } });
  });
  const consume = (runId: string) => (async () => {
    for await (const _event of client.runAgent({ ...input, runId })) { /* hold the stream open */ }
  })();
  const first = consume('run-a');
  const second = consume('run-b');
  await bothOpen;
  client.cancelRun('run-a');
  await assert.rejects(first, { code: 'CANCELLED' });
  assert.equal(signals.get('run-b')?.aborted, false);
  client.dispose();
  await assert.rejects(second, { code: 'CANCELLED' });
});

it('cancels and releases the reader when its consumer stops early', async () => {
  let cancelled = false;
  const body = new ReadableStream<Uint8Array>({
    start(controller) { controller.enqueue(new TextEncoder().encode(`data: ${JSON.stringify(started)}\n\n`)); },
    cancel() { cancelled = true; },
  });
  const client = new AguiClient('http://127.0.0.1/stream', async () => new Response(body, {
    headers: { 'content-type': 'text/event-stream' },
  }));
  for await (const _event of client.runAgent(input)) break;
  assert.equal(cancelled, true);
  assert.equal(body.locked, false);
});
