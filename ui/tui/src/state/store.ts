import { contextUsageSchema, type ContextUsage } from "../protocol/context-usage.js";
import { createInitialTuiState, type TuiSessionState } from "./tui-state.js";
import {
  reduceLiveRunEvent,
  runIdFromEvent,
  type LiveRun,
  type LiveToolCallRecord,
  type LiveTraceRecord,
  type TokenUsageStats,
  isTerminalToolCallStatus,
  createInitialSessionUsage,
  deriveRunUsage,
  accumulateSessionUsage,
  accumulateSuspendedUsage,
  deriveLiveSessionView,
  type SessionUsageStats,
} from "./live-run-state.js";
import {
  addUserMessage,
  addAssistantMessage,
  appendToLastAssistantMessage,
  appendReasoningToLastAssistantMessage,
  clearMessages,
  finalizeLastAssistantMessage,
  finalizeLastReasoningElement,
  updateLastAssistantMessage,
  insertToolCallIntoLastMessage,
  updateToolCallInMessages,
} from "./message-history.js";
import {
  updateConnectionStatus,
  updateInputBuffer,
  clearInputBuffer,
  setThreadId,
} from "./tui-state.js";
import type { DisplayMessage } from "./tui-state.js";
import {
  loadWorkspaceConfig,
  type DataArtifact,
  type WorkspaceConfigStore,
} from "./data-task-state.js";

/**
 * Extended TUI state with workspace configuration and session statistics
 */
export interface TuiAppState extends TuiSessionState {
  contextUsage?: ContextUsage | undefined;
  /** Workspace configuration (datasources, models, skills, mcp, kb) */
  workspaceConfig: WorkspaceConfigStore;
  /** Session-level cumulative statistics across all runs */
  sessionStats: SessionUsageStats;
  /** Saved run record fetched after the current run settled. */
  traceRecord?: LiveTraceRecord | undefined;
  /** Run whose reconciled numbers already fed sessionStats. */
  traceAccumulatedRunId?: string | undefined;
}

/**
 * Selector function type for deriving state
 */
type Selector<T> = (state: TuiAppState) => T;

/**
 * Listener function that can optionally use selectors for optimization
 */
type StateListener = (state: TuiAppState) => void;

/**
 * Central state store for the TUI application with enhanced features:
 * - Workspace configuration management
 * - Session-level statistics accumulation
 * - Optimized listener notifications with selector support
 */
/** Bound for settled-run snapshots kept while their trace record is in flight. */
const MAX_PENDING_TRACE_RUNS = 8;

export class StateStore {
  private state: TuiAppState;
  private listeners: Set<StateListener>;
  private selectorCache: Map<Selector<unknown>, unknown>;
  private notifyTimer: ReturnType<typeof setTimeout> | undefined;
  private readonly notifyFrameMs = 80;
  /**
   * Final live slices of settled runs whose trace record is still being
   * fetched. The record alone cannot rebuild toolCalls/audits/artifacts, so
   * a record landing after a newer run started needs this snapshot to be
   * counted once. Keyed by `${threadId}:${runId}`.
   */
  private pendingTraceRuns = new Map<string, LiveRun>();
  /**
   * Runs that settled with an "unavailable" record: their estimate
   * contribution is already in sessionStats and they can still upgrade to
   * the authoritative record when it lands later (see setTraceRecord and
   * pendingTraceUpgrades). Keyed by `${threadId}:${runId}`, bounded FIFO.
   */
  private traceUpgrades = new Map<
    string,
    { snapshot: LiveRun; tokens: TokenUsageStats }
  >();

  constructor(initialWorkspaceConfig: WorkspaceConfigStore) {
    this.state = {
      ...createInitialTuiState(),
      workspaceConfig: initialWorkspaceConfig,
      sessionStats: createInitialSessionUsage(),
    };
    this.listeners = new Set();
    this.selectorCache = new Map();
  }

  /**
   * Get current state (immutable reference)
   */
  getState(): TuiAppState {
    return this.state;
  }

