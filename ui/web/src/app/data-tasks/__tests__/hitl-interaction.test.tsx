/** @vitest-environment happy-dom */
import React, { act, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { EventType, type AgentSubscriber, type RunAgentInput } from '@ag-ui/client';
import { HitlInteractionHandler, HitlQuestion, HitlRunNotice, useHitlInteraction } from '../components/chat/HitlInteractionHandler';
import { applyHitlSession, blocksNewMessages, getHitlPending, getHitlState, setHitlPending } from '../../../lib/hitl-state';
import { StreamHttpError } from '../../../lib/stream-run';
import { createChatStopHandler } from '../components/chat/chat-stop-handler';
import { QueuedPromptStrip } from '../components/chat/DataTaskChatInput';

const mocks = vi.hoisted(() => ({
  agent: { isRunning: false, subscribe: vi.fn() },
  runAgent: vi.fn(),
  getNativeSession: vi.fn(),
  newSession: vi.fn(),
}));
vi.mock('@copilotkit/react-core/v2/styles.css', () => ({}));
vi.mock('@copilotkit/react-core/v2', () => ({
  useAgent: () => ({ agent: mocks.agent }),
  useCopilotKit: () => ({ copilotkit: { runAgent: mocks.runAgent } }),
}));
vi.mock('../../../lib/config-api/client', () => ({
  configApi: { getNativeSession: mocks.getNativeSession },
}));
vi.mock('../../../i18n/locale-context', async () => {
  const { createTranslator } = await import('../../../i18n/translate');
  return { useT: () => createTranslator('zh-CN') };
});

// Exercise both input methods against one controller and one shared textarea.
function Composer({ initialMessage = '' }: { initialMessage?: string }) {
  const hitl = useHitlInteraction('dataagent', 'thread');
  const [message, setMessage] = useState(initialMessage);
  const text = hitl.current ? hitl.draft : message;
  return <div data-testid="composer">
    <HitlQuestion hitl={hitl} />
    <HitlRunNotice hitl={hitl} onNewSession={mocks.newSession} />
    <form onSubmit={e => { e.preventDefault(); hitl.answer(hitl.draft); }}>
      <textarea aria-label="主输入框" value={text} disabled={hitl.disabled}
        onChange={e => (hitl.current ? hitl.setDraft : setMessage)(e.target.value)} />
      <button type="submit" disabled={hitl.disabled || !text.trim()}>发送</button>
    </form>
  </div>;
}

let root: Root;
let host: HTMLDivElement;
const subscribers = new Set<AgentSubscriber>();
function answerRunParams(
  forwardedProps: Record<string, unknown> = mocks.runAgent.mock.lastCall?.[0].forwardedProps ?? {},
  threadId = 'thread',
  runId = 'answer-run',
) {
  return {
    input: { threadId, runId, messages: [], tools: [], context: [], state: {}, forwardedProps } satisfies RunAgentInput,
    agent: mocks.agent as unknown as Parameters<NonNullable<AgentSubscriber['onRunStartedEvent']>>[0]['agent'],
    messages: [], state: {},
  };
}
async function acceptAnswer(forwardedProps?: Record<string, unknown>) {
  for (const subscriber of subscribers) {
    await subscriber.onRunStartedEvent?.({ ...answerRunParams(forwardedProps),
      event: { type: EventType.RUN_STARTED, threadId: 'thread', runId: 'answer-run' } });
  }
}
const pending = { type: 'human_feedback' as const, interruptId: 'ask', message: 'Which ID?', options: ['user_id'] };
beforeEach(() => {
  vi.stubGlobal('React', React);
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  mocks.agent.isRunning = false;
  subscribers.clear();
  mocks.agent.subscribe.mockImplementation((subscriber: AgentSubscriber) => {
    subscribers.add(subscriber);
    return { unsubscribe: () => { subscribers.delete(subscriber); } };
  });
  mocks.runAgent.mockImplementation(async ({ forwardedProps }) => { await acceptAnswer(forwardedProps); });
  mocks.getNativeSession.mockResolvedValue({ status: 'completed', pendingInteractions: [] });
  setHitlPending('thread', [pending]);
  host = document.createElement('div');
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  setHitlPending('thread', []);
  setHitlPending('other', []);
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = false;
  vi.unstubAllGlobals();
});
async function mount(initialMessage?: string) {
  await act(async () => root.render(<><HitlInteractionHandler agentId="dataagent" threadId="thread" />
    <Composer initialMessage={initialMessage} /></>));
}
async function choose() {
  await act(async () => host.querySelector<HTMLButtonElement>('section button')!.click());
}
async function typeAnswer(value: string) {
  await act(async () => {
    const textarea = host.querySelector('textarea')!;
    Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value')!.set!.call(textarea, value);
    textarea.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

async function submitText() {
  await act(async () => host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })));
}

function button(label: string) {
  const match = [...host.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === label);
  if (!match) throw new Error(`Missing button: ${label}`);
  return match;
}

async function publishPending(pendingItems: unknown[], params = answerRunParams()) {
  for (const subscriber of subscribers) {
    await subscriber.onCustomEvent?.({
      ...params, event: { type: EventType.CUSTOM, name: 'human_feedback', value: pendingItems },
    });
  }
}

async function endRun(status = 'waiting_for_input') {
  for (const subscriber of subscribers) {
    await subscriber.onRunFinishedEvent?.({
      ...answerRunParams(), outcome: 'success',
      event: { type: EventType.RUN_FINISHED, threadId: 'thread', runId: 'answer-run', metadata: { status } },
    });
  }
}

it('disables only send now for queued prompts while waiting for an answer', async () => {
  const prompt = { id: 'queued', text: 'Next task', attachments: [], status: 'queued' as const };
  const send = vi.fn();
  const edit = vi.fn();
  const remove = vi.fn();
  const renderQueue = (onSendNow?: (id: string) => void) => act(async () => {
    root.render(<QueuedPromptStrip prompts={[prompt]} onEdit={edit} onDelete={remove} onSendNow={onSendNow} />);
  });
  const action = (label: string) => host.querySelector<HTMLButtonElement>(`button[aria-label="${label}"]`)!;
  await renderQueue(send);
  expect(action('立即发送排队消息').disabled).toBe(false);
  await renderQueue();
  expect(action('立即发送排队消息').disabled).toBe(true);
  await act(async () => action('编辑排队消息').click());
  await act(async () => action('保存').click());
  expect(edit).toHaveBeenCalledWith(prompt.id, prompt.text);
  await act(async () => action('删除排队消息').click());
  expect(remove).toHaveBeenCalledWith(prompt.id);

  await renderQueue(send);
  await act(async () => action('立即发送排队消息').click());
  expect(send).toHaveBeenCalledWith(prompt.id);
});

it('submits a choice immediately from above the shared input without a second submit', async () => {
  await mount();
  const composer = host.querySelector('[data-testid="composer"]')!;
  expect(composer.querySelector('section')?.textContent).toContain('Which ID?');
  expect(host.querySelectorAll('textarea')).toHaveLength(1);
  expect(composer.querySelector('section textarea')).toBeNull();
  await choose();
  expect(mocks.runAgent).toHaveBeenCalledTimes(1);
  expect(mocks.runAgent).toHaveBeenCalledWith({
    agent: mocks.agent, forwardedProps: { hitlAnswers: { ask: 'user_id' }, hitlSubmissionId: expect.any(String) },
  });
  expect(mocks.getNativeSession).toHaveBeenCalledWith('thread');
  expect(host.querySelector('section')).toBeNull();
});

it('submits a custom answer using the same HITL path as the choices', async () => {
  await mount();
  await typeAnswer('Use account_id instead');
  await submitText();
  expect(mocks.runAgent).toHaveBeenCalledWith({
    agent: mocks.agent, forwardedProps: { hitlAnswers: { ask: 'Use account_id instead' }, hitlSubmissionId: expect.any(String) },
  });
  expect(host.querySelector('textarea')!.value).toBe('');
});

it('holds a failed answer for manual sync without resending it', async () => {
  mocks.runAgent.mockRejectedValue(new Error('Connection lost'));
  mocks.getNativeSession.mockRejectedValue(new Error('Offline'));
  await mount();
  await typeAnswer('custom answer');
  await submitText();
  expect(host.textContent).toContain('暂时无法确认会话的最新状态');
  expect(getHitlPending('thread')).toEqual([pending]);
  expect(host.querySelector('textarea')!.value).toBe('custom answer');
  expect(host.querySelector<HTMLButtonElement>('section button')!.disabled).toBe(true);
  expect(blocksNewMessages('thread')).toBe(true);
  mocks.getNativeSession.mockResolvedValue({ status: 'waiting_for_input', pendingInteractions: [pending] });
  await act(async () => button('重新同步').click());
  expect(host.querySelector<HTMLButtonElement>('section button')!.disabled).toBe(false);
  expect(host.querySelector('textarea')!.value).toBe('custom answer');
  expect(mocks.runAgent).toHaveBeenCalledTimes(1);
});

it('blocks duplicate choices and shared-input submissions until the request settles', async () => {
  let finish!: () => void;
  mocks.runAgent.mockReturnValue(new Promise<void>(resolve => { finish = resolve; }));
  await mount();
  await act(async () => {
    const option = host.querySelector<HTMLButtonElement>('section button')!;
    option.click();
    option.click();
    host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  });
  expect(mocks.runAgent).toHaveBeenCalledTimes(1);
  expect(host.querySelector<HTMLButtonElement>('section button')!.disabled).toBe(true);
  expect(host.querySelector('textarea')!.disabled).toBe(true);
  await act(async () => finish());
});

it('keeps choices disabled while the agent is still running', async () => {
  mocks.agent.isRunning = true;
  await mount();
  await choose();
  expect(mocks.runAgent).not.toHaveBeenCalled();
});

it('closes the answered question on RUN_STARTED without waiting for the resumed stream', async () => {
  let finish!: () => void;
  mocks.runAgent.mockReturnValue(new Promise<void>(resolve => { finish = resolve; }));
  await mount();
  await typeAnswer('user_id');
  await act(async () => host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })));
  expect(host.querySelector('section')).not.toBeNull();
  mocks.agent.isRunning = true;
  await act(async () => acceptAnswer());
  expect(host.querySelector('section')).toBeNull();
  expect(getHitlPending('thread')).toEqual([]);
  expect(host.querySelector('textarea')!.value).toBe('');
  expect(mocks.getNativeSession).not.toHaveBeenCalled();
  await act(async () => finish());
});

