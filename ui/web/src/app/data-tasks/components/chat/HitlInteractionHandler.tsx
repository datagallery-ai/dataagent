"use client";

import { useAgent, useCopilotKit } from "@copilotkit/react-core/v2";
import { useEffect, useLayoutEffect, useRef, useSyncExternalStore } from "react";
import { useT } from "../../../../i18n/locale-context";
import { configApi } from "../../../../lib/config-api/client";
import type { HitlResumeError, PendingInteraction } from "../../../../lib/config-api/types";
import {
  acknowledgeHitlAnswers,
  applyHitlSession,
  getHitlState,
  invalidateHitlReads,
  isHitlResumeCode,
  parseHitlPending,
  selectHitlQuestion,
  setHitlBlocked,
  setHitlDraft,
  setHitlPending,
  setHitlPhase,
  subscribeHitl,
} from "../../../../lib/hitl-state";
import { StreamHttpError } from "../../../../lib/stream-run";
import { createClientId } from "../../data-task-state";

function resumeError(error: unknown): HitlResumeError | undefined {
  if (error instanceof StreamHttpError && error.status === 409 && isHitlResumeCode(error.code)) {
    return { code: error.code, message: error.message };
  }
}

async function syncHitl(threadId: string, error?: string) {
  const { phase, revision } = getHitlState(threadId);
  if (phase === "syncing") return;
  setHitlPhase(threadId, "syncing", error);
  try {
    applyHitlSession(threadId, await configApi.getNativeSession(threadId), revision, error);
  } catch {
    if (getHitlState(threadId).revision === revision) setHitlPhase(threadId, "unsynced", error);
  }
}

export function HitlInteractionHandler({ agentId, threadId }: { agentId: string; threadId: string }) {
  const { agent } = useAgent({ agentId });
  useEffect(() => {
    let run: { id: string; pending?: PendingInteraction[] | null } | undefined;
    const subscription = agent.subscribe({
      onRunStartedEvent: ({ input }) => {
        if (input.threadId !== threadId) return;
        run = { id: input.runId };
        invalidateHitlReads(threadId);
      },
      onCustomEvent: ({ input, event }) => {
        if (input.threadId !== threadId || run?.id !== input.runId || event.name !== "human_feedback") return;
        run.pending = parseHitlPending(event.value);
      },
      onRunFinishedEvent: ({ input, event }) => {
        if (input.threadId !== threadId || run?.id !== input.runId) return;
        const pending = run.pending;
        run = undefined;
        const status = (event.metadata as Record<string, unknown> | undefined)?.status;
        if (pending && ((status === "waiting_for_input" && pending.length)
          || (status === "completed" && !pending.length))) {
          setHitlPending(threadId, pending);
        } else if (pending === null || status === "waiting_for_input" || pending?.length) {
          setHitlPhase(threadId, "unsynced");
        }
      },
      onRunFailed: ({ input, error }) => {
        if (input.threadId !== threadId) return;
        const incompatible = resumeError(error);
        if (incompatible) setHitlBlocked(threadId, incompatible);
      },
    });
    return () => subscription.unsubscribe();
  }, [agent, threadId]);
  return null;
}