  /**
   * Update state and notify listeners
   */
  private setState(newState: TuiAppState, immediate = false): void {
    this.state = newState;

    // Clear selector cache on state change
    this.selectorCache.clear();

    if (immediate) {
      this.notifyListeners();
      return;
    }

    this.scheduleNotifyListeners();
  }

  /**
   * Subscribe to state changes
   * @returns Unsubscribe function
   */
  subscribe(listener: StateListener): () => void {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }

  /**
   * Notify all listeners of state change
   */
  private notifyListeners(): void {
    if (this.notifyTimer) {
      clearTimeout(this.notifyTimer);
      this.notifyTimer = undefined;
    }

    for (const listener of this.listeners) {
      listener(this.state);
    }
  }

  private scheduleNotifyListeners(): void {
    if (this.notifyTimer) return;

    this.notifyTimer = setTimeout(() => {
      this.notifyTimer = undefined;
      for (const listener of this.listeners) {
        listener(this.state);
      }
    }, this.notifyFrameMs);
  }

  /**
   * Evaluate a selector with caching
   */
  select<T>(selector: Selector<T>): T {
    if (this.selectorCache.has(selector)) {
      return this.selectorCache.get(selector) as T;
    }
    const result = selector(this.state);
    this.selectorCache.set(selector, result);
    return result;
  }

  /**
   * Handle LiveRun events from the protocol
   * Reduces the LiveRun part and merges with TUI-specific state
   */
  handleLiveRunEvent(event: { type?: string; [key: string]: unknown }): void {
    const eventRunId = runIdFromEvent(event);
    const previousRunId = this.state.runId;
    const clientRunId =
      typeof event._clientRunId === "string" && event._clientRunId.length > 0
        ? event._clientRunId
        : undefined;
    if (
      event.type !== "RUN_STARTED" &&
      clientRunId &&
      this.state.runId &&
      clientRunId !== this.state.runId
    ) {
      return;
    }

    if (
      event.type !== "RUN_STARTED" &&
      eventRunId &&
      this.state.runId &&
      eventRunId !== this.state.runId &&
      clientRunId !== this.state.runId
    ) {
      return;
    }

    if (event.type === 'CUSTOM' && event.name === 'context_usage') {
      if (event.subagentRunId || this.state.runStatus !== 'running') return;
      const sample = contextUsageSchema.safeParse(event.value);
      if (sample.success) this.setState({ ...this.state, contextUsage: sample.data });
      return;
    }

    // Apply the event to the LiveRun portion of the state
    const liveRun: LiveRun = {
      runId: this.state.runId,
      agentResponseComplete: this.state.agentResponseComplete,
      plan: this.state.plan,
      events: this.state.events,
      artifacts: this.state.artifacts,
      audits: this.state.audits,
      runStatus: this.state.runStatus,
      errorMessage: this.state.errorMessage ?? undefined,
      toolCalls: this.state.toolCalls,
      runStartedAt: this.state.runStartedAt,
      runFinishedAt: this.state.runFinishedAt,
      tokenUsage: this.state.tokenUsage,
      traceRecord: this.state.traceRecord,
    };

    const newLiveRun = reduceLiveRunEvent(liveRun, event);
    if (newLiveRun === liveRun) {
      return;
    }

    // A run just settled: remember its final slice so the trace record can
    // still be counted once even if a newer run starts before the fetch
    // lands. Runs that ended waiting for input settle too — their record is
    // fetched right away so the pre-answer usage joins the totals. Bounded so
    // abandoned fetches cannot grow it unbounded.
    if (
      this.state.runStatus === "running" &&
      (newLiveRun.runStatus === "completed" ||
        newLiveRun.runStatus === "failed" ||
        newLiveRun.runStatus === "suspended")
    ) {
      const settledKey = `${this.state.threadId}:${newLiveRun.runId ?? this.state.runId}`;
      if (this.pendingTraceRuns.size >= MAX_PENDING_TRACE_RUNS) {
        const oldest = this.pendingTraceRuns.keys().next().value;
        if (oldest !== undefined) this.pendingTraceRuns.delete(oldest);
      }
      this.pendingTraceRuns.set(settledKey, newLiveRun);
    }

    const previousToolCallsById = new Map(
      this.state.toolCalls.map((toolCall) => [toolCall.id, toolCall]),
    );
    const previousToolCallIds = new Set(previousToolCallsById.keys());
    const newToolCallIds = newLiveRun.toolCalls
      .filter((toolCall) => !previousToolCallIds.has(toolCall.id))
      .map((toolCall) => toolCall.id);
    const newToolCallsById = new Map(
      newLiveRun.toolCalls.map((toolCall) => [toolCall.id, toolCall]),
    );
    const hasNewRunningToolCall = newLiveRun.toolCalls.some((toolCall) => {
      const previous = previousToolCallsById.get(toolCall.id);
      return toolCall.status === "running" && previous?.status !== "running";
    });
    let stateWithNewToolCalls: TuiAppState = this.state;
    const liveRunId = newLiveRun.runId ?? this.state.runId;
    for (const toolCallId of newToolCallIds) {
      stateWithNewToolCalls = insertToolCallIntoLastMessage(
        stateWithNewToolCalls,
        toolCallId,
        newToolCallsById.get(toolCallId),
        liveRunId,
      ) as TuiAppState;
    }
    for (const toolCall of newLiveRun.toolCalls) {
      stateWithNewToolCalls = updateToolCallInMessages(
        stateWithNewToolCalls,
        toolCall,
        liveRunId,
        previousRunId,
      ) as TuiAppState;
    }

    // Run stats accumulate once the saved run record lands (see setTraceRecord),
    // so session totals derive from the task record instead of live estimates.

    const isNowCompleted = newLiveRun.runStatus === "completed";
    const isNowFailed = newLiveRun.runStatus === "failed";

    // Merge back with TUI-specific fields
    const newState: TuiAppState = {
      ...stateWithNewToolCalls,
      ...newLiveRun,
      sessionStats: this.state.sessionStats,
      contextUsage: this.state.contextUsage?.compacting && (isNowCompleted || isNowFailed)
        ? { ...this.state.contextUsage, compacting: false } : this.state.contextUsage,
    };

    const notifyImmediately =
      hasNewRunningToolCall ||
      event.type === "RUN_STARTED" ||
      event.type === "RUN_FINISHED" ||
      event.type === "RUN_ERROR" ||
      event.name === "run.response.completed";
    this.setState(newState, notifyImmediately);
  }