it.each(['validation retry', 'next serial question'])('submits parallel questions in one request before the %s', async (followup) => {
  let finish!: () => void;
  mocks.runAgent.mockReturnValue(new Promise<void>(resolve => { finish = resolve; }));
  const other = { ...pending, interruptId: 'second', message: 'Second question' };
  setHitlPending('thread', [pending, other]);
  await mount();
  await choose(); // Remember A and show B.
  expect(mocks.runAgent).not.toHaveBeenCalled();
  expect(host.textContent).toContain('第 2 / 2 题');
  await act(async () => button('上一题').click());
  expect(host.querySelector('textarea')!.value).toBe('user_id');
  await typeAnswer(' account_id ');
  await submitText();
  await typeAnswer('time zone');
  expect(mocks.runAgent).not.toHaveBeenCalled();
  await act(async () => button('提交全部回答').click());
  expect(mocks.runAgent).toHaveBeenCalledTimes(1);
  expect(mocks.runAgent.mock.lastCall![0].forwardedProps.hitlAnswers).toEqual({
    ask: ' account_id ', second: 'time zone',
  });
  mocks.agent.isRunning = true;
  await act(async () => acceptAnswer());
  expect(getHitlPending('thread')).toEqual([]);
  const next = followup === 'validation retry'
    ? { ...other, validationError: 'Please clarify' }
    : { ...other, interruptId: 'third', message: 'Third question' };
  await act(async () => publishPending([next]));
  expect(host.textContent).not.toContain(next.message);
  mocks.agent.isRunning = false;
  await act(async () => endRun());
  if ("validationError" in next) expect(host.textContent).toContain(next.validationError);
  expect(host.textContent).toContain(next.message);
  expect(getHitlPending('thread')).toEqual([next]);
  await act(async () => finish());
  expect(mocks.getNativeSession).not.toHaveBeenCalled();
});