export function useHitlInteraction(agentId: string, threadId: string | null, unavailable = false) {
  const t = useT();
  const { agent } = useAgent({ agentId });
  const { copilotkit } = useCopilotKit();
  const state = useSyncExternalStore(subscribeHitl,
    () => getHitlState(threadId ?? ""), () => getHitlState(threadId ?? ""));
  const { pending, drafts, phase } = state;
  const index = Math.max(0, pending.findIndex(item => item.interruptId === state.currentId));
  const current = pending[index];
  const locked = phase !== "ready" || Boolean(state.resumeError);
  const disabled = locked || unavailable || agent.isRunning;

  function canAnswer(id: string) {
    const latest = getHitlState(id);
    return !unavailable && !agent.isRunning && latest.phase === "ready" && !latest.resumeError;
  }

  async function submitAnswers(id: string, answers: Record<string, string>) {
    if (!canAnswer(id)) return;
    const submissionId = createClientId("hitl");
    invalidateHitlReads(id);
    setHitlPhase(id, "submitting");
    let failure: string | undefined;
    const isAnswerRun = (input: { threadId: string; forwardedProps?: Record<string, unknown> }) =>
      input.threadId === id && input.forwardedProps?.hitlSubmissionId === submissionId;
    const fail = (error: unknown) => {
      const incompatible = resumeError(error);
      if (incompatible) setHitlBlocked(id, incompatible, Object.keys(answers));
      failure = error instanceof Error ? error.message : String(error);
    };
    const subscription = agent.subscribe({
      onRunStartedEvent: ({ input }) => {
        if (!isAnswerRun(input) || getHitlState(id).phase !== "submitting") return;
        // RUN_STARTED acknowledges the request. Publish new questions at the terminal event.
        acknowledgeHitlAnswers(id);
      },
      onRunFailed: ({ input, error }) => { if (isAnswerRun(input)) fail(error); },
      onRunErrorEvent: ({ input, event }) => {
        if (!isAnswerRun(input)) return;
        if (isHitlResumeCode(event.code)) {
          setHitlBlocked(id, { code: event.code, message: event.message }, Object.keys(answers));
        } else {
          fail(event.message);
        }
      },
    });
    try {
      await copilotkit.runAgent({ agent, forwardedProps: { hitlAnswers: answers, hitlSubmissionId: submissionId } });
    } catch (error) {
      fail(error);
    } finally {
      subscription.unsubscribe();
      const latest = getHitlState(id);
      if (!latest.resumeError && (failure !== undefined || latest.phase !== "ready")) {
        await syncHitl(id, failure);
      }
    }
  }

  const draft = current ? drafts.get(current.interruptId) ?? "" : "";
  const batch = pending.length > 1;
  function setDraft(value: string) {
    if (!threadId || !current || !canAnswer(threadId)) return;
    // CopilotChatInput calls onChange("") on the old render immediately after submit.
    // Saving replaces the draft map even on the last question. Manual edits use the new map.
    if (batch && value === "" && getHitlState(threadId).drafts !== drafts) return;
    setHitlDraft(threadId, current.interruptId, value);
  }

  function answer(value: string) {
    if (!threadId || !current || !value.trim() || !canAnswer(threadId)) return;
    setHitlDraft(threadId, current.interruptId, value);
    if (!batch) {
      void submitAnswers(threadId, { [current.interruptId]: value });
    } else if (pending[index + 1]) {
      selectHitlQuestion(threadId, pending[index + 1].interruptId);
    }
  }

  const canSubmitAll = batch && pending.every(item => drafts.get(item.interruptId)?.trim());
  const showStop = phase === "resuming" && agent.isRunning && !current;
  const inputControls = {
    isRunning: showStop,
    textArea: {
      disabled,
      ...(current ? { placeholder: t("chatInput.feedbackPlaceholder") } : {}),
    },
    // CopilotKit reuses the send button for Stop and checks onStop itself.
    sendButton: showStop ? undefined : {
      disabled: disabled || !draft.trim(),
      ...(current ? { "aria-label": t(batch ? "chatInput.feedbackSave" : "chatInput.feedbackSend") } : {}),
    },
  };
  return {
    pending, current, index, draft, batch, canSubmitAll, setDraft, answer, inputControls,
    locked, disabled, phase, error: state.error, resumeError: state.resumeError,
    previous: threadId && index > 0
      ? () => selectHitlQuestion(threadId, pending[index - 1].interruptId)
      : undefined,
    submitAll: () => {
      if (!threadId || !canAnswer(threadId)) return;
      const latest = getHitlState(threadId);
      const entries = latest.pending.map(({ interruptId }) =>
        [interruptId, latest.drafts.get(interruptId) ?? ""] as const);
      if (entries.length > 1 && entries.every(([, value]) => value.trim())) {
        void submitAnswers(threadId, Object.fromEntries(entries));
      }
    },
    retrySync: () => { if (threadId) void syncHitl(threadId, state.error); },
  };
}