  /**
   * Add a user message
   */
  addUserMessage(content: string): void {
    const newState = addUserMessage(this.state, content);
    this.setState(newState as TuiAppState);
  }

  /**
   * Add an assistant message
   */
  addAssistantMessage(content: string, isStreaming = false): void {
    const newState = addAssistantMessage(this.state, content, isStreaming);
    this.setState(newState as TuiAppState, isStreaming);
  }

  addRunSummary(threadId: string, runId: string, status: NonNullable<DisplayMessage['runSummary']>['status'], durationMs: number): void {
    const id = `run-summary:${threadId}:${runId}`;
    if (this.state.threadId !== threadId || this.state.runId !== runId
      || this.state.messages.some((message) => message.id === id)) return;
    // Live token estimate at completion; replaced by the saved record when
    // reconciliation lands (see setTraceRecord).
    const tokens = this.state.tokenUsage;
    this.setState({
      ...this.state,
      messages: [...this.state.messages, {
        id, role: 'system', timestamp: Date.now(), elements: [],
        runSummary: {
          status, durationMs: Math.max(0, durationMs),
          ...(tokens && (tokens.inputTokens > 0 || tokens.outputTokens > 0) ? { tokens } : {}),
        },
      }],
    }, true);
  }

  /**
   * Terminal reconciliation: store the saved run record fetched after the run
   * settled, then accumulate session stats once per run from the reconciled
   * snapshot. "unavailable" records fall back to live-derived numbers, so
   * accumulation always happens exactly once. A record arriving after a newer
   * run started is still counted once from the settled-run snapshot, so a
   * quick follow-up turn cannot drop the previous run from session totals.
   *
   * A run that ended waiting for input (suspended) contributes its tokens but
   * no run counts: the task completes with its resume turn, which contributes
   * the full snapshot on its own record, so usage adds up while the task is
   * counted exactly once.
   *
   * unavailable → trace upgrade: "unavailable" is provisional (the trace file
   * may land after the retry window). A later "trace" record for the same run
   * replaces the placeholder, patches session token totals by the
   * estimate→authority delta, and reconciles the run summary line; run counts
   * stay unchanged.
   */
  setTraceRecord(threadId: string, record: LiveTraceRecord): void {
    if (this.state.threadId !== threadId) return;
    const pendingKey = `${threadId}:${record.runId}`;
    const isCurrentRun = this.state.runId === record.runId;
    const upgrade = this.traceUpgrades.get(pendingKey);
    const isUpgrade =
      record.source === "trace" &&
      (upgrade !== undefined ||
        (isCurrentRun && this.state.traceRecord?.source === "unavailable"));
    if (isCurrentRun) {
      // Strict run match: a late fetch from a previous run (or a previous
      // session reusing the thread id) must not land in the current state.
      // An upgrade for the same run replaces its unavailable placeholder.
      if (this.state.traceRecord && !isUpgrade) return;
    } else if (!this.pendingTraceRuns.has(pendingKey) && !isUpgrade) {
      // Late record for a run that already lost its live state: count it from
      // the snapshot captured when the run settled. Without a snapshot there
      // is nothing to count from (record for an unknown run); upgrades carry
      // the snapshot stashed when their unavailable record landed.
      return;
    }
    const terminalRun: LiveRun = isCurrentRun
      ? this.state
      : (this.pendingTraceRuns.get(pendingKey) ?? upgrade?.snapshot ?? this.state);
    const traceAccumulated = this.state.traceAccumulatedRunId === record.runId;
    const outcome: "completed" | "failed" | "suspended" | null =
      terminalRun.runStatus === "completed"
        ? "completed"
        : terminalRun.runStatus === "failed"
          ? "failed"
          : terminalRun.runStatus === "suspended"
            ? "suspended"
            : null;
    const usage = deriveRunUsage({ ...terminalRun, traceRecord: record });
    let sessionStats = this.state.sessionStats;
    if (outcome !== null && !traceAccumulated && !isUpgrade) {
      // First landing: accumulate exactly once. unavailable falls back to
      // live-derived numbers, so totals always include the run. A suspended
      // run contributes tokens only — its resume turn carries the run counts.
      sessionStats = outcome === "suspended"
        ? accumulateSuspendedUsage(sessionStats, usage)
        : accumulateSessionUsage(sessionStats, usage, outcome);
      if (record.source === "unavailable") {
        this.rememberTraceUpgrade(pendingKey, isCurrentRun ? this.liveRunSlice() : terminalRun, usage.tokens);
      }
    } else if (isUpgrade && outcome !== null && upgrade) {
      // Upgrade: swap the estimate contribution for the authoritative delta
      // (run counts already include this run). The record's usage makes the
      // session totals visible in /stats: an unavailable first landing kept
      // tokenUsageReported false when the run had no live estimate, and the
      // upgrade must not leave that flag behind.
      sessionStats = {
        ...sessionStats,
        tokens: {
          inputTokens:
            sessionStats.tokens.inputTokens + usage.tokens.inputTokens - upgrade.tokens.inputTokens,
          outputTokens:
            sessionStats.tokens.outputTokens + usage.tokens.outputTokens - upgrade.tokens.outputTokens,
        },
        tokenUsageReported: sessionStats.tokenUsageReported || usage.tokenUsageReported,
      };
    }
    if (isUpgrade) this.traceUpgrades.delete(pendingKey);
    else this.pendingTraceRuns.delete(pendingKey);
    this.setState({
      ...this.state,
      // Only the current run owns the live traceRecord slot; late records of
      // settled runs must not overwrite the active run's record. An upgrade
      // for the still-current run replaces its unavailable placeholder.
      ...(isCurrentRun ? { traceRecord: record } : {}),
      sessionStats,
      // Mark "already accumulated" only when accumulation actually happened;
      // a still-running run (no terminal status at record time) stays
      // unmarked so its later settled pass can still count it. Suspended
      // runs mark too: their tokens-only contribution must not repeat.
      ...(isCurrentRun && outcome !== null ? { traceAccumulatedRunId: record.runId } : {}),
      messages: this.state.messages.map((message) => {
        const id = `run-summary:${threadId}:${record.runId}`;
        if (message.id !== id || !message.runSummary) return message;
        // Reconcile the summary line with the saved record: duration and
        // tokens switch to record values when the record carries them.
        const usage = record.source === "trace" ? record.usage : undefined;
        return {
          ...message,
          runSummary: {
            ...message.runSummary,
            durationMs:
              record.source === "trace" && typeof record.durationMs === "number"
                ? record.durationMs
                : message.runSummary.durationMs,
            ...(usage && (usage.inputTokens != null || usage.outputTokens != null)
              ? {
                  tokens: {
                    inputTokens: usage.inputTokens ?? 0,
                    outputTokens: usage.outputTokens ?? 0,
                  },
                }
              : {}),
          },
        };
      }),
    }, true);
  }