async function mountCopilotInput(onStop?: () => void) {
  const { CopilotChatInput } = await vi.importActual<typeof import('@copilotkit/react-core/v2')>('@copilotkit/react-core/v2');
  function CopilotComposer() {
    const hitl = useHitlInteraction('dataagent', 'thread');
    return <>
      <HitlQuestion hitl={hitl} />
      <CopilotChatInput {...hitl.inputControls} value={hitl.draft} onChange={hitl.setDraft}
        onSubmitMessage={hitl.answer} onStop={onStop}>
        {({ textArea, sendButton }) => <>{textArea}{sendButton}</>}
      </CopilotChatInput>
    </>;
  }
  await act(async () => root.render(<CopilotComposer />));
}

it('keeps the textarea locked but lets CopilotChatInput stop a resumed run', async () => {
  let finish!: () => void;
  mocks.runAgent.mockReturnValue(new Promise<void>(resolve => { finish = resolve; }));
  const onCancelRun = vi.fn();
  const onStopFrontend = vi.fn();
  await mountCopilotInput(createChatStopHandler({ onCancelRun, onStopFrontend }));
  const control = () => host.querySelector<HTMLButtonElement>('[data-testid="copilot-send-button"]')!;
  await choose();
  expect(control().disabled).toBe(true);
  mocks.agent.isRunning = true;
  await act(async () => acceptAnswer());
  expect(getHitlState('thread').phase).toBe('resuming');
  expect(host.querySelector('textarea')!.disabled).toBe(true);
  expect(control().disabled).toBe(false);
  await act(async () => control().click());
  expect(onCancelRun).toHaveBeenCalledOnce();
  expect(onStopFrontend).toHaveBeenCalledOnce();
  expect(mocks.runAgent).toHaveBeenCalledOnce();
  await act(async () => finish());
});

