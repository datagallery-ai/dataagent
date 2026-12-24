/** @vitest-environment happy-dom */
import React, { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  LiveRunEventSubscriber,
  LiveRunProvider,
  useLiveRun,
} from "../use-data-gallery-run";
import { blocksNewMessages, getHitlPending, setHitlPending } from "../../../lib/hitl-state";
import { SessionConversationRestore } from "../components/chat/SessionConversationRestore";
import { resolveQueuedSubmitMode } from "../components/chat/queued-chat-runs";

const mocks = vi.hoisted(() => ({
  agent: {
    state: {} as Record<string, unknown>,
    messages: [] as { id: string; role: string; content: string }[],
    setMessages: vi.fn(),
    subscribe: vi.fn(),
  },
  getNativeSession: vi.fn(),
}));
vi.mock("../../../lib/config-api/client", () => ({
  configApi: { getNativeSession: mocks.getNativeSession },
}));
vi.mock("../../../lib/config-api/capabilities", () => ({
  getRuntimeCapabilities: () => ({ conversationMemory: true }),
}));
vi.mock("@copilotkit/react-core/v2", () => ({
  useAgent: () => ({ agent: mocks.agent }),
  useCopilotChatConfiguration: () => ({ threadId: "thread" }),
  UseAgentUpdate: {},
}));
vi.mock("../components/chat/collaboration-responses", () => ({
  getCollaborationResponsesForThread: () => [],
}));

let root: Root;
let host: HTMLDivElement;
const pending = [{ type: "human_feedback" as const, interruptId: "ask", message: "Continue?" }];

function Snapshot() {
  const { liveRun, runningThreadIds } = useLiveRun("thread");
  return createElement("output", null, JSON.stringify({
    status: liveRun.runStatus,
    waitingForInput: liveRun.waitingForInput,
    active: runningThreadIds.has("thread"),
    tools: liveRun.toolCalls.map(({ name, status }) => ({ name, status })),
  }));
}
function render(isActive?: boolean) {
  root.render(createElement(LiveRunProvider, null,
    createElement(LiveRunEventSubscriber, { agentId: "dataagent", threadId: "thread" }),
    createElement(Snapshot),
    isActive !== undefined && createElement(SessionConversationRestore, {
      agentId: "dataagent", capabilitiesReady: true, isActive,
    }),
  ));
}
function snapshot() {
  return JSON.parse(host.querySelector("output")!.textContent!);
}
async function emit(event: Record<string, unknown>) {
  const subscriber = mocks.agent.subscribe.mock.calls.at(-1)![0];
  await act(async () => subscriber.onEvent({ event }));
}

beforeEach(async () => {
  vi.stubGlobal("React", React);
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  mocks.agent.state = {};
  mocks.agent.messages = [];
  mocks.agent.setMessages.mockImplementation(messages => { mocks.agent.messages = messages; });
  mocks.agent.subscribe.mockReturnValue({ unsubscribe: vi.fn() });
  setHitlPending("thread", []);
  window.sessionStorage.clear();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  await act(async () => render());
});
afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  setHitlPending("thread", []);
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = false;
  vi.unstubAllGlobals();
});

it.each([
  ["request_human_feedback", false],
  ["execute", false],
  ["read_ir", true],
] as const)("preserves native waiting state with %s through event and state reconciliation", async (name, completed) => {
  await emit({ type: "RUN_STARTED", runId: "run-1" });
  await emit({ type: "TOOL_CALL_START", toolCallId: "tool-1", toolCallName: name });
  await emit({ type: "TOOL_CALL_END", toolCallId: "tool-1" });
  if (completed) {
    await emit({ type: "TOOL_CALL_RESULT", toolCallId: "tool-1", content: "done" });
  }
  // Run status can reach the subscriber before the question list is committed.
  await emit({ type: "RUN_FINISHED", metadata: { status: "waiting_for_input" } });
  const expected = {
    status: "suspended", waitingForInput: true, active: true,
    tools: [{ name, status: completed ? "success" : "running" }],
  };
  expect(snapshot()).toEqual(expected);

  await emit({ type: "STATE_SNAPSHOT", snapshot: {} });
  expect(snapshot()).toEqual(expected);
  setHitlPending("thread", pending);
  mocks.agent.state = { restored: true };
  await act(async () => render());
  expect(snapshot()).toEqual(expected);

  await emit({ type: "RUN_STARTED", runId: "answer-1" });
  expect(snapshot().status).toBe("running");
  setHitlPending("thread", []);
  await emit({ type: "RUN_FINISHED", metadata: { status: "completed" } });
  expect(snapshot().status).toBe("completed");
});

it("dispatches the next message when another window completed the suspended session", async () => {
  const messages = [{ id: "user", role: "user", content: "Run the query" }];
  mocks.getNativeSession.mockResolvedValueOnce({
    status: "waiting_for_input", pendingInteractions: pending, messages,
  });
  await emit({ type: "RUN_STARTED", runId: "run-1" });
  await emit({ type: "TOOL_CALL_START", toolCallId: "tool-1", toolCallName: "execute" });
  await emit({ type: "RUN_FINISHED", metadata: { status: "waiting_for_input" } });
  await act(async () => render(false));
  expect(getHitlPending("thread")).toEqual(pending);
  expect(snapshot()).toMatchObject({ status: "suspended", waitingForInput: true, active: true });
  expect(mocks.agent.messages).toEqual(messages);

  mocks.agent.setMessages.mockClear();
  mocks.getNativeSession.mockResolvedValueOnce({
    status: "completed", pendingInteractions: [],
    messages: [...messages, { id: "answer", role: "assistant", content: "Done" }],
  });
  await act(async () => render(true));
  expect(mocks.agent.setMessages).not.toHaveBeenCalled();
  expect(blocksNewMessages("thread")).toBe(false);
  const run = snapshot();
  expect(run.status).toBe("completed");
  expect(run.waitingForInput).toBeUndefined();
  expect(run.active).toBe(false);
  expect(run.tools).toEqual([{ name: "execute", status: "success" }]);
  expect(resolveQueuedSubmitMode({
    agentIsRunning: false,
    liveRunStatus: run.status,
    hasPendingInteraction: getHitlPending("thread").length > 0,
  })).toBe("dispatch");
});

it("keeps the run paused when the completed snapshot still lists a pending question", async () => {
  await emit({ type: "RUN_STARTED", runId: "run-1" });
  await emit({ type: "RUN_FINISHED", metadata: { status: "waiting_for_input" } });
  setHitlPending("thread", pending);
  mocks.getNativeSession.mockResolvedValueOnce({
    status: "completed", pendingInteractions: pending, messages: [],
  });
  await act(async () => render(true));
  expect(blocksNewMessages("thread")).toBe(true);
  expect(snapshot()).toMatchObject({ status: "suspended", waitingForInput: true, active: true });
});

it("does not use another thread's pending interactions to suspend a completed run", async () => {
  setHitlPending("other", [{ type: "human_feedback", interruptId: "other-ask", message: "Continue?" }]);
  try {
    await emit({ type: "RUN_STARTED", runId: "run-1" });
    await emit({ type: "RUN_FINISHED", metadata: { status: "completed" } });
    expect(snapshot().status).toBe("completed");
  } finally {
    setHitlPending("other", []);
  }
});