  /** runIds whose unavailable record can still upgrade to a saved record. */
  pendingTraceUpgrades(threadId: string): string[] {
    return [...this.traceUpgrades.keys()]
      .filter((key) => key.startsWith(`${threadId}:`))
      .map((key) => key.slice(threadId.length + 1));
  }

  private rememberTraceUpgrade(
    pendingKey: string,
    snapshot: LiveRun,
    tokens: TokenUsageStats,
  ): void {
    if (this.traceUpgrades.size >= MAX_PENDING_TRACE_RUNS) {
      const oldest = this.traceUpgrades.keys().next().value;
      if (oldest !== undefined) this.traceUpgrades.delete(oldest);
    }
    this.traceUpgrades.set(pendingKey, { snapshot, tokens });
  }

  /** Frozen LiveRun slice of the current state (same shape pendingTraceRuns stores). */
  private liveRunSlice(): LiveRun {
    const state = this.state;
    return {
      runId: state.runId,
      agentResponseComplete: state.agentResponseComplete,
      plan: state.plan,
      events: state.events,
      artifacts: state.artifacts,
      audits: state.audits,
      runStatus: state.runStatus,
      errorMessage: state.errorMessage ?? undefined,
      toolCalls: state.toolCalls,
      runStartedAt: state.runStartedAt,
      runFinishedAt: state.runFinishedAt,
      tokenUsage: state.tokenUsage,
      traceRecord: state.traceRecord,
    };
  }