it.each(['Enter', 'button'])('preserves both free-text answers when CopilotChatInput saves via %s', async (via) => {
  setHitlPending('thread', [
    { type: 'human_feedback', interruptId: 'first', message: '哪个地区？' },
    { type: 'human_feedback', interruptId: 'second', message: '哪个季度？' },
  ]);
  await mountCopilotInput();
  const textarea = () => host.querySelector('textarea')!;
  const save = () => act(async () => {
    if (via === 'Enter') {
      textarea().dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
    } else {
      host.querySelector<HTMLButtonElement>('button[aria-label="保存本题回答"]')!.click();
    }
  });
  await typeAnswer('上海');
  await save();
  expect(host.textContent).toContain('哪个季度？');
  expect(textarea().value).toBe('');
  await act(async () => button('上一题').click());
  expect(textarea().value).toBe('上海');
  await save();
  await typeAnswer('第二季度');
  await save();
  expect(textarea().value).toBe('第二季度');
  expect(button('提交全部回答').disabled).toBe(false);
  await typeAnswer('');
  expect(button('提交全部回答').disabled).toBe(true);
  await typeAnswer('第三季度');
  expect(mocks.runAgent).not.toHaveBeenCalled();
  await act(async () => button('提交全部回答').click());
  expect(mocks.runAgent).toHaveBeenCalledOnce();
  expect(mocks.runAgent.mock.lastCall![0].forwardedProps.hitlAnswers).toEqual({
    first: '上海', second: '第三季度',
  });
});

it('ignores the second click across questions and disables blank options', async () => {
  setHitlPending('thread', [
    { ...pending, message: '确认更新订单？', options: ['同意', '  '] },
    { ...pending, interruptId: 'second', message: '确认更新客户？', options: ['同意'] },
  ]);
  await mount();
  expect(button('  ').disabled).toBe(true);
  const click = (detail: number) => act(async () => {
    button('同意').dispatchEvent(new MouseEvent('click', { bubbles: true, detail }));
  });
  await click(1);
  await click(2);
  expect(host.textContent).toContain('确认更新客户？');
  expect(host.querySelector('textarea')!.value).toBe('');
  expect(button('提交全部回答').disabled).toBe(true);
  expect(mocks.runAgent).not.toHaveBeenCalled();
  await click(1);
  expect(button('提交全部回答').disabled).toBe(false);
});