export function HitlQuestion({ hitl }: { hitl: ReturnType<typeof useHitlInteraction> }) {
  const t = useT();
  const { current, batch, pending, index, draft, disabled, error } = hitl;
  const choices = useRef<HTMLDivElement>(null);
  const options = current?.options;
  useLayoutEffect(() => {
    const group = choices.current;
    if (!group || !options?.length) return;
    const multiline = options.some(option => /[\r\n]/.test(option));
    const updateLayout = () => {
      // Measure a single unwrapped row even when the previous layout was stacked.
      group.removeAttribute("data-stacked");
      group.toggleAttribute("data-stacked", multiline || group.scrollWidth > group.clientWidth);
    };
    updateLayout();
    const observer = new ResizeObserver(updateLayout);
    observer.observe(group);
    return () => observer.disconnect();
  }, [options]);

  if (!current) return null;
  return <section aria-label={t("chatInput.feedbackTitle")} aria-live="polite"
    className="border-b border-border px-4 py-3">
    <div className="mb-2 flex items-center gap-2 text-xs font-medium text-muted">
      <span className="h-1.5 w-1.5 rounded-full bg-primary" aria-hidden />
      {t("chatInput.feedbackTitle")}
      {batch && <span>{t("chatInput.feedbackProgress", { current: index + 1, total: pending.length })}</span>}
    </div>
    <p className="max-h-48 overflow-y-auto whitespace-pre-wrap break-words text-sm leading-6 text-foreground">{current.message}</p>
    {!!options?.length && <div ref={choices}
      className="mt-3 flex gap-2 data-[stacked]:max-h-48 data-[stacked]:flex-col data-[stacked]:overflow-y-auto">
      {options.map((option, i) => <button key={i} type="button"
        disabled={disabled || !option.trim()} aria-pressed={batch ? draft === option : undefined}
        onClick={event => {
          // The first click advances the batch. Ignore subsequent clicks in the same gesture.
          if (batch && event.detail > 1) return;
          hitl.answer(option);
        }}
        className="flex-none cursor-pointer whitespace-pre-wrap wrap-anywhere rounded-lg border border-border bg-surface-subtle px-3 py-1.5 text-left text-sm text-foreground transition-colors hover:border-primary hover:bg-primary/8 aria-pressed:border-primary aria-pressed:bg-primary/8 focus-visible:outline-2 focus-visible:outline-primary disabled:cursor-default disabled:opacity-50">
        {option}
      </button>)}
    </div>}
    {(error || current.validationError) && <p role="alert" className="mt-2 text-xs text-danger">{error || current.validationError}</p>}
    {batch && <div className="mt-3 flex flex-wrap items-center justify-end gap-2 text-sm">
      {hitl.previous && <button type="button" className="rounded-lg border border-border px-3 py-1.5 disabled:opacity-50"
        disabled={disabled} onClick={hitl.previous}>{t("chatInput.feedbackPrevious")}</button>}
      <button type="button" className="rounded-lg bg-primary px-3 py-1.5 text-white disabled:opacity-50"
        disabled={disabled || !hitl.canSubmitAll} onClick={hitl.submitAll}>{t("chatInput.feedbackSubmitAll")}</button>
    </div>}
  </section>;
}

const resumeMessages: Record<HitlResumeError["code"], string> = {
  HITL_POLICY_INCOMPATIBLE: "chatInput.feedbackIncompatible",
  HITL_CHECKPOINT_INCOMPATIBLE: "chatInput.feedbackCheckpointIncompatible",
};

export function HitlRunNotice({ hitl, onNewSession }: {
  hitl: ReturnType<typeof useHitlInteraction>;
  onNewSession: () => void;
}) {
  const t = useT();
  if (hitl.resumeError || hitl.phase === "unsynced") {
    return <div role="alert" className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-4 py-3 text-sm">
      <span>{t(hitl.resumeError ? resumeMessages[hitl.resumeError.code] : "chatInput.feedbackUnsynced")}</span>
      <button type="button" className="rounded-lg border border-border px-3 py-1.5"
        onClick={hitl.resumeError ? onNewSession : hitl.retrySync}>
        {t(hitl.resumeError ? "chatInput.feedbackNewSession" : "chatInput.feedbackRetrySync")}
      </button>
    </div>;
  }
  if (hitl.phase === "ready") return null;
  const label = hitl.phase === "submitting" ? "feedbackSubmitting"
    : hitl.phase === "resuming" ? "feedbackResuming" : "feedbackSyncing";
  return <p role="status" className="border-b border-border px-4 py-3 text-sm text-muted">{t(`chatInput.${label}`)}</p>;
}