  /**
   * Append to the last assistant message (for streaming)
   */
  appendToAssistantMessage(delta: string): void {
    const newState = appendToLastAssistantMessage(this.state, delta);
    this.setState(newState as TuiAppState);
  }

  /**
   * Update the last assistant message
   */
  updateAssistantMessage(content: string, isStreaming = false): void {
    const newState = updateLastAssistantMessage(this.state, content, isStreaming);
    this.setState(newState as TuiAppState, !isStreaming);
  }

  /**
   * Append reasoning to the last assistant message.
   */
  appendReasoningMessage(delta: string, isStreaming = true): void {
    const newState = appendReasoningToLastAssistantMessage(this.state, delta, isStreaming);
    this.setState(newState as TuiAppState, !isStreaming);
  }

  /**
   * Finalize the last reasoning block without finalizing the whole message.
   */
  finalizeReasoningMessage(): void {
    const newState = finalizeLastReasoningElement(this.state);
    this.setState(newState as TuiAppState, true);
  }

  /**
   * Finalize the last assistant message
   */
  finalizeAssistantMessage(): void {
    const newState = finalizeLastAssistantMessage(this.state);
    this.setState(newState as TuiAppState, true);
  }

  /**
   * Update connection status
   */
  setConnectionStatus(status: TuiSessionState["connectionStatus"], error?: string): void {
    const newState = updateConnectionStatus(this.state, status, error);
    this.setState(newState as TuiAppState);
  }

  /**
   * Update input buffer
   */
  setInputBuffer(buffer: string): void {
    const newState = updateInputBuffer(this.state, buffer);
    this.setState(newState as TuiAppState, true);
  }