it.each([
  ['HITL_POLICY_INCOMPATIBLE', '确认规则已更新'],
  ['HITL_CHECKPOINT_INCOMPATIBLE', '旧版人工确认流程'],
])('handles HTTP 409 with %s before RUN_STARTED', async (code, notice) => {
  mocks.runAgent.mockImplementation(async () => {
    for (const subscriber of subscribers) {
      await subscriber.onRunFailed?.({ ...answerRunParams(), error: new StreamHttpError(409,
        JSON.stringify({ error: { code, message: 'Cannot resume' } })) });
    }
  });
  mocks.getNativeSession.mockRejectedValue(new Error('Offline'));
  await mount();
  await choose();
  expect(getHitlPending('thread')).toEqual([]);
  expect(blocksNewMessages('thread')).toBe(true);
  expect(host.querySelector('[role="alert"]')?.textContent).toContain(notice);
  expect(mocks.getNativeSession).not.toHaveBeenCalled();
  await act(async () => button('开始新会话').click());
  expect(mocks.newSession).toHaveBeenCalledOnce();
});

function failNextCheckpointResume() {
  mocks.runAgent.mockImplementationOnce(async () => {
    await acceptAnswer();
    for (const subscriber of subscribers) {
      await subscriber.onRunErrorEvent?.({
        ...answerRunParams(),
        event: { type: EventType.RUN_ERROR, code: 'HITL_CHECKPOINT_INCOMPATIBLE', message: 'Old checkpoint' },
      });
    }
  });
}

it('blocks the same failed batch in memory when storage is full and accepts a new batch', async () => {
  const setItem = vi.fn(() => { throw new DOMException('Storage full', 'QuotaExceededError'); });
  vi.stubGlobal('sessionStorage', { setItem, getItem: () => null, removeItem: vi.fn() });
  failNextCheckpointResume();
  await mount();
  await choose();
  expect(setItem).toHaveBeenCalledOnce();
  const sync = (interruptId: string) => act(async () => {
    applyHitlSession('thread', {
      status: 'error', pendingInteractions: [{ ...pending, interruptId }],
    }, getHitlState('thread').revision);
  });
  await sync(pending.interruptId);
  expect(host.textContent).toContain('旧版人工确认流程');
  expect(host.querySelector('section')).toBeNull();
  expect(host.querySelector('textarea')!.disabled).toBe(true);
  expect(mocks.runAgent).toHaveBeenCalledOnce();

  await sync('new-question');
  expect(getHitlState('thread').resumeError).toBeUndefined();
  expect(button('user_id').disabled).toBe(false);
  await choose();
  expect(mocks.runAgent).toHaveBeenCalledTimes(2);
  expect(mocks.runAgent.mock.lastCall![0].forwardedProps.hitlAnswers).toEqual({ 'new-question': 'user_id' });
});

it('keeps a failed checkpoint blocked across reload only for the same interrupted batch', async () => {
  const second = { ...pending, interruptId: 'second', message: 'Second question' };
  setHitlPending('thread', [pending, second]);
  failNextCheckpointResume();
  await mount();
  await choose();
  await typeAnswer('private answer');
  await act(async () => button('提交全部回答').click());
  expect(mocks.getNativeSession).not.toHaveBeenCalled();
  expect(host.querySelector('section')).toBeNull();
  expect(host.querySelector('textarea')!.disabled).toBe(true);
  expect(host.textContent).toContain('旧版人工确认流程');
  expect(getHitlState('thread').drafts.size).toBe(0);
  expect(JSON.stringify(sessionStorage)).not.toContain('private answer');

  // Reload the store without the in-memory error. Native GET has no run ID.
  vi.resetModules();
  const restored = await import('../../../lib/hitl-state');
  const session = { status: 'error' as const, pendingInteractions: [second, pending] };
  restored.applyHitlSession('thread', session, 0);
  expect(restored.getHitlState('thread').resumeError?.code).toBe('HITL_CHECKPOINT_INCOMPATIBLE');
  expect(restored.getHitlPending('thread')).toEqual([]);
  restored.applyHitlSession('other', session, 0);
  expect(restored.getHitlPending('other')).toEqual([second, pending]);
  restored.applyHitlSession('thread', { status: 'error', pendingInteractions: [pending] },
    restored.getHitlState('thread').revision);
  expect(restored.getHitlPending('thread')).toEqual([pending]);
  expect(restored.getHitlState('thread').resumeError).toBeUndefined();
});

it('does not acknowledge a different run or clear the unrelated message draft', async () => {
  let finish!: () => void;
  mocks.runAgent.mockReturnValue(new Promise<void>(resolve => { finish = resolve; }));
  await mount('next question');
  await choose();
  await act(async () => acceptAnswer({ hitlAnswers: { other: 'user_id' } }));
  expect(getHitlPending('thread')).toEqual([pending]);
  await act(async () => acceptAnswer());
  expect(host.querySelector('textarea')!.disabled).toBe(true);
  await act(async () => finish());
  expect(host.querySelector('textarea')!.value).toBe('next question');
});

