import type { HitlResumeError, NativeSessionDetail, PendingInteraction } from "./config-api/types";

type HitlPhase = "ready" | "submitting" | "resuming" | "syncing" | "unsynced";

type HitlState = {
  pending: PendingInteraction[];
  drafts: ReadonlyMap<string, string>;
  currentId?: string;
  phase: HitlPhase;
  error?: string;
  resumeError?: HitlResumeError;
  revision: number;
};

const empty: HitlState = { pending: [], drafts: new Map(), phase: "ready", revision: 0 };
const sessions = new Map<string, HitlState>();
const listeners = new Set<() => void>();

export function getHitlState(thread: string) {
  return sessions.get(thread) ?? empty;
}

function update(thread: string, patch: Partial<HitlState>) {
  sessions.set(thread, { ...getHitlState(thread), ...patch });
  listeners.forEach(listener => listener());
}

export function subscribeHitl(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

export function getHitlPending(thread: string) {
  return getHitlState(thread).pending;
}

export function isHitlResumeCode(code: unknown): code is HitlResumeError["code"] {
  return code === "HITL_POLICY_INCOMPATIBLE" || code === "HITL_CHECKPOINT_INCOMPATIBLE";
}

// Native session details can return the failed batch without the SSE error or run ID.
// Keep only interrupt IDs in this tab, never the questions or answers.
const failedBatches = new Map<string, string>();

function batchKey(ids: string[]) {
  return JSON.stringify([...ids].sort());
}

function rememberFailedBatch(thread: string, ids: string[]) {
  const batch = ids.length ? batchKey(ids) : undefined;
  if (batch) failedBatches.set(thread, batch);
  else failedBatches.delete(thread);

  try {
    const key = `hitl-checkpoint:${thread}`;
    if (batch) sessionStorage.setItem(key, batch);
    else sessionStorage.removeItem(key);
  } catch {
    // The in-memory copy still protects this page when storage is unavailable.
  }
}

function matchesFailedBatch(thread: string, pending: PendingInteraction[]) {
  if (!pending.length) return false;
  const batch = batchKey(pending.map(item => item.interruptId));
  const saved = failedBatches.get(thread);
  if (saved !== undefined) return saved === batch;
  try {
    if (sessionStorage.getItem(`hitl-checkpoint:${thread}`) !== batch) return false;
    failedBatches.set(thread, batch);
    return true;
  } catch {
    return false;
  }
}

export function setHitlPending(thread: string, pending: PendingInteraction[], error?: string) {
  rememberFailedBatch(thread, []);
  const previous = getHitlState(thread);
  const drafts = new Map<string, string>();
  for (const question of pending) {
    const old = previous.pending.find(item => item.interruptId === question.interruptId);
    const draft = previous.drafts.get(question.interruptId);
    const options = question.options ?? [];
    const oldOptions = old?.options ?? [];
    if (old?.message === question.message && draft !== undefined
      && options.length === oldOptions.length && options.every((value, i) => value === oldOptions[i])) {
      drafts.set(question.interruptId, draft);
    }
  }
  const current = pending.find(item => item.interruptId === previous.currentId) ?? pending[0];
  update(thread, {
    pending, drafts, currentId: current?.interruptId, phase: "ready",
    error: pending.length ? error : undefined, resumeError: undefined, revision: previous.revision + 1,
  });
}

export function setHitlBlocked(thread: string, resumeError: HitlResumeError, ids?: string[]) {
  if (resumeError.code === "HITL_CHECKPOINT_INCOMPATIBLE" && ids?.length) {
    rememberFailedBatch(thread, ids);
  }
  update(thread, { ...empty, resumeError, revision: getHitlState(thread).revision + 1 });
}

export function acknowledgeHitlAnswers(thread: string) {
  update(thread, { ...empty, phase: "resuming", revision: getHitlState(thread).revision + 1 });
}

export function blocksNewMessages(thread: string | null | undefined) {
  const state = getHitlState(thread ?? "");
  return state.phase !== "ready" || Boolean(state.resumeError) || state.pending.length > 0;
}

export function setHitlPhase(thread: string, phase: HitlPhase, error?: string) {
  update(thread, { phase, error });
}

export function invalidateHitlReads(thread: string) {
  update(thread, { revision: getHitlState(thread).revision + 1 });
}

export function setHitlDraft(thread: string, interruptId: string, text: string) {
  update(thread, { drafts: new Map(getHitlState(thread).drafts).set(interruptId, text) });
}

export function selectHitlQuestion(thread: string, interruptId: string) {
  update(thread, { currentId: interruptId });
}

export function applyHitlSession(
  thread: string,
  session: Pick<NativeSessionDetail, "pendingInteractions" | "resumeError" | "status">,
  revision: number,
  error?: string,
) {
  if (getHitlState(thread).revision !== revision) return;
  if (session.resumeError && isHitlResumeCode(session.resumeError.code)) {
    setHitlBlocked(thread, session.resumeError);
    return;
  }
  const pending = session.pendingInteractions === undefined ? [] : parseHitlPending(session.pendingInteractions);
  if (pending === null) {
    setHitlPhase(thread, "unsynced", error);
    return;
  }
  if (session.status === "error" && matchesFailedBatch(thread, pending)) {
    setHitlBlocked(thread, { code: "HITL_CHECKPOINT_INCOMPATIBLE", message: "" });
    return;
  }
  if (session.status === "running") {
    if (blocksNewMessages(thread) || pending.length) {
      setHitlPhase(thread, "unsynced", error);
    }
    return;
  }
  if ((session.status === "waiting_for_input" && !pending.length)
    || (session.status === "completed" && pending.length)) {
    setHitlPhase(thread, "unsynced", error);
    return;
  }
  setHitlPending(thread, pending, error);
}

// An empty snapshot clears the batch. A malformed one must never allow a partial submission.
export function parseHitlPending(value: unknown): PendingInteraction[] | null {
  if (!Array.isArray(value)) return null;
  const ids = new Set<string>();
  for (const item of value) {
    if (item?.type !== "human_feedback"
      || typeof item.interruptId !== "string" || !item.interruptId.trim() || ids.has(item.interruptId)
      || typeof item.message !== "string"
      || (item.options !== undefined && (!Array.isArray(item.options)
        || item.options.some((option: unknown) => typeof option !== "string")))
      || (item.validationError !== undefined && typeof item.validationError !== "string")) {
      return null;
    }
    ids.add(item.interruptId);
  }
  return value;
}