  /**
   * Clear input buffer
   */
  clearInputBuffer(): void {
    const newState = clearInputBuffer(this.state);
    this.setState(newState as TuiAppState, true);
  }

  /**
   * Set thread ID
   */
  setThreadId(threadId: string | null): void {
    const newState = setThreadId(this.state, threadId);
    this.setState(newState as TuiAppState);
  }

  /**
   * Clear chat messages while preserving the current session.
   */
  clearMessages(): void {
    const newState = clearMessages(this.state);
    this.setState(newState as TuiAppState, true);
  }

  /**
   * Start a fresh session with a known thread id.
   */
  startNewSession(threadId: string): void {
    this.setState({
      ...createInitialTuiState(),
      workspaceConfig: this.state.workspaceConfig,
      sessionStats: createInitialSessionUsage(),
      connectionStatus: this.state.connectionStatus,
      threadId,
    }, true);
  }

  /**
   * Replace visible state with a server-authoritative session conversation.
   */
  restoreSession(input: {
    contextUsage?: ContextUsage | undefined;
    threadId: string;
    messages: DisplayMessage[];
    toolCalls?: LiveToolCallRecord[] | undefined;
    artifacts?: DataArtifact[] | undefined;
  }): void {
    const initial = createInitialTuiState();
    // Session switch restarts the session totals, so the reconciled-run slot
    // and the pending trace/upgrade maps (whose contributions assume the old
    // totals) must restart too — a leaked traceRecord would feed /stats of the
    // idle restored session, and a leaked upgrade would debit the zeroed
    // totals by the old estimate.
    this.pendingTraceRuns.clear();
    this.traceUpgrades.clear();
    this.setState({
      ...this.state,
      plan: initial.plan,
      events: initial.events,
      artifacts: input.artifacts ?? initial.artifacts,
      audits: initial.audits,
      runStatus: initial.runStatus,
      runId: undefined,
      agentResponseComplete: undefined,
      errorMessage: undefined,
      toolCalls: input.toolCalls ?? [],
      runStartedAt: undefined,
      runFinishedAt: undefined,
      tokenUsage: undefined,
      traceRecord: undefined,
      traceAccumulatedRunId: undefined,
      messages: input.messages,
      sessionStats: createInitialSessionUsage(),
      threadId: input.threadId,
      contextUsage: input.contextUsage,
    }, true);
  }

  /** Reconcile final native history without replacing streamed text or run state. */
  reconcileToolResults(results: LiveToolCallRecord[]): void {
    const byId = new Map(results.map((result) => [result.id, result]));
    const toolCalls = this.state.toolCalls.map((call) => {
      const saved = byId.get(call.id);
      // A call without its ToolMessage is still in progress. The snapshot's
      // placeholder "pending" must not undo a streamed running/result state.
      if (!saved || !isTerminalToolCallStatus(saved.status)) return call;
      return {
        ...call, status: saved.status, result: saved.result,
        finishedAtMs: call.finishedAtMs ?? Date.now(),
      };
    });
    let next = this.state;
    for (const call of toolCalls) {
      next = updateToolCallInMessages(next, call, this.state.runId, this.state.runId) as TuiAppState;
    }
    this.setState({ ...next, toolCalls });
  }

  /**
   * Update workspace configuration
   */
  setWorkspaceConfig(config: WorkspaceConfigStore): void {
    this.setState({
      ...this.state,
      workspaceConfig: config,
    });
  }

  /**
   * Update a specific configuration kind
   */
  updateConfigKind(
    kind: keyof WorkspaceConfigStore,
    items: WorkspaceConfigStore[keyof WorkspaceConfigStore]
  ): void {
    this.setState({
      ...this.state,
      workspaceConfig: {
        ...this.state.workspaceConfig,
        [kind]: items,
      },
    });
  }

  /**
   * Reset state to initial (preserves workspace config)
   */
  reset(): void {
    // The maps accumulate contributions onto session totals; reset zeroes the
    // totals, so their basis is gone and they must not survive either.
    this.pendingTraceRuns.clear();
    this.traceUpgrades.clear();
    this.setState({
      ...createInitialTuiState(),
      workspaceConfig: this.state.workspaceConfig,
      sessionStats: createInitialSessionUsage(),
    });
  }