it('opens new serial questions from the latest terminal snapshot without mixing threads', async () => {
  setHitlPending('other', [{ ...pending, interruptId: 'other' }]);
  await mount();
  await act(async () => {
    await acceptAnswer();
    await publishPending([{ ...pending, interruptId: 'unrelated' }], answerRunParams({}, 'other'));
    await publishPending([{ ...pending, interruptId: 'next' }]);
    await endRun();
  });
  expect(getHitlPending('thread')[0]?.interruptId).toBe('next');
  expect(getHitlPending('other')[0]?.interruptId).toBe('other');
  await choose();
  expect(mocks.runAgent).toHaveBeenCalledWith({
    agent: mocks.agent, forwardedProps: { hitlAnswers: { next: 'user_id' }, hitlSubmissionId: expect.any(String) },
  });
});

it.each([
  ['HITL_POLICY_INCOMPATIBLE', '确认规则已更新'],
  ['HITL_CHECKPOINT_INCOMPATIBLE', '旧版人工确认流程'],
] as const)('locks a restored %s session and ignores an older GET snapshot', async (code, notice) => {
  const revision = getHitlState('thread').revision;
  await mount();
  await act(async () => {
    applyHitlSession('thread', {
      status: 'interrupted', pendingInteractions: [],
      resumeError: { code, message: 'Cannot resume' },
    }, revision);
    applyHitlSession('thread', { status: 'waiting_for_input', pendingInteractions: [pending] }, revision);
  });
  expect(host.querySelector('section')).toBeNull();
  expect(host.querySelector('textarea')!.disabled).toBe(true);
  expect(host.textContent).toContain(notice);
});

it('locks an invalid restored batch and recovers only after a valid sync', async () => {
  const revision = getHitlState('thread').revision;
  applyHitlSession('thread', { status: 'waiting_for_input', pendingInteractions: [pending, pending] }, revision);
  await mount();
  expect(getHitlState('thread').phase).toBe('unsynced');
  await choose();
  expect(mocks.runAgent).not.toHaveBeenCalled();
  mocks.getNativeSession.mockResolvedValue({ status: 'waiting_for_input', pendingInteractions: [pending] });
  await act(async () => button('重新同步').click());
  expect(getHitlState('thread').phase).toBe('ready');
  expect(button('user_id').disabled).toBe(false);
});

it('does not publish a partial or stale SSE batch after a malformed snapshot', async () => {
  setHitlPending('thread', []);
  await mount();
  await act(async () => {
    await acceptAnswer();
    await publishPending([pending]);
    await publishPending([pending, { ...pending, interruptId: 'b', options: [42] }]);
    await endRun();
  });
  expect(getHitlPending('thread')).toEqual([]);
  expect(getHitlState('thread').phase).toBe('unsynced');
  expect(host.querySelector('textarea')!.disabled).toBe(true);
});

it('switches all choices together on resize and remeasures when changing questions', async () => {
  let resize!: () => void;
  const disconnect = vi.fn();
  vi.stubGlobal('ResizeObserver', class {
    constructor(callback: () => void) { resize = callback; }
    observe() {}
    disconnect = disconnect;
  });
  setHitlPending('thread', [
    { ...pending, options: ['first', 'second', 'last'] },
    { ...pending, interruptId: 'other', options: ['two\nlines', 'short'] },
  ]);
  await mount();
  const group = button('first').parentElement!;
  let width = 200;
  Object.defineProperties(group, {
    clientWidth: { get: () => width },
    scrollWidth: { get: () => group.hasAttribute('data-stacked') ? width : 300 },
  });
  resize();
  expect(group.hasAttribute('data-stacked')).toBe(true);
  width = 300;
  resize();
  expect(group.hasAttribute('data-stacked')).toBe(false);
  await choose();
  expect(group.hasAttribute('data-stacked')).toBe(true);
  expect(disconnect).toHaveBeenCalled();
  await act(async () => button('上一题').click());
  expect(group.hasAttribute('data-stacked')).toBe(false);
});