  /**
   * Reset only the current run (keeps session stats and config)
   */
  resetRun(): void {
    const initial = createInitialTuiState();
    this.setState({
      ...this.state,
      plan: initial.plan,
      events: initial.events,
      artifacts: initial.artifacts,
      audits: initial.audits,
      runStatus: initial.runStatus,
      runId: undefined,
      agentResponseComplete: undefined,
      errorMessage: undefined,
      toolCalls: initial.toolCalls,
      runStartedAt: undefined,
      runFinishedAt: undefined,
      tokenUsage: undefined,
      traceRecord: undefined,
      traceAccumulatedRunId: undefined,
      // pendingTraceRuns / traceUpgrades stay: session stats survive a run
      // reset, so late records (and upgrades) still accumulate onto them.
    });
  }
}

// Export singleton instance
export const store = new StateStore(loadWorkspaceConfig());

// Export types (avoid duplicate export of TuiAppState)
export type { Selector };

// ============================================================================
// Derived state selectors (memoized)
// ============================================================================

/**
 * Get live session view including in-progress run stats
 */
export const selectLiveSessionView = (state: TuiAppState) => {
  const liveRun: LiveRun = {
    runId: state.runId,
    agentResponseComplete: state.agentResponseComplete,
    plan: state.plan,
    events: state.events,
    artifacts: state.artifacts,
    audits: state.audits,
    runStatus: state.runStatus,
    errorMessage: state.errorMessage,
    toolCalls: state.toolCalls,
    runStartedAt: state.runStartedAt,
    runFinishedAt: state.runFinishedAt,
    tokenUsage: state.tokenUsage,
    traceRecord: state.traceRecord,
  };
  return deriveLiveSessionView(state.sessionStats, liveRun);
};

/**
 * Get current run usage stats
 */
export const selectCurrentRunStats = (state: TuiAppState) => {
  const liveRun: LiveRun = {
    runId: state.runId,
    agentResponseComplete: state.agentResponseComplete,
    plan: state.plan,
    events: state.events,
    artifacts: state.artifacts,
    audits: state.audits,
    runStatus: state.runStatus,
    errorMessage: state.errorMessage,
    toolCalls: state.toolCalls,
    runStartedAt: state.runStartedAt,
    runFinishedAt: state.runFinishedAt,
    tokenUsage: state.tokenUsage,
    // Without the record the stats fall back to wall-clock duration and live
    // token estimates, breaking the "matches the task record" contract.
    traceRecord: state.traceRecord,
  };
  return deriveRunUsage(liveRun);
};

/**
 * Get enabled datasources
 */
export const selectEnabledDatasources = (state: TuiAppState) => {
  return state.workspaceConfig.db.filter(item => item.enabled);
};

/**
 * Get enabled LLM configurations
 */
export const selectEnabledLlms = (state: TuiAppState) => {
  return state.workspaceConfig.llm.filter(item => item.enabled);
};

/**
 * Get enabled skills
 */
export const selectEnabledSkills = (state: TuiAppState) => {
  return state.workspaceConfig.skill.filter(item => item.enabled);
};

/**
 * Check if currently running
 */
export const selectIsRunning = (state: TuiAppState) => {
  return state.runStatus === "running";
};

/**
 * Check if connected to backend
 */
export const selectIsConnected = (state: TuiAppState) => {
  return state.connectionStatus === "connected";
};

/**
 * Get recent messages (last N)
 */
export const selectRecentMessages = (count: number) => (state: TuiAppState) => {
  return state.messages.slice(-count);
};

/**
 * Get tool call success rate
 */
export const selectToolCallSuccessRate = (state: TuiAppState) => {
  const stats = selectLiveSessionView(state);
  if (stats.toolCalls.total === 0) return 0;
  return stats.toolCalls.success / stats.toolCalls.total;
};

/**
 * Get SQL query success rate
 */
export const selectSqlSuccessRate = (state: TuiAppState) => {
  const stats = selectLiveSessionView(state);
  if (stats.sql.total === 0) return 0;
  return stats.sql.success / stats.sql.total;
};
