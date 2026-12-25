import React, { useState, useEffect, useLayoutEffect, useMemo, useRef, useCallback } from 'react';
import { Box, Text, useApp, useInput, useStdin, useStdout, measureElement, type DOMElement } from 'ink';
import { randomUUID } from 'node:crypto';
import { ChatArea, type ChatAreaRef } from './ChatArea.js';
import { OutputsScreen } from './OutputsView.js';
import { ActivityPanel } from './ActivityPanel.js';
import { ContextDetails } from './ContextDetails.js';
import { EnhancedInputBox, ENHANCED_INPUT_RESERVED_ROWS } from './components/EnhancedInputBox.js';
import { QueuedPromptDisplay } from './components/QueuedPromptDisplay.js';
import { StatsScreen } from './StatsScreen.js';
import { RunRecordsView } from './RunRecordsView.js';
import { selectCurrentRunStats } from '../state/store.js';
import type { LiveTraceRecord } from '../state/live-run-state.js';
import {
  WorkspaceFrame,
  availableContentRows,
  estimateControlsRows,
} from './workspace-layout.js';
import { useTerminalSize } from './use-terminal-size.js';
import { SessionPicker } from './SessionPicker.js';
import { ResourcePicker, type ResourcePickerItem } from './ResourcePicker.js';
import { HomeSplash } from './HomeSplash.js';
import { CommandHistory, DEFAULT_COMMANDS } from './keybindings.js';
import { AssistantTextStreamBuffer, type AssistantTextFlush } from './assistant-stream-buffer.js';
import { createWheelScrollDecoder, WHEEL_LINES_PER_TICK } from '../input/mouse-wheel.js';
import { enableMouseTracking } from '../terminal-screen.js';
import { inkColors } from './theme.js';
import {
  store,
  type TuiAppState,
} from '../state/index.js';
import { runIdFromEvent } from '../state/live-run-state.js';
import {
  persistWorkspaceConfig,
  type WorkspaceConfigItem,
  type DataArtifact,
} from '../state/data-task-state.js';
import { getMessageTextContent } from '../state/message-history.js';
import type { AgentClient, AgentMessage, RunAgentInput } from '../protocol/types.js';
import { classifyError, formatErrorMessage, errorLogger } from '../protocol/error-handler.js';
import { commandProcessor } from '../commands/index.js';
import type { CommandContext, CommandResult } from '../commands/types.js';
import { ConfigClientError, type ConfigClient, type Datasource, type SessionListItem, type Skill } from '../config/index.js';
import {
  interaction,
  type PendingInteraction,
  restoreMessages,
  type TraceRunDetail,
  type TraceRunSummary,
  type TuiContext,
} from '../protocol/session-client.js';
import type { Message } from '@ag-ui/core';
import { TUI_COMMANDS } from '../connect.js';
import { useTerminalLifecycle } from '../terminal-lifecycle.js';
import { AguiClientError } from '../protocol/agui-client.js';
import { getLogger } from '../utils/logger.js';
import { installFullscreenCursorCorrection } from './fullscreen-cursor.js';

type AppExitReason = 'exit';

interface AppProps {
  client: AgentClient;
  tui?: TuiContext | undefined;
  configClient?: ConfigClient | undefined;
  onExit?: ((reason: AppExitReason) => void) | undefined;
  datasourceId: string | undefined;
  initialDatasourceId?: string | undefined;
  initialResume?: {
    enabled: boolean;
    sessionId?: string | undefined;
  } | undefined;
}

type CommandNotice = {
  message: string;
  kind: 'info' | 'error';
};
type RuntimeEvent = { type?: string; [key: string]: unknown };
const REASONING_START_EVENTS = new Set([
  'REASONING_START',
  'REASONING_MESSAGE_START',
  'THINKING_START',
  'THINKING_TEXT_MESSAGE_START',
]);
const REASONING_CONTENT_EVENTS = new Set([
  'REASONING_MESSAGE_CONTENT',
  'REASONING_MESSAGE_CHUNK',
  'THINKING_TEXT_MESSAGE_CONTENT',
  'THINKING_TEXT_MESSAGE_CHUNK',
]);
const REASONING_END_EVENTS = new Set([
  'REASONING_END',
  'REASONING_MESSAGE_END',
  'THINKING_END',
  'THINKING_TEXT_MESSAGE_END',
]);
const SCROLL_FRAME_MS = 33;
const SCROLL_ROWS_PER_FRAME = 9;
const MAX_PENDING_SCROLL_ROWS = 120;
const CTRL_EXIT_PROMPT_DURATION_MS = 1000;
const CLEAR_TERMINAL = '\u001B[2J\u001B[H';
type ClearInputDraft = () => boolean;

function eventType(event: RuntimeEvent): string {
  return typeof event.type === 'string' ? event.type : '';
}

function isReasoningStartEvent(event: RuntimeEvent): boolean {
  return REASONING_START_EVENTS.has(eventType(event));
}

function isReasoningContentEvent(event: RuntimeEvent): boolean {
  return REASONING_CONTENT_EVENTS.has(eventType(event));
}

function isReasoningEndEvent(event: RuntimeEvent): boolean {
  return REASONING_END_EVENTS.has(eventType(event));
}

function isToolCallEvent(event: RuntimeEvent): boolean {
  return eventType(event).startsWith('TOOL_CALL_');
}

function reasoningDeltaFromEvent(event: RuntimeEvent): string | undefined {
  const delta = event.delta ?? event.content ?? event.text ?? event.message;
  return typeof delta === 'string' ? delta : undefined;
}

const createThreadId = (): string => {
  try {
    return randomUUID();
  } catch {
    return `thread-${Date.now()}-${Math.random().toString(16).slice(2)}`;
  }
};

const formatDirectory = (directory: string): string => {
  const homeDirectory = process.env.HOME;
  if (!homeDirectory) return directory;
  if (directory === homeDirectory) return '~';
  if (directory.startsWith(`${homeDirectory}/`)) {
    return `~/${directory.slice(homeDirectory.length + 1)}`;
  }
  return directory;
};

const resolveModelName = (state: TuiAppState): string => {
  const model = state.workspaceConfig.llm.find((item) => item.enabled) ?? state.workspaceConfig.llm[0];
  const modelName = model?.settings?.modelName;
  const provider = model?.settings?.provider;

  if (modelName && provider && !provider.includes('服务端')) {
    return `${modelName} (${provider})`;
  }

  return modelName || model?.name || 'server default';
};

const datasourceIdForItem = (item: WorkspaceConfigItem): string => {
  return item.settings?.datasourceId?.trim() || item.id;
};

const firstEnabledDatasourceId = (state: TuiAppState): string | undefined => {
  const item = state.workspaceConfig.db.find((candidate) => candidate.enabled)
    ?? state.workspaceConfig.db[0];
  return item ? datasourceIdForItem(item) : undefined;
};

const firstEnabledSkillId = (state: TuiAppState): string | undefined => {
  return state.workspaceConfig.skill.find((item) => item.enabled)?.id
    ?? state.workspaceConfig.skill[0]?.id;
};

const uniqueStrings = (values: Array<string | undefined>): string[] => {
  return [...new Set(values.filter((value): value is string => !!value))];
};

const enabledItemIds = (items: WorkspaceConfigItem[]): string[] => {
  return items.filter((item) => item.enabled).map((item) => item.id);
};

const buildTuiRunConfig = (
  state: TuiAppState,
  activeDatasourceId: string | undefined,
  activeSkillId: string | undefined,
): Record<string, unknown> => {
  const enabledDatasourceIds = activeDatasourceId
    ? [activeDatasourceId]
    : uniqueStrings(state.workspaceConfig.db
        .filter((item) => item.enabled)
        .map((item) => datasourceIdForItem(item)));
  const enabledSkillIds = uniqueStrings([
    ...(activeSkillId ? [activeSkillId] : []),
    ...enabledItemIds(state.workspaceConfig.skill),
  ]);
  const datasourceSelection = enabledDatasourceIds.length > 0
    ? {
        enabledDatasourceIds,
        ...(activeDatasourceId ? { activeDatasourceId } : {}),
      }
    : {};

  return {
    ...datasourceSelection,
    enabledKnowledgeIds: enabledItemIds(state.workspaceConfig.kb),
    enabledMcpServerIds: enabledItemIds(state.workspaceConfig.mcp),
    enabledSkillIds,
    ...(activeSkillId ? { activeSkillId } : {}),
    mentioned: {
      db: activeDatasourceId ? [activeDatasourceId] : [],
      kb: [],
      mcp: [],
      skill: activeSkillId ? [activeSkillId] : [],
    },
  };
};

const formatSessionApiError = (error: unknown): string => {
  if (
    error instanceof ConfigClientError &&
    error.statusCode === 404 &&
    error.message.includes('Unknown API resource: sessions')
  ) {
    return 'The connected API process does not support /api/v1/sessions. Rebuild/restart the API server, then retry /resume.';
  }
  return error instanceof Error ? error.message : String(error);
};

const formatSkillApiError = (error: unknown): string => {
  return error instanceof Error ? error.message : String(error);
};

const formatDatasourceApiError = (error: unknown): string => {
  return error instanceof Error ? error.message : String(error);
};

const localDatasourcePickerItems = (
  items: WorkspaceConfigItem[],
  activeDatasourceId?: string | undefined,
): ResourcePickerItem[] => {
  return items.map((item) => {
    const id = datasourceIdForItem(item);
    const type = item.settings?.type ?? 'unknown';
    const status = item.status ?? (item.enabled ? 'enabled' : 'disabled');
    const detailParts = [
      `type=${type}`,
      `status=${status}`,
      item.builtin ? 'builtin' : undefined,
    ].filter(Boolean);

    return {
      id,
      name: item.name,
      description: item.description,
      detail: detailParts.join(', '),
      enabled: item.enabled,
      active: id === activeDatasourceId,
    };
  });
};

const apiDatasourcePickerItems = (
  datasources: Datasource[],
  activeDatasourceId?: string | undefined,
): ResourcePickerItem[] => {
  return datasources.map((datasource) => {
    const enabled = datasource.defaultEnabled !== false;
    const detailParts = [
      `type=${datasource.type}`,
      datasource.connectionStatus ? `status=${datasource.connectionStatus}` : undefined,
      datasource.builtin ? 'builtin' : undefined,
    ].filter(Boolean);

    return {
      id: datasource.id,
      name: datasource.name,
      description: datasource.description,
      detail: detailParts.join(', '),
      enabled,
      active: datasource.id === activeDatasourceId,
    };
  });
};

const localSkillPickerItems = (
  items: WorkspaceConfigItem[],
  activeSkillId?: string | undefined,
): ResourcePickerItem[] => {
  return items.map((item) => {
    const format = item.settings?.packageFormat ?? 'unknown';
    const detailParts = [
      `format=${format}`,
      item.enabled ? 'enabled' : 'disabled',
      item.builtin ? 'builtin' : undefined,
    ].filter(Boolean);

    return {
      id: item.id,
      name: item.name,
      description: item.description,
      detail: detailParts.join(', '),
      enabled: item.enabled,
      active: item.id === activeSkillId,
    };
  });
};

const apiSkillPickerItems = (
  skills: Skill[],
  activeSkillId?: string | undefined,
): ResourcePickerItem[] => {
  return skills.map((skill) => {
    const enabled = skill.defaultEnabled !== false;
    const detailParts = [
      `format=${skill.packageFormat}`,
      skill.validationStatus ? `validation=${skill.validationStatus}` : undefined,
      skill.builtin ? 'builtin' : undefined,
    ].filter(Boolean);

    return {
      id: skill.id,
      name: skill.name,
      description: skill.description,
      detail: detailParts.join(', '),
      enabled,
      active: skill.id === activeSkillId,
    };
  });
};

const findSkillPickerItem = (
  items: ResourcePickerItem[],
  requestedId: string,
): ResourcePickerItem | undefined => {
  return items.find((item) => item.id === requestedId)
    ?? items.find((item) => item.name === requestedId)
    ?? items.find((item) => item.id.toLowerCase() === requestedId.toLowerCase());
};

export const App: React.FC<AppProps> = ({
  client,
  tui,
  configClient,
  onExit,
  datasourceId,
  initialDatasourceId,
  initialResume,
}) => {
  const { suspended, suspending } = useTerminalLifecycle(Boolean(tui));
  const { exit } = useApp();
  const { stdin } = useStdin();
  const { stdout, write: writeToStdout } = useStdout();
  useLayoutEffect(() => installFullscreenCursorCorrection(stdout, () => !suspending.current), [stdout, suspending]);
  const { columns: terminalColumns, rows: terminalRows } = useTerminalSize();
  // Ink 7 renders an exact-height frame without a trailing newline, so the app
  // can safely use the full viewport and keep the status bar on the bottom row.
  const appRows = Math.max(1, terminalRows);
  const workspaceRows = appRows;
  const [state, setState] = useState<TuiAppState>(store.getState());
  const pendingHitl = useRef<{ threadId: string; items: PendingInteraction[] }>({ threadId: '', items: [] });
  const checkpointMessageIds = useRef<{ threadId: string; ids: Set<string> }>({ threadId: '', ids: new Set() });
  // /trace fetchers must keep a stable identity while the session stays the
  // same: RunRecordsView re-fetches the list whenever the list callback
  // changes, and every store notification re-renders this component. Fresh
  // inline closures would cancel and restart the fetch on each streaming
  // update. Keyed on the session client and thread id instead.
  const traceSessionClient = tui?.sessions;
  const traceThreadId = state.threadId;
  const listTraceRecords = useCallback((): Promise<TraceRunSummary[]> => {
    if (!traceSessionClient || !traceThreadId) return Promise.resolve([]);
    return traceSessionClient.listRunTraces(traceThreadId);
  }, [traceSessionClient, traceThreadId]);
  const getTraceRecordDetail = useCallback((runId: string): Promise<TraceRunDetail> => {
    if (!traceSessionClient || !traceThreadId) {
      return Promise.reject(new Error('Session client is unavailable.'));
    }
    return traceSessionClient.getRunTrace(traceThreadId, runId);
  }, [traceSessionClient, traceThreadId]);
  const showPendingHitl = (threadId: string, items: PendingInteraction[]) => {
    const previous = pendingHitl.current;
    pendingHitl.current = { threadId, items };
    const first = items[0];
    if (!first) return;
    if (previous.threadId !== threadId || JSON.stringify(previous.items[0]) !== JSON.stringify(first)) {
      store.finalizeAssistantMessage();
      store.addAssistantMessage([
        first.message, first.options?.length ? `候选：${first.options.join(' / ')}` : '',
        first.validationError ?? '',
      ].filter(Boolean).join('\n'));
      chatAreaRef.current?.scrollToBottom();
    }
    const hint = first.options?.length
      ? '请回答上方问题：上下键选择，Enter 提交；也可直接输入回答。'
      : '请回答上方问题后按 Enter 继续。';
    setCommandNotice({ kind: 'info', message: `${hint}${items.length > 1 ? `（还有 ${items.length - 1} 个问题待回答）` : ''}` });
  };

  const [inputFocused, setInputFocused] = useState(false);
  const [commandNotice, setCommandNotice] = useState<CommandNotice | null>(null);
  const [activeDatasourceId, setActiveDatasourceId] = useState<string | undefined>(
    () => datasourceId
      ?? initialDatasourceId
      ?? (configClient ? undefined : firstEnabledDatasourceId(store.getState())),
  );
  const [activeSkillId, setActiveSkillId] = useState<string | undefined>(
    () => firstEnabledSkillId(store.getState()),
  );
  const [sessionPickerOpen, setSessionPickerOpen] = useState(false);
  const [pickerSessions, setPickerSessions] = useState<SessionListItem[]>([]);
  const [pickerLoading, setPickerLoading] = useState(false);
  const [pickerError, setPickerError] = useState<string | undefined>(undefined);
  const [resumeLoadingSessionId, setResumeLoadingSessionId] = useState<string | null>(null);
  const [contextOpen, setContextOpen] = useState(false);
  const [backendModel, setBackendModel] = useState<Pick<TuiContext, 'model' | 'contextWindow'> | undefined>(tui);
  const [outputsOpen, setOutputsOpen] = useState(false);
  const [statsOpen, setStatsOpen] = useState(false);
  const [traceRecordsOpen, setTraceRecordsOpen] = useState(false);
  const [sessionOutputs, setSessionOutputs] = useState<{ threadId: string; files: DataArtifact[] } | null>(null);
  const [datasourcePickerOpen, setDatasourcePickerOpen] = useState(false);
  const [datasourcePickerItems, setDatasourcePickerItems] = useState<ResourcePickerItem[]>([]);
  const [datasourcePickerLoading, setDatasourcePickerLoading] = useState(false);
  const [datasourcePickerError, setDatasourcePickerError] = useState<string | undefined>(undefined);
  const [datasourcePickerWarning, setDatasourcePickerWarning] = useState<string | undefined>(undefined);
  const [skillPickerOpen, setSkillPickerOpen] = useState(false);
  const [skillPickerItems, setSkillPickerItems] = useState<ResourcePickerItem[]>([]);
  const [skillShortcutItems, setSkillShortcutItems] = useState<ResourcePickerItem[]>(
    () => localSkillPickerItems(store.getState().workspaceConfig.skill, activeSkillId),
  );
  const [skillPickerLoading, setSkillPickerLoading] = useState(false);
  const [skillPickerError, setSkillPickerError] = useState<string | undefined>(undefined);
  const [skillPickerWarning, setSkillPickerWarning] = useState<string | undefined>(undefined);
  const [retryCount, setRetryCount] = useState(0);
  const [controlsHeight, setControlsHeight] = useState(0);
  const [reportedInputBoxRows, setReportedInputBoxRows] = useState<number | null>(
    ENHANCED_INPUT_RESERVED_ROWS + 1,
  );
  const [ctrlCPressedOnce, setCtrlCPressedOnce] = useState(false);
  const [compactMode, setCompactMode] = useState(true);
  const [thoughtExpanded, setThoughtExpanded] = useState(false);
  // The home composer is replaced by the chat composer after the first
  // submit, so the history must live above both component instances.
  const inputHistoryRef = useRef(new CommandHistory());
  const chatAreaRef = useRef<ChatAreaRef>(null);
  const mainControlsRef = useRef<DOMElement | null>(null);
  const ctrlCTimerRef = useRef<NodeJS.Timeout | null>(null);
  const applyChatScrollDeltaRef = useRef<(delta: number) => void>(() => {});
  const startupResumeAttempted = useRef(false);
  const activeDatasourceIdRef = useRef(activeDatasourceId);
  const fullRedrawSignatureRef = useRef<string | null>(null);
  const datasourceSelectionLockedRef = useRef(Boolean(datasourceId));
  const defaultDatasourcePromiseRef = useRef<Promise<string | undefined> | null>(null);
  const queuedPromptsRef = useRef<string[]>([]);
  const drainingQueuedPromptRef = useRef(false);
  const handleAgentQueryRef = useRef<((input: string) => Promise<void>) | null>(null);
  const hitlRefreshRequired = useRef<string | null>(null);
  const runClockRef = useRef<{ runId: string; startedAt: number } | null>(null);
  const stopRequestedRef = useRef<string | null>(null);
  const [queuedPrompts, setQueuedPrompts] = useState<string[]>([]);
  // Queued prompts popped by an interrupt, waiting for the composer to claim
  // them. Held as App state rather than a bump counter: an interrupt that
  // lands while a fullscreen picker has the composer unmounted survives the
  // remount — the composer merges the pending text on mount and acks it,
  // where a remounted signal latch would swallow the bump.
  const [pendingRestoreText, setPendingRestoreText] = useState<string | null>(null);
  const refreshPendingHitl = async (threadId: string, wakeQueue: boolean): Promise<boolean> => {
    if (!tui) return false;
    const runId = store.getState().runId;
    const stillCurrent = () => store.getState().threadId === threadId && store.getState().runId === runId;
    try {
      const session = await tui.sessions.getSession(threadId);
      if (!stillCurrent()) return false;
      // A disconnected stream may still be settling its checkpoint server-side.
      if (session.status === 'running') {
        setCommandNotice({ kind: 'info', message: 'The previous run is still stopping. Try again shortly.' });
        return false;
      }
      showPendingHitl(threadId, session.pendingInteractions);
      if (wakeQueue) {
        hitlRefreshRequired.current = null;
        setQueuedPrompts([...queuedPromptsRef.current]);
      }
      // Manual preflight keeps the queue held until its own RUN_STARTED.
      return true;
    } catch (error) {
      if (stillCurrent()) {
        setCommandNotice({ kind: 'error', message: `Unable to refresh pending questions: ${error instanceof Error ? error.message : String(error)}. Retry your input or use /resume.` });
      }
      return false;
    }
  };
  const modelName = backendModel?.model ?? resolveModelName(state);
  const usage = state.contextUsage;
  const configuredWindow = backendModel?.contextWindow;
  const contextReading = {
    usage,
    limits: usage ? {
      ...usage,
      limitSource: usage.maxInputTokens === configuredWindow?.maxInputTokens
        && (!usage.model || usage.model === modelName) ? configuredWindow?.limitSource : undefined,
    } : configuredWindow,
  };
  const directory = formatDirectory(tui?.home ?? process.env.PWD ?? process.cwd());
  const startup = {
    threadId: state.threadId,
    connectionStatus: state.connectionStatus,
    runStatus: state.runStatus,
    modelName,
    directory,
    datasourceId: activeDatasourceId,
  };
  const visibleMessages = state.messages;
  const isRestoringSession = resumeLoadingSessionId !== null;
  const showLiveActivity = false;
  const isHomeScreen = !contextOpen && visibleMessages.length === 0
    && state.messages.length === 0
    && state.artifacts.length === 0
    && !commandNotice
    && queuedPrompts.length === 0
    && !isRestoringSession
    && !showLiveActivity;
  const transcriptStartup = state.messages.length === 0
    && !commandNotice
    && queuedPrompts.length === 0
    && !isRestoringSession
    ? startup
    : undefined;
  const pickerOpen = sessionPickerOpen || datasourcePickerOpen || skillPickerOpen || outputsOpen
    || contextOpen || statsOpen || traceRecordsOpen;
  const showResumeLoading = isRestoringSession && state.messages.length === 0;
  const fullRedrawSignature = [
    isHomeScreen ? 'home' : 'workspace',
    pickerOpen ? 'picker-open' : 'picker-closed',
    terminalColumns,
    workspaceRows,
    isHomeScreen ? state.connectionStatus : '',
    isHomeScreen ? activeDatasourceId ?? 'no-datasource' : '',
    isHomeScreen ? activeSkillId ?? 'no-skill' : '',
  ].join('\u0000');
  const controlsLayoutKey = [
    'chat',
    isHomeScreen ? 'home' : 'workspace',
    pickerOpen ? 'picker-open' : 'picker-closed',
    commandNotice ? `${commandNotice.kind}:${commandNotice.message}` : 'clean',
    terminalColumns,
    workspaceRows,
    reportedInputBoxRows ?? 'input-unknown',
    queuedPrompts.length,
    state.connectionStatus,
    state.runStatus,
    modelName,
    directory,
    activeDatasourceId ?? 'no-datasource',
    activeSkillId ?? 'no-skill',
  ].join('\u0000');
  const estimatedControlsRowCount = estimateControlsRows({
    commandNotice: false,
    queuedPromptCount: queuedPrompts.length,
    activeTab: 'chat',
    homeScreen: isHomeScreen,
    inputBoxRows: reportedInputBoxRows ?? undefined,
  });
  const controlsRowCountForViewport = Math.max(estimatedControlsRowCount, controlsHeight);
  const scrollableRowCount = availableContentRows(workspaceRows, controlsRowCountForViewport);
  const chatViewportRowCount = scrollableRowCount;
  const inputDisabled = isRestoringSession;
  const pendingInteraction = state.runStatus !== 'running' && pendingHitl.current.threadId === state.threadId
    ? pendingHitl.current.items[0] : undefined;
  const hitlChoices = pendingInteraction?.options?.length ? {
    id: `${state.threadId}:${pendingInteraction.interruptId}`, options: pendingInteraction.options,
    onSelect: (value: string) => { void handleAgentQuery(value); },
  } : undefined;
  const inputCommands = useMemo(
    () => tui ? TUI_COMMANDS : uniqueStrings([
      ...DEFAULT_COMMANDS,
      ...skillShortcutItems.map((item) => `/${item.id}`),
    ]),
    [skillShortcutItems, tui],
  );

  const resolveDefaultDatasourceId = useCallback(async (): Promise<string | undefined> => {
    if (!configClient || datasourceSelectionLockedRef.current || activeDatasourceIdRef.current) {
      return activeDatasourceIdRef.current;
    }

    if (!defaultDatasourcePromiseRef.current) {
      defaultDatasourcePromiseRef.current = configClient.getRunDefaults()
        .then((defaults) => defaults.activeDatasourceId ?? defaults.enabledDatasourceIds[0])
        .then((defaultDatasourceId) => {
          if (
            defaultDatasourceId
            && !datasourceSelectionLockedRef.current
            && !activeDatasourceIdRef.current
          ) {
            activeDatasourceIdRef.current = defaultDatasourceId;
            setActiveDatasourceId(defaultDatasourceId);
          }
          return defaultDatasourceId;
        })
        .catch(() => {
          defaultDatasourcePromiseRef.current = null;
          return undefined;
        });
    }

    await defaultDatasourcePromiseRef.current;
    return activeDatasourceIdRef.current;
  }, [configClient]);

  const requestControlsMeasurement = useCallback((inputBoxRows?: number) => {
    if (typeof inputBoxRows === 'number') {
      const nextRows = Math.max(0, Math.ceil(inputBoxRows));
      setReportedInputBoxRows((current) => (
        current === nextRows ? current : nextRows
      ));
    }
  }, []);

  const clearCtrlCExitTimer = useCallback(() => {
    if (ctrlCTimerRef.current) {
      clearTimeout(ctrlCTimerRef.current);
      ctrlCTimerRef.current = null;
    }
  }, []);

  const armCtrlCExit = useCallback(() => {
    clearCtrlCExitTimer();
    setCtrlCPressedOnce(true);
    ctrlCTimerRef.current = setTimeout(() => {
      setCtrlCPressedOnce(false);
      ctrlCTimerRef.current = null;
    }, CTRL_EXIT_PROMPT_DURATION_MS);
  }, [clearCtrlCExitTimer]);

  const exitApplication = useCallback((reason: AppExitReason = 'exit') => {
    clearCtrlCExitTimer();
    setCtrlCPressedOnce(false);
    if ('dispose' in client && typeof client.dispose === 'function') {
      client.dispose();
    }
    onExit?.(reason);
    exit();
  }, [clearCtrlCExitTimer, client, exit, onExit]);

  const clearQueuedPrompts = useCallback((): void => {
    queuedPromptsRef.current = [];
    setQueuedPrompts([]);
    setPendingRestoreText(null);
  }, []);

  const popAllQueuedPrompts = useCallback((): string | null => {
    const currentPrompts = queuedPromptsRef.current;
    if (currentPrompts.length === 0) return null;
    queuedPromptsRef.current = [];
    setQueuedPrompts([]);
    setCommandNotice(null);
    return currentPrompts.join('\n\n');
  }, []);

  const enqueueAgentQuery = useCallback((input: string): void => {
    const nextPrompts = [...queuedPromptsRef.current, input];
    queuedPromptsRef.current = nextPrompts;
    setQueuedPrompts(nextPrompts);
    store.clearInputBuffer();
    setCommandNotice(null);
  }, []);

  const requestCtrlCExit = useCallback((clearInputDraft?: ClearInputDraft) => {
    if (ctrlCPressedOnce) {
      exitApplication();
      return;
    }

    armCtrlCExit();

    if (sessionPickerOpen) {
      setSessionPickerOpen(false);
      return;
    }

    if (datasourcePickerOpen) {
      setDatasourcePickerOpen(false);
      return;
    }

    if (skillPickerOpen) {
      setSkillPickerOpen(false);
      return;
    }

    if (clearInputDraft?.()) {
      return;
    }
  }, [armCtrlCExit, ctrlCPressedOnce, datasourcePickerOpen, exitApplication, sessionPickerOpen, skillPickerOpen]);

  useLayoutEffect(() => {
    const controlsNode = mainControlsRef.current;
    if (!controlsNode) {
      setControlsHeight((current) => (current === 0 ? current : 0));
      return;
    }

    const nextRows = Math.max(0, Math.ceil(measureElement(controlsNode).height));
    setControlsHeight((current) => (current === nextRows ? current : nextRows));
  }, [controlsLayoutKey]);

  useEffect(() => {
    const previousSignature = fullRedrawSignatureRef.current;
    fullRedrawSignatureRef.current = fullRedrawSignature;

    if (previousSignature !== null && previousSignature !== fullRedrawSignature) {
      writeToStdout(CLEAR_TERMINAL);
    }
  }, [fullRedrawSignature, writeToStdout]);

  useEffect(() => {
    activeDatasourceIdRef.current = activeDatasourceId;
  }, [activeDatasourceId]);

  useEffect(() => {
    void resolveDefaultDatasourceId();
  }, [resolveDefaultDatasourceId]);

  // Trace upgrade: runs that settled with an "unavailable" record (trace file
  // landed after the retry window) get one more reconciliation when the run
  // records view opens. Success swaps the estimate for the authoritative
  // numbers in the summary line and session stats; failure keeps unavailable
  // (reopening the view retries). Read state imperatively: the effect must
  // fire on view toggle, not on every store notification.
  useEffect(() => {
    if (!traceRecordsOpen) return;
    const sessions = tui?.sessions;
    const current = store.getState();
    const threadId = current.threadId;
    if (!sessions || !threadId) return;
    for (const runId of store.pendingTraceUpgrades(threadId)) {
      void sessions.getRunTrace(threadId, runId)
        .then((detail) => {
          store.setTraceRecord(threadId, {
            runId: detail.runId,
            source: 'trace',
            status: detail.status,
            errorMessage: detail.errorMessage ?? undefined,
            durationMs: detail.durationMs,
            model: detail.model ?? undefined,
            usage: detail.usage,
            totals: detail.totals,
          });
        })
        .catch(() => {
          // Still no record: the run stays on its estimate contribution.
        });
    }
  }, [traceRecordsOpen, tui, store]);

  useEffect(() => {
    if (!activeDatasourceId && !configClient) {
      setActiveDatasourceId(firstEnabledDatasourceId(state));
    }
    if (!activeSkillId) {
      setActiveSkillId(firstEnabledSkillId(state));
    }
  }, [activeDatasourceId, activeSkillId, configClient, state.workspaceConfig]);

  const scrollChatBy = (delta: number): void => {
    if (delta === 0) return;
    chatAreaRef.current?.scrollBy(delta);
  };

  const jumpToLatest = (): void => {
    chatAreaRef.current?.scrollToBottom();
  };

  applyChatScrollDeltaRef.current = (delta: number): void => {
    if (delta === 0) return;
    chatAreaRef.current?.scrollBy(delta);
  };

  // Subscribe to state changes
  useEffect(() => {
    const unsubscribe = store.subscribe((newState) => {
      setState(newState);
    });
    return unsubscribe;
  }, []);

  useEffect(() => {
    let cancelled = false;
    const localItems = localSkillPickerItems(state.workspaceConfig.skill, activeSkillId);
    setSkillShortcutItems(localItems);

    if (!configClient) {
      return () => {
        cancelled = true;
      };
    }

    configClient.listSkills()
      .then((skills) => {
        if (!cancelled) {
          setSkillShortcutItems(apiSkillPickerItems(skills, activeSkillId));
        }
      })
      .catch(() => {
        if (!cancelled) {
          setSkillShortcutItems(localItems);
        }
      });

    return () => {
      cancelled = true;
    };
  }, [configClient, state.workspaceConfig.skill, activeSkillId]);

  useEffect(() => {
    // Re-assert after Ink raw-mode setup; ConPTY/Ink can clear modes on start/resize.
    enableMouseTracking(stdout);
    const onResize = () => enableMouseTracking(stdout);
    stdout.on('resize', onResize);

    const decoder = createWheelScrollDecoder();
    let pendingRows = 0;
    let timer: ReturnType<typeof setTimeout> | null = null;

    function schedule(): void {
      if (timer !== null) return;
      timer = setTimeout(flush, SCROLL_FRAME_MS);
    }

    function flush(): void {
      timer = null;

      if (pendingRows === 0) return;
      const direction = Math.sign(pendingRows);
      const rows = Math.min(Math.abs(pendingRows), SCROLL_ROWS_PER_FRAME);
      const delta = direction * rows;

      pendingRows -= delta;
      applyChatScrollDeltaRef.current(delta);

      if (pendingRows !== 0) {
        schedule();
      }
    }

    const onData = (chunk: Buffer | string) => {
      const text = typeof chunk === 'string' ? chunk : chunk.toString('latin1');
      const deltas = decoder.push(text);
      if (deltas.length === 0) return;

      for (const delta of deltas) {
        pendingRows = Math.max(
          -MAX_PENDING_SCROLL_ROWS,
          Math.min(MAX_PENDING_SCROLL_ROWS, pendingRows + delta),
        );
      }

      schedule();
    };

    stdin.prependListener('data', onData);
    return () => {
      stdout.off('resize', onResize);
      stdin.off('data', onData);
      decoder.reset();
      if (timer !== null) {
        clearTimeout(timer);
      }
    };
  }, [stdin, stdout]);

  // Initialize connection monitoring if client supports it
  useEffect(() => {
    if ('startConnectionMonitoring' in client && typeof client.startConnectionMonitoring === 'function') {
      client.startConnectionMonitoring();
    }

    return () => {
      if ('stopConnectionMonitoring' in client && typeof client.stopConnectionMonitoring === 'function') {
        client.stopConnectionMonitoring();
      }
    };
  }, [client]);

  useEffect(() => {
    if (!initialResume?.enabled || startupResumeAttempted.current) return;
    if (state.connectionStatus !== 'connected') return;
    startupResumeAttempted.current = true;
    void restoreHistoricalSession(initialResume.sessionId);
  }, [initialResume?.enabled, initialResume?.sessionId, state.connectionStatus]);

  useEffect(() => () => {
    clearCtrlCExitTimer();
  }, [clearCtrlCExitTimer]);

  async function restoreHistoricalSession(
    requestedSessionId?: string | undefined,
  ): Promise<void> {
    if (store.getState().runStatus === 'running') {
      setResumeLoadingSessionId(null);
      setCommandNotice({
        kind: 'error',
        message: 'Cannot resume another session while a run is active.',
      });
      return;
    }

    if (tui) {
      setResumeLoadingSessionId(requestedSessionId ?? 'latest');
      try {
        const id = requestedSessionId ?? (await tui.sessions.listSessions({ limit: 1 })).sessions[0]?.threadId;
        if (!id) {
          setCommandNotice({ kind: 'info', message: 'No saved sessions yet.' });
          return;
        }
        const session = await tui.sessions.getSession(id);
        clearQueuedPrompts();
        const current = session.model
          ? { model: session.model, contextWindow: session.contextWindow ?? undefined }
          : tui;
        setBackendModel(current);
        const saved = session.contextUsage;
        const contextUsage = saved && saved.model === current.model && current.contextWindow
          && saved.inputTokens != null && saved.inputTokens > 0
          ? { ...saved, ...current.contextWindow, compacting: false }
          : undefined;
        store.restoreSession({ threadId: id, contextUsage, ...restoreMessages(session.messages) });
        checkpointMessageIds.current = { threadId: id, ids: new Set(session.messages.map(message => message.id)) };
        pendingHitl.current = { threadId: id, items: [] };
        hitlRefreshRequired.current = null;
        showPendingHitl(id, session.pendingInteractions);
        if (session.pendingInteractions.length) {
          store.handleLiveRunEvent({ type: 'RUN_FINISHED', metadata: { status: 'waiting_for_input' } });
        }
        chatAreaRef.current?.reset();
        if (!session.pendingInteractions.length) setCommandNotice({ kind: 'info', message: session.notice ?? `Restored: ${session.title}` });
      } catch (error) {
        setCommandNotice({ kind: 'error', message: `Resume failed: ${error instanceof Error ? error.message : String(error)}` });
      } finally {
        setResumeLoadingSessionId(null);
      }
      return;
    }

    setResumeLoadingSessionId(null);
    setCommandNotice({
      kind: 'error',
      message: 'Session resume reads GET /sessions from the connected runtime.',
    });
  }

  async function openSessionPicker(): Promise<void> {
    const sessionClient = tui?.sessions;
    if (store.getState().runStatus === 'running') {
      setCommandNotice({
        kind: 'error',
        message: 'Cannot resume another session while a run is active.',
      });
      return;
    }

    if (!sessionClient) {
      setCommandNotice({
        kind: 'error',
        message: 'Session resume requires a live backend; it is not available in demo mode.',
      });
      return;
    }

    setCommandNotice(null);
    setSessionPickerOpen(true);
    setDatasourcePickerOpen(false);
    setSkillPickerOpen(false);
    setOutputsOpen(false);
    setPickerLoading(true);
    setPickerError(undefined);
    setPickerSessions([]);

    try {
      const response = await sessionClient.listSessions({ limit: 50 });
      setPickerSessions(response.sessions);
    } catch (error) {
      setPickerError(formatSessionApiError(error));
    } finally {
      setPickerLoading(false);
    }
  }

  async function openDatasourcePicker(): Promise<void> {
    setCommandNotice(null);
    setDatasourcePickerOpen(true);
    setSessionPickerOpen(false);
    setSkillPickerOpen(false);
    setOutputsOpen(false);
    setDatasourcePickerLoading(true);
    setDatasourcePickerError(undefined);
    setDatasourcePickerWarning(undefined);
    setDatasourcePickerItems([]);

    const localItems = localDatasourcePickerItems(
      store.getState().workspaceConfig.db,
      activeDatasourceId,
    );

    if (!configClient) {
      setDatasourcePickerItems(localItems);
      setDatasourcePickerLoading(false);
      return;
    }

    try {
      const datasources = await configClient.listDatasources();
      setDatasourcePickerItems(apiDatasourcePickerItems(datasources, activeDatasourceId));
    } catch (error) {
      setDatasourcePickerItems(localItems);
      if (localItems.length > 0) {
        setDatasourcePickerWarning(`Backend datasource list failed: ${formatDatasourceApiError(error)}`);
      } else {
        setDatasourcePickerError(`Failed to load data sources: ${formatDatasourceApiError(error)}`);
      }
    } finally {
      setDatasourcePickerLoading(false);
    }
  }

  async function openSkillPicker(): Promise<void> {
    setCommandNotice(null);
    setSkillPickerOpen(true);
    setSessionPickerOpen(false);
    setDatasourcePickerOpen(false);
    setOutputsOpen(false);
    setSkillPickerLoading(true);
    setSkillPickerError(undefined);
    setSkillPickerWarning(undefined);
    setSkillPickerItems([]);

    const localItems = localSkillPickerItems(
      store.getState().workspaceConfig.skill,
      activeSkillId,
    );

    if (!configClient) {
      setSkillPickerItems(localItems);
      setSkillPickerLoading(false);
      return;
    }

    try {
      const skills = await configClient.listSkills();
      const items = apiSkillPickerItems(skills, activeSkillId);
      setSkillPickerItems(items);
      setSkillShortcutItems(items);
    } catch (error) {
      setSkillPickerItems(localItems);
      setSkillShortcutItems(localItems);
      if (localItems.length > 0) {
        setSkillPickerWarning(`Backend skill list failed: ${formatSkillApiError(error)}`);
      } else {
        setSkillPickerError(`Failed to load skills: ${formatSkillApiError(error)}`);
      }
    } finally {
      setSkillPickerLoading(false);
    }
  }

  async function resolveSkillShortcut(commandName: string): Promise<ResourcePickerItem | undefined> {
    const cachedChoice = findSkillPickerItem(skillShortcutItems, commandName);
    if (cachedChoice) {
      return cachedChoice;
    }

    const localItems = localSkillPickerItems(
      store.getState().workspaceConfig.skill,
      activeSkillId,
    );
    const localChoice = findSkillPickerItem(localItems, commandName);
    if (localChoice) {
      return localChoice;
    }

    if (!configClient) {
      return undefined;
    }

    try {
      const skills = await configClient.listSkills();
      const items = apiSkillPickerItems(skills, activeSkillId);
      setSkillShortcutItems(items);
      return findSkillPickerItem(items, commandName);
    } catch {
      setSkillShortcutItems(localItems);
      return undefined;
    }
  }

  async function executeCommandOrSkillShortcut(
    input: string,
    commandContext: CommandContext,
  ): Promise<CommandResult> {
    const { commandName } = commandProcessor.parseCommand(input);
    if (commandName && !commandProcessor.hasCommand(commandName)) {
      const skill = await resolveSkillShortcut(commandName);
      if (skill) {
        return {
          success: true,
          message: `Skill selected: ${skill.name} (${skill.id})`,
          data: {
            action: 'select_skill',
            skillId: skill.id,
            label: skill.name,
          },
        };
      }
    }

    return commandProcessor.executeCommand(input, commandContext);
  }

  function selectDatasourceForSession(nextDatasourceId: string): void {
    datasourceSelectionLockedRef.current = true;
    activeDatasourceIdRef.current = nextDatasourceId;
    setActiveDatasourceId(nextDatasourceId);

    const currentConfig = store.getState().workspaceConfig;
    let found = false;
    const nextDb = currentConfig.db.map((item) => {
      const itemDatasourceId = datasourceIdForItem(item);
      const selected = item.id === nextDatasourceId || itemDatasourceId === nextDatasourceId;
      if (selected) {
        found = true;
      }
      return { ...item, enabled: selected };
    });

    if (found) {
      const nextConfig = { ...currentConfig, db: nextDb };
      store.setWorkspaceConfig(nextConfig);
      persistWorkspaceConfig(nextConfig);
    }
  }

  function selectSkillForSession(nextSkillId: string): void {
    setActiveSkillId(nextSkillId);

    const currentConfig = store.getState().workspaceConfig;
    let found = false;
    const nextSkills = currentConfig.skill.map((item) => {
      const selected = item.id === nextSkillId;
      if (selected) {
        found = true;
      }
      return { ...item, enabled: selected };
    });

    if (found) {
      const nextConfig = { ...currentConfig, skill: nextSkills };
      store.setWorkspaceConfig(nextConfig);
      persistWorkspaceConfig(nextConfig);
    }
  }

  const clearScreen = (): void => {
    store.clearMessages();
    chatAreaRef.current?.reset();
  };

  const startNewSession = (): void => {
    clearQueuedPrompts();
    store.startNewSession(createThreadId());
    chatAreaRef.current?.reset();
  };

  // Handle global keyboard shortcuts
  useInput((input, key) => {
    if (key.ctrl && input === 'c') {
      if (pickerOpen || !inputFocused) {
        requestCtrlCExit();
      }
      return;
    }

    if (contextOpen && (key.escape || input === 'q')) {
      setContextOpen(false);
      return;
    }
    if (!pickerOpen && key.ctrl && input === 'o') {
      setCompactMode((value) => !value);
      return;
    }

    if (!pickerOpen && key.meta && input.toLowerCase() === 't') {
      setThoughtExpanded((value) => !value);
      return;
    }

    // Chat scroll must work while the composer is focused (the normal state).
    // Otherwise PageUp/PageDown are swallowed by the input box and never scroll.
    // Shift/Ctrl+Arrows are a wheel fallback when ConPTY does not emit mouse events.
    if (!pickerOpen && key.pageUp) {
      scrollChatBy(Math.max(3, Math.floor(chatViewportRowCount * 0.8)));
      return;
    }

    if (!pickerOpen && key.pageDown) {
      scrollChatBy(-Math.max(3, Math.floor(chatViewportRowCount * 0.8)));
      return;
    }

    if (!pickerOpen && (key.shift || key.ctrl) && key.upArrow) {
      scrollChatBy(key.ctrl ? Math.max(3, Math.floor(chatViewportRowCount * 0.8)) : WHEEL_LINES_PER_TICK);
      return;
    }

    if (!pickerOpen && (key.shift || key.ctrl) && key.downArrow) {
      scrollChatBy(-(key.ctrl ? Math.max(3, Math.floor(chatViewportRowCount * 0.8)) : WHEEL_LINES_PER_TICK));
      return;
    }

    // Ignore remaining shortcuts while typing in the input box
    if (pickerOpen || inputFocused) return;

    if (key.home) {
      chatAreaRef.current?.scrollToTop();
      return;
    }

    if (key.end) {
      jumpToLatest();
      return;
    }

    // Ctrl+L - Clear screen (reset chat messages)
    if (key.ctrl && input === 'l') {
      clearScreen();
      return;
    }

    // Ctrl+N - New session (reset and create new thread)
    if (key.ctrl && input === 'n') {
      startNewSession();
      return;
    }

  });

  // Handle user input submission
  const handleSubmit = async (input: string) => {
    if (!input.trim()) return;

    const trimmedInput = input.trim();

    if (commandProcessor.isCommand(trimmedInput)) {
      // Handle command execution
      await handleCommandExecution(trimmedInput);
      return;
    }

    if (store.getState().runStatus === 'running' || drainingQueuedPromptRef.current) {
      enqueueAgentQuery(trimmedInput);
      return;
    }

    // Handle as natural language query to agent
    await handleAgentQuery(trimmedInput);
  };

  const stopActiveRun = async () => {
    const current = store.getState();
    const runId = current.runId;
    if (!tui || current.runStatus !== 'running' || !runId) {
      setCommandNotice({ kind: 'info', message: 'No run is active.' });
      return;
    }
    if (stopRequestedRef.current === runId) return;
    stopRequestedRef.current = runId;
    setCommandNotice({ kind: 'info', message: 'Stopping the current run…' });
    try {
      await tui.sessions.cancelRun(runId);
    } catch (error) {
      if (stopRequestedRef.current === runId) stopRequestedRef.current = null;
      setCommandNotice({
        kind: 'error',
        message: `Stop failed: ${error instanceof Error ? error.message : String(error)}`,
      });
      return;
    }
    const latest = store.getState();
    if (latest.threadId !== current.threadId || latest.runId !== runId) return;
    client.cancelRun?.(runId);
  };

  // Handle command execution
  const handleCommandExecution = async (input: string) => {
    store.clearInputBuffer();
    setCommandNotice(null);

    if (tui) {
      const [command, argument, ...extra] = input.trim().split(/\s+/);
      if (command === '/exit' && !argument) {
        exitApplication('exit');
      } else if (command === '/help' && !argument) {
        setCommandNotice({ kind: 'info', message: '/help · /clear (new conversation) · /stop · /resume [list|latest|id] · /outputs · /context · /stats · /trace · /exit' });
      } else if (command === '/context' && !argument) {
        setContextOpen(true);
      } else if (command === '/stats' && !argument) {
        setStatsOpen(true);
      } else if (command === '/trace' && !argument) {
        setTraceRecordsOpen(true);
      } else if (command === '/outputs' && !argument) {
        const threadId = store.getState().threadId;
        if (!threadId) {
          setSessionOutputs(null);
          setOutputsOpen(true);
          return;
        }
        setCommandNotice({ kind: 'info', message: 'Loading session outputs…' });
        try {
          const files = await tui.sessions.listOutputs(threadId);
          if (store.getState().threadId !== threadId) return;
          setSessionOutputs({ threadId, files });
          setCommandNotice(null);
          setOutputsOpen(true);
        } catch (error) {
          if (store.getState().threadId !== threadId) return;
          setCommandNotice({ kind: 'error', message: `Unable to load outputs: ${error instanceof Error ? error.message : String(error)}` });
        }
      } else if (command === '/clear' && !argument) {
        if (store.getState().runStatus === 'running') {
          setCommandNotice({ kind: 'error', message: 'Wait for the current run to finish before starting a new conversation.' });
        } else {
          clearQueuedPrompts();
          store.startNewSession(createThreadId());
          chatAreaRef.current?.reset();
        }
      } else if (command === '/stop' && !argument) {
        await stopActiveRun();
      } else if (command === '/resume' && extra.length === 0) {
        if (!argument || argument === 'list') await openSessionPicker();
        else await restoreHistoricalSession(argument === 'latest' ? undefined : argument);
      } else {
        setCommandNotice({ kind: 'error', message: 'This command is not supported. Use /help.' });
      }
      return;
    }

    try {
      // Prepare command context
      const currentState = store.getState();
      const commandContext: CommandContext = {
        client,
        ...(configClient ? { configClient } : {}),
        ...(activeDatasourceId ? { datasourceId: activeDatasourceId } : {}),
        ...(activeSkillId ? { activeSkillId } : {}),
        workspaceConfig: currentState.workspaceConfig,
        state: {
          ...(currentState.threadId !== undefined && { threadId: currentState.threadId }),
          messages: currentState.messages,
        },
      };

      // Execute command
      const result = await executeCommandOrSkillShortcut(input, commandContext);

      // Handle command result
      if (result.success) {
        // Check for special actions
        if (result.data && typeof result.data === 'object') {
          const commandData = result.data as {
            action?: string;
            sessionId?: unknown;
            datasourceId?: unknown;
            skillId?: unknown;
          };
          const action = commandData.action;

          if (action === 'clear_history') {
            store.clearMessages();
            chatAreaRef.current?.reset();
          } else if (action === 'reset_session') {
            clearQueuedPrompts();
            store.startNewSession(createThreadId());
            chatAreaRef.current?.reset();
          } else if (action === 'exit_application') {
            exitApplication('exit');
            return;
          } else if (action === 'open_context') {
            setContextOpen(true);
            return;
          } else if (action === 'open_outputs') {
            setOutputsOpen(true);
            return;
          } else if (action === 'open_stats') {
            setStatsOpen(true);
            return;
          } else if (action === 'open_trace_records') {
            setTraceRecordsOpen(true);
            return;
          } else if (action === 'resume_session') {
            const sessionId = typeof commandData.sessionId === 'string'
              ? commandData.sessionId
              : undefined;
            await restoreHistoricalSession(sessionId);
            return;
          } else if (action === 'open_picker' || action === 'list_sessions') {
            await openSessionPicker();
            return;
          } else if (action === 'open_skill_picker') {
            await openSkillPicker();
            return;
          } else if (action === 'open_datasource_picker') {
            await openDatasourcePicker();
            return;
          } else if (action === 'select_datasource') {
            if (typeof commandData.datasourceId === 'string') {
              selectDatasourceForSession(commandData.datasourceId);
            }
          } else if (action === 'select_skill') {
            if (typeof commandData.skillId === 'string') {
              selectSkillForSession(commandData.skillId);
            }
          }
        }

        setCommandNotice({ message: result.message, kind: 'info' });
      } else {
        setCommandNotice({
          message: `Command error: ${result.message}`,
          kind: 'error',
        });
      }
    } catch (error) {
      const errorMessage = error instanceof Error ? error.message : String(error);
      setCommandNotice({
        message: `Command execution failed: ${errorMessage}`,
        kind: 'error',
      });
    }
  };

  // Handle agent query execution
  const handleAgentQuery = async (input: string) => {
    const pendingThreadId = store.getState().threadId;
    if (pendingThreadId && hitlRefreshRequired.current === pendingThreadId) {
      if (!await refreshPendingHitl(pendingThreadId, false)) return;
    }
    const hitl = pendingHitl.current.threadId === store.getState().threadId ? pendingHitl.current.items[0] : undefined;
    const hitlAnswers = hitl ? { [hitl.interruptId]: input } : undefined;
    setCommandNotice(null);
    const resolvedActiveDatasourceId = activeDatasourceId ?? await resolveDefaultDatasourceId();
    store.addUserMessage(input);
    store.clearInputBuffer();
    // Reset after the message enters history so the startup banner no longer
    // contributes to the viewport slice.
    chatAreaRef.current?.scrollToBottom();

    // Prepare stable run input material. Retry attempts should not append
    // duplicate chat messages or send retry UI text back as model history.
    const currentState = store.getState();
    const threadId = currentState.threadId || createThreadId();
    if (!currentState.threadId) {
      store.setThreadId(threadId);
    }

    const messages: AgentMessage[] = currentState.messages.filter(msg => !msg.runSummary).map(msg => ({
      id: msg.id,
      role: msg.role,
      content: getMessageTextContent(msg),  // Extract text from elements
    }));

    const createRunInput = (): RunAgentInput => {
      const runId = `run-${Date.now()}-${Math.random().toString(36).substring(7)}`;
      if (tui) {
        return {
          threadId, runId, messages: hitlAnswers ? [] : messages.filter((message) => message.role === 'user').slice(-1),
          ...(hitlAnswers ? { answers: hitlAnswers } : {}),
          tools: [], context: [], state: {}, forwardedProps: {},
        };
      }
      const runConfig = buildTuiRunConfig(currentState, resolvedActiveDatasourceId, activeSkillId);
      const context: NonNullable<RunAgentInput['context']> = [
        ...(resolvedActiveDatasourceId
          ? [
              {
                description: 'datasource_id',
                value: resolvedActiveDatasourceId,
              },
            ]
          : []),
        {
          description: 'run_config',
          value: JSON.stringify(runConfig),
        },
      ];

      return {
        threadId,
        runId,
        messages,
        tools: [],
        context,
        state: {
          ...(resolvedActiveDatasourceId
            ? {
                datasourceId: resolvedActiveDatasourceId,
                selectedDatasourceId: resolvedActiveDatasourceId,
              }
            : {}),
          runId,
          runStatus: 'running',
          sessionId: threadId,
          run_config: runConfig,
        },
        forwardedProps: {
          ...(resolvedActiveDatasourceId ? { datasourceId: resolvedActiveDatasourceId } : {}),
          run_config: runConfig,
        },
      };
    };

    const runAttempt = async (attempt: number): Promise<void> => {
      const runInput = createRunInput();
      const runId = runInput.runId;
      const acceptedRunIds = new Set<string>([runId]);
      const startedAt = performance.now();
      runClockRef.current = { runId, startedAt };

      // Set run status to running
      store.handleLiveRunEvent({ type: 'RUN_STARTED', runId });
      if (hitlRefreshRequired.current === threadId) hitlRefreshRequired.current = null;

      const isCurrentRun = () => {
        const currentRunId = store.getState().runId;
        return store.getState().threadId === threadId
          && currentRunId !== undefined && acceptedRunIds.has(currentRunId);
      };
      const currentAttemptRunId = () => {
        const currentRunId = store.getState().runId;
        return currentRunId !== undefined && acceptedRunIds.has(currentRunId)
          ? currentRunId
          : runId;
      };
      const shouldHandleRunEvent = (event?: RuntimeEvent) => {
        if (!isCurrentRun()) return false;

        const eventRunId = event ? runIdFromEvent(event) : undefined;
        if (!eventRunId) return true;
        if (acceptedRunIds.has(eventRunId)) return true;
        if (tui) return false;

        // A backend may normalize the run id for resume/canonical identity.
        // While this attempt is still current, treat the first new run id from
        // this stream as an alias so later terminal events are not dropped.
        acceptedRunIds.add(eventRunId);
        return true;
      };
      const storeCurrentRunEvent = (event: RuntimeEvent) => {
        store.handleLiveRunEvent({ ...event, _clientRunId: currentAttemptRunId() });
      };
      const handleCurrentRunEvent = (event: RuntimeEvent) => {
        if (shouldHandleRunEvent(event)) {
          storeCurrentRunEvent(event);
        }
      };
      // Terminal reconciliation: fetch the saved run record once the run has
      // settled. The trace file appears when the root run ends, so retry a
      // few times before declaring it unavailable.
      const scheduleTraceFetch = (settledRunId: string) => {
        const sessions = tui?.sessions;
        if (!sessions) return;
        void (async () => {
          const delays = [0, 1_500, 3_000];
          for (const delay of delays) {
            if (delay > 0) {
              await new Promise((resolve) => setTimeout(resolve, delay));
            }
            // Bail out only when the session itself changed (cleared or
            // switched). A newer turn in the same session must not stop the
            // fetch: the settled run still needs its record to be counted.
            const current = store.getState();
            if (current.threadId !== threadId) return;
            try {
              const detail = await sessions.getRunTrace(threadId, settledRunId);
              const record: LiveTraceRecord = {
                runId: detail.runId,
                source: 'trace',
                status: detail.status,
                errorMessage: detail.errorMessage ?? undefined,
                durationMs: detail.durationMs,
                model: detail.model ?? undefined,
                usage: detail.usage,
                totals: detail.totals,
              };
              store.setTraceRecord(threadId, record);
              return;
            } catch {
              // Retry; the last attempt records "unavailable".
            }
          }
          const latest = store.getState();
          if (latest.threadId === threadId) {
            store.setTraceRecord(threadId, { runId: settledRunId, source: 'unavailable' });
          }
        })();
      };

      if (attempt === 0) {
        store.addAssistantMessage('', true);
      }

      setRetryCount(attempt);
      let receivedText = false;
      let receivedTerminal = false;
      let serverConfirmedCancel = false;
      const streamedMessageIds = new Set<string>();
      // Per-message received text (raw delta join), keyed by the stream's
      // message id. The checkpoint merge compares this against each message's
      // committed content: a strict prefix means the run was cut mid-stream
      // and the missing suffix is appended; equality means already shown.
      const streamedTextById = new Map<string, string>();
      const userMessageId = runInput.messages.filter((message) => message.role === 'user').at(-1)?.id;
      let lastStreamMessageId: string | undefined;
      let addedSnapshotText = false;
      // Raw (unstripped) deltas received this run. The server persists
      // interrupted partial text as the raw delta join, so the checkpoint
      // merge below dedupes against this stream — never the store
      // transcript, whose older turns would swallow fresh short replies.
      let rawStreamedText = '';
      const textBuffer = new AssistantTextStreamBuffer();
      let textFlushTimer: ReturnType<typeof setTimeout> | undefined;

      const applyTextFlush = (flush: AssistantTextFlush | null) => {
        if (!flush || !isCurrentRun()) return;
        if (flush.type === 'text') {
          store.updateAssistantMessage(flush.content, flush.isStreaming);
        } else {
          store.finalizeAssistantMessage();
        }
      };

      const flushTextBuffer = (isStreaming = true) => {
        if (textFlushTimer) {
          clearTimeout(textFlushTimer);
          textFlushTimer = undefined;
        }

        applyTextFlush(textBuffer.flush(isStreaming));
      };

      // After a cancel the server skips its final snapshot, so pull the
      // persisted interrupt results (tool results committed after the last
      // snapshot, and the partial answer text) straight from the checkpoint.
      // Callers run this only after the stream has ended; a server still
      // settling its row reports status "running", so wait that out (bounded)
      // before applying what may be a stale checkpoint.
      const mergeInterruptedCheckpoint = async (): Promise<void> => {
        if (!tui) return;
        try {
          // The refetch is fire-and-forget from the caller's perspective: a
          // newer run, /resume or /clear can take over the store while any
          // await below is in flight, and applying the stale checkpoint then
          // would splice last turn's text and tool results into the new
          // transcript. Re-check the currency after every await. Terminal
          // keeps runId, so isCurrentRun() is the same currency check the
          // streaming loop relies on.
          const fetchIfCurrent = async (): Promise<Awaited<ReturnType<typeof tui.sessions.getSession>> | null> => {
            const result = await tui.sessions.getSession(threadId);
            if (!isCurrentRun()) {
              getLogger().info('Interrupted checkpoint merge skipped: a newer run or session switch took over', { threadId, runId });
              return null;
            }
            return result;
          };
          let session = await fetchIfCurrent();
          if (!session) return;
          // A server still settling its row reports status "running"; wait
          // that out (bounded) so a final-state read does not apply a stale
          // snapshot.
          const settleDeadline = Date.now() + 5000;
          while (session.status === 'running' && Date.now() < settleDeadline) {
            await new Promise((resolve) => setTimeout(resolve, 100));
            const next = await fetchIfCurrent();
            if (!next) return;
            session = next;
          }
          if (session.status === 'running') {
            getLogger().warn('Interrupted checkpoint merge skipped: the server did not settle in time', { threadId, runId });
            return;
          }
          const snapshot = (session.messages ?? []) as Message[];
          flushTextBuffer(false);
          store.reconcileToolResults(restoreMessages(snapshot).toolCalls);
          // Sync pending questions from the same settled snapshot: a cancel
          // between the server's interrupt and the client seeing the event
          // would otherwise leave the question invisible here, and the next
          // plain message 409s against it. Clearing a stale question is the
          // same contract.
          showPendingHitl(threadId, session.pendingInteractions ?? []);
          const previousIds = checkpointMessageIds.current.threadId === threadId
            ? checkpointMessageIds.current.ids
            : new Set<string>();
          const boundary = snapshot.findIndex((message) => message.role === 'user' && message.id === userMessageId);
          if (!hitlAnswers && boundary < 0) {
            // Mirror the snapshot guard: without this turn's boundary the
            // slice below would be the whole transcript, replaying history.
            getLogger().warn('Interrupted checkpoint missing current user boundary', { threadId, runId, userMessageId });
            checkpointMessageIds.current = { threadId, ids: new Set(snapshot.map((message) => message.id)) };
            return;
          }
          const replies = hitlAnswers ? snapshot.filter((message) => !previousIds.has(message.id)) : snapshot.slice(boundary + 1);
          for (const answer of replies) {
            if (answer.role !== 'assistant' || typeof answer.content !== 'string'
              || !answer.content) continue;
            const received = streamedTextById.get(answer.id);
            if (received !== undefined) {
              // This message streamed this run. A strict prefix means the
              // stream was cut: append the missing suffix to the streamed
              // bubble instead of dropping the whole message (or doubling it
              // as a new one).
              if (received === answer.content) continue;
              if (answer.content.startsWith(received)) {
                store.updateAssistantMessage(answer.content, false);
                continue;
              }
              // Mismatched content for a seen id: keep the streamed version
              // and skip the checkpoint copy.
              continue;
            }
            if (streamedMessageIds.has(answer.id)) continue;
            // Unseen message: a fresh reply the stream never delivered. Skip
            // older turns' repeats via this run's raw delta stream only —
            // the transcript holds older turns, whose text must not swallow
            // fresh short replies (and a cut message's full text is NOT a
            // duplicate of its own received prefix).
            if (rawStreamedText && !rawStreamedText.startsWith(answer.content)
              && (rawStreamedText.includes(answer.content) || answer.content.includes(rawStreamedText))) continue;
            streamedMessageIds.add(answer.id);
            store.addAssistantMessage(answer.content, false);
          }
          checkpointMessageIds.current = { threadId, ids: new Set(snapshot.map((message) => message.id)) };
        } catch (error) {
          getLogger().warn('Interrupted checkpoint refetch failed', { threadId, runId, error: String(error) });
        }
      };

      const startNextTextSegment = () => {
        flushTextBuffer();
        textBuffer.markSegmentBoundary();
      };

      const scheduleTextFlush = () => {
        if (textFlushTimer) return;
        textFlushTimer = setTimeout(() => {
          textFlushTimer = undefined;
          flushTextBuffer();
        }, 60);
      };

      try {
        // Stream events from the agent
        for await (const event of client.runAgent(runInput)) {
          const runtimeEvent = event as RuntimeEvent;
          if (!shouldHandleRunEvent(runtimeEvent)) {
            continue;
          }

          // Native child progress belongs beneath its task. Never append a
          // child's text/reasoning or terminal event to the root conversation.
          if (typeof runtimeEvent.subagentRunId === 'string' || runtimeEvent.type?.startsWith('SUBAGENT_')) {
            if (runtimeEvent.type === 'SUBAGENT_STARTED') startNextTextSegment();
            storeCurrentRunEvent(runtimeEvent);
            continue;
          }

          if (runtimeEvent.type === 'CUSTOM' && runtimeEvent.name === 'human_feedback') {
            // Commit any preceding model text before appending the question,
            // so a delayed text flush cannot overwrite the interaction.
            flushTextBuffer(false);
            const values = Array.isArray(runtimeEvent.value) ? runtimeEvent.value : [];
            showPendingHitl(threadId, values.map(value => interaction.parse(value)));
          }
          // Handle specific event types for message streaming
          if (isReasoningStartEvent(runtimeEvent)) {
            flushTextBuffer();
            store.appendReasoningMessage('', true);
          } else if (isReasoningContentEvent(runtimeEvent)) {
            flushTextBuffer();
            const delta = reasoningDeltaFromEvent(runtimeEvent);
            if (delta !== undefined) {
              store.appendReasoningMessage(delta, true);
            }
          } else if (isReasoningEndEvent(runtimeEvent)) {
            flushTextBuffer();
            store.finalizeReasoningMessage();
          } else if (event.type === 'TEXT_MESSAGE_CONTENT' || event.type === 'TEXT_MESSAGE_CHUNK') {
            const delta = (event as { delta?: unknown }).delta;
            if (typeof delta === 'string' && delta) {
              const messageId = typeof runtimeEvent.messageId === 'string' ? runtimeEvent.messageId : undefined;
              if (tui && (addedSnapshotText || (lastStreamMessageId && messageId !== lastStreamMessageId))) {
                startNextTextSegment();
                store.finalizeAssistantMessage();
                store.addAssistantMessage('', true);
                addedSnapshotText = false;
              }
              lastStreamMessageId = messageId;
              if (messageId) {
                streamedMessageIds.add(messageId);
                streamedTextById.set(messageId, (streamedTextById.get(messageId) ?? '') + delta);
              }
              rawStreamedText += delta;
              if (!textBuffer.append(delta)) {
                continue;
              }

              if (!receivedText) {
                store.updateAssistantMessage('', true);
                receivedText = true;
              }
              scheduleTextFlush();
            }
          } else if (event.type === 'TEXT_MESSAGE_END') {
            flushTextBuffer(false);
          } else if (event.type === 'RUN_FINISHED') {
            receivedTerminal = true;
            flushTextBuffer(false);
            store.finalizeReasoningMessage();
            storeCurrentRunEvent(runtimeEvent);
            if (tui) {
              if (!pendingHitl.current.items.length) {
                store.addRunSummary(threadId, runId, 'completed', performance.now() - startedAt);
              }
              // A run that ended waiting for input still produced its own saved
              // record: fetch it too so the pre-answer usage joins the session
              // totals. The resume turn fetches its own record; the task itself
              // (run counts) completes only once, with the resume turn.
              scheduleTraceFetch(runId);
            }
          } else if (event.type === 'RUN_ERROR') {
            if (tui && hitlAnswers) hitlRefreshRequired.current = threadId;
            receivedTerminal = true;
            flushTextBuffer();
            store.finalizeReasoningMessage();
            const message = (event as { message?: unknown }).message;
            const errorMessage = typeof message === 'string' ? message : 'Agent run failed';
            storeCurrentRunEvent(runtimeEvent);

            if (tui && runtimeEvent.code === 'CANCELLED') {
              // The server confirmed /stop: same result as the local stop path below.
              // The checkpoint merge is deferred to stream end: the server
              // persists interrupt results before this terminal, but the row
              // and checkpoint land at EOF — an event-time pull can read a
              // server that is still settling.
              stopRequestedRef.current = null;
              store.finalizeAssistantMessage();
              serverConfirmedCancel = true;
              if (queuedPromptsRef.current.length > 0) restoreQueuedAfterInterrupt();
              store.addRunSummary(threadId, runId, 'interrupted', performance.now() - startedAt);
              scheduleTraceFetch(runId);
              setCommandNotice({
                kind: 'info',
                message: 'Stopped. Partial results were kept; continue below or just type your next message.',
              });
            } else if (tui) {
              const code = typeof runtimeEvent.code === 'string' ? runtimeEvent.code : 'RUN_ERROR';
              getLogger().error('Run failed', { threadId, runId, code, message: errorMessage });
              store.appendToAssistantMessage(`\n\nError [${code}]: ${errorMessage}`);
              store.finalizeAssistantMessage();
              store.addRunSummary(threadId, runId, 'failed', performance.now() - startedAt);
              scheduleTraceFetch(runId);
            } else {
              const classifiedError = classifyError(new Error(errorMessage));
              errorLogger.log(classifiedError, { threadId, runId });
              const friendlyMessage = formatErrorMessage(classifiedError);
              store.updateAssistantMessage(`Error: ${friendlyMessage}`, false);
            }
          } else if (tui && event.type === 'MESSAGES_SNAPSHOT') {
            flushTextBuffer(false);
            // AG-UI result deltas omit LangChain's error status; the authoritative
            // snapshot carries it. Combine it with payload errors using the live
            // result rules, without replacing the streamed text.
            store.reconcileToolResults(restoreMessages(runtimeEvent.messages as Message[]).toolCalls);
            const snapshot = runtimeEvent.messages as Message[];
            const previousIds = checkpointMessageIds.current.threadId === threadId ? checkpointMessageIds.current.ids : new Set<string>();
            const boundary = snapshot.findIndex((message) => message.role === 'user' && message.id === userMessageId);
            checkpointMessageIds.current = { threadId, ids: new Set(snapshot.map(message => message.id)) };
            if (!hitlAnswers && boundary < 0) {
              getLogger().warn('Snapshot missing current user boundary', { threadId, runId, userMessageId });
            } else {
              const replies = hitlAnswers ? snapshot.filter(message => !previousIds.has(message.id)) : snapshot.slice(boundary + 1);
              for (const answer of replies) {
                if (answer.role !== 'assistant' || typeof answer.content !== 'string'
                  || !answer.content || streamedMessageIds.has(answer.id)) continue;
                streamedMessageIds.add(answer.id);
                store.addAssistantMessage(answer.content, false);
                receivedText = true;
                addedSnapshotText = true;
              }
            }
          } else if (isToolCallEvent(runtimeEvent)) {
            startNextTextSegment();
            store.finalizeReasoningMessage();
            storeCurrentRunEvent(runtimeEvent);
          } else {
            // Feed non-text events into the state reducer. Text chunks are
            // rendered through the buffered assistant message path above.
            storeCurrentRunEvent(runtimeEvent);
          }
        }
        flushTextBuffer(false);
        store.finalizeReasoningMessage();
        if (!isCurrentRun()) {
          return;
        }

        // The stream has ended (EOF): the server settles its row and
        // checkpoint at this point, so the interrupt merge now reads final
        // state. An event-time pull raced the server's own settle work.
        // A cancelled HITL answer run also merges: the checkpoint carries the
        // tool results and reply committed after the answer was submitted.
        if (serverConfirmedCancel) {
          await mergeInterruptedCheckpoint();
          if (!isCurrentRun()) {
            return;
          }
        }

        // Ensure run is marked as finished
        const finalState = store.getState();
        if (finalState.runStatus === 'running') {
          if (tui && !receivedTerminal) throw new Error('INCOMPLETE_STREAM: connection ended without a terminal event');
          handleCurrentRunEvent({ type: 'RUN_FINISHED', runId: currentAttemptRunId() });
        }

        // Clear any previous errors on success
        store.setConnectionStatus('connected');
        setRetryCount(0);
      } catch (error) {
        flushTextBuffer();
        store.finalizeReasoningMessage();
        if (!isCurrentRun()) {
          return;
        }

        if (tui && hitlAnswers) hitlRefreshRequired.current = threadId;

        if (tui && stopRequestedRef.current === runId) {
          stopRequestedRef.current = null;
          store.handleLiveRunEvent({
            type: 'RUN_ERROR', runId: currentAttemptRunId(), code: 'CANCELLED', message: 'Stopped',
          });
          // The stream is over here, so the merge reads final state, but it
          // stays fire-and-forget: the summary, notice and queue restore
          // above this line must not wait on the network, and a queued next
          // run may already be dispatched while the refetch is in flight —
          // the currency guard after every await keeps it from splicing in.
          // HITL answer runs merge too: pending questions, tool results and
          // the post-answer reply all come from the one settled snapshot
          // (hitlRefreshRequired keeps its preflight role for retries).
          void mergeInterruptedCheckpoint();
          if (queuedPromptsRef.current.length > 0) restoreQueuedAfterInterrupt();
          store.addRunSummary(threadId, runId, 'interrupted', performance.now() - startedAt);
          scheduleTraceFetch(runId);
          setRetryCount(0);
          setCommandNotice({
            kind: 'info',
            message: 'Stopped. Partial results were kept; continue below or just type your next message.',
          });
          return;
        }

        if (tui) {
          const message = error instanceof Error ? error.message : String(error);
          const code = error instanceof AguiClientError ? error.code : 'TRANSPORT_ERROR';
          store.handleLiveRunEvent({ type: 'RUN_ERROR', runId: currentAttemptRunId(), message });
          getLogger().error('Stream failed', error, { threadId, runId, code, message });
          store.appendToAssistantMessage(`\n\nError [${code}]: ${message}`);
          store.finalizeAssistantMessage();
          store.addRunSummary(threadId, runId,
            error instanceof AguiClientError && error.statusCode !== undefined ? 'failed' : 'interrupted',
            performance.now() - startedAt);
          scheduleTraceFetch(runId);
          setRetryCount(0);
          return;
        }

        // Classify the error
        const classifiedError = classifyError(error);

        // Log the error with context
        errorLogger.log(classifiedError, {
          threadId,
          runId,
          retryCount: attempt,
          activeDatasourceId,
        });

        // Update connection status
        if (classifiedError.category === 'network') {
          store.setConnectionStatus('error', classifiedError.userMessage);
        } else {
          store.setConnectionStatus('connected', classifiedError.userMessage);
        }

        // Format user-friendly error message
        const friendlyMessage = formatErrorMessage(classifiedError);

        // Handle retryable errors
        if (classifiedError.retryable && attempt < 3) {
          const nextAttempt = attempt + 1;
          setRetryCount(nextAttempt);

          // Show retry message in the existing assistant bubble.
          store.updateAssistantMessage(
            `${friendlyMessage}\n\nRetrying (${nextAttempt}/3)...`,
            true,
          );

          await new Promise(resolve => setTimeout(resolve, 2000 * nextAttempt));
          await runAttempt(nextAttempt);
        } else {
          // Non-retryable or max retries reached
          store.handleLiveRunEvent({
            type: 'RUN_ERROR',
            runId: currentAttemptRunId(),
            message: friendlyMessage,
            _clientRunId: currentAttemptRunId(),
          });

          // Add error message to chat with category indicator
          const categoryEmoji = {
            network: '🌐',
            config: '⚙️',
            api: '🔌',
            validation: '✏️',
            stream: '📡',
            unknown: '❓',
          }[classifiedError.category];

          store.updateAssistantMessage(
            `${categoryEmoji} ${friendlyMessage}`,
            false,
          );
          setRetryCount(0);
        }
      } finally {
        if (tui && hitlAnswers && isCurrentRun() && hitlRefreshRequired.current === threadId) {
          await refreshPendingHitl(threadId, true);
        }
      }
    };

    await runAttempt(0);
  };

  useEffect(() => {
    handleAgentQueryRef.current = handleAgentQuery;
  });

  useEffect(() => {
    if (drainingQueuedPromptRef.current) return;
    if (isRestoringSession || state.runStatus === 'running') return;
    if (hitlRefreshRequired.current === state.threadId) return;
    if (pendingHitl.current.threadId === state.threadId && pendingHitl.current.items.length) return;

    const runQueuedPrompt = handleAgentQueryRef.current;
    if (!runQueuedPrompt) return;

    const [nextPrompt, ...remainingPrompts] = queuedPromptsRef.current;
    if (!nextPrompt) return;

    queuedPromptsRef.current = remainingPrompts;
    setQueuedPrompts(remainingPrompts);
    setCommandNotice(null);

    drainingQueuedPromptRef.current = true;
    void (async () => {
      try {
        await runQueuedPrompt(nextPrompt);
      } finally {
        drainingQueuedPromptRef.current = false;
        if (queuedPromptsRef.current.length > 0 && store.getState().runStatus !== 'running'
          && hitlRefreshRequired.current !== store.getState().threadId
          && !(pendingHitl.current.threadId === store.getState().threadId && pendingHitl.current.items.length)) {
          setQueuedPrompts([...queuedPromptsRef.current]);
        }
      }
    })();
  }, [isRestoringSession, queuedPrompts, state.runStatus, state.threadId]);

  // Handle input change (no-op - InputBox manages its own local state)
  const handleInputChange = (value: string) => {
    // InputBox manages its own state, we don't need to sync to store on every keystroke
    // This avoids unnecessary re-renders and flickering
  };

  // Esc while a run streams interrupts it; popovers keep their own Esc first.
  const handleComposerEscape = () => {
    if (store.getState().runStatus !== 'running') {
      return false;
    }
    void stopActiveRun();
    return true;
  };

  // A user interrupt hands control back: the queue is popped here and held
  // for the composer to claim (see pendingRestoreText above) instead of the
  // queue drain dispatching the prompts over the fresh interrupt.
  const restoreQueuedAfterInterrupt = () => {
    setPendingRestoreText(popAllQueuedPrompts());
  };
  const consumePendingRestore = useCallback(() => {
    setPendingRestoreText(null);
  }, []);

  const visibleArtifacts = state.artifacts;
  const outputArtifacts = tui
    ? (sessionOutputs && sessionOutputs.threadId === state.threadId ? sessionOutputs.files : [])
    : visibleArtifacts;
  const liveActivity = state.runStatus === 'running'
    ? {
        plan: state.plan,
        toolCalls: state.toolCalls.slice(-2),
        events: [],
      }
    : {
        plan: [],
        toolCalls: [],
        events: [],
      };
  const chatPaneColumns = terminalColumns;

  return (
    <Box flexDirection="column" height={appRows} width={terminalColumns} overflowY="hidden">
      <Box flexDirection="column" height={workspaceRows} width={terminalColumns} overflowY="hidden">
        {sessionPickerOpen ? (
        <Box
          flexDirection="column"
          height={workspaceRows}
          width={terminalColumns}
          overflowY="hidden"
          paddingX={1}
        >
          <SessionPicker
            sessions={pickerSessions}
            loading={pickerLoading}
            error={pickerError}
            columns={Math.max(20, terminalColumns - 2)}
            rows={workspaceRows}
            onSelect={(sessionId) => {
              setResumeLoadingSessionId(sessionId);
              setSessionPickerOpen(false);
              void restoreHistoricalSession(sessionId);
            }}
            onCancel={() => {
              setSessionPickerOpen(false);
            }}
          />
        </Box>
      ) : datasourcePickerOpen ? (
        <Box
          flexDirection="column"
          height={workspaceRows}
          width={terminalColumns}
          overflowY="hidden"
          paddingX={1}
        >
          <ResourcePicker
            title="Select a data source"
            items={datasourcePickerItems}
            loading={datasourcePickerLoading}
            error={datasourcePickerError}
            warning={datasourcePickerWarning}
            columns={Math.max(20, terminalColumns - 2)}
            rows={workspaceRows}
            emptyMessage="No data sources configured."
            onSelect={(item) => {
              setDatasourcePickerOpen(false);
              selectDatasourceForSession(item.id);
              setCommandNotice({
                kind: 'info',
                message: `Datasource selected: ${item.name} (${item.id}).`,
              });
            }}
            onCancel={() => {
              setDatasourcePickerOpen(false);
            }}
          />
        </Box>
      ) : skillPickerOpen ? (
        <Box
          flexDirection="column"
          height={workspaceRows}
          width={terminalColumns}
          overflowY="hidden"
          paddingX={1}
        >
          <ResourcePicker
            title="Select a skill"
            items={skillPickerItems}
            loading={skillPickerLoading}
            error={skillPickerError}
            warning={skillPickerWarning}
            emptyMessage="No skills configured."
            onSelect={(item) => {
              setSkillPickerOpen(false);
              selectSkillForSession(item.id);
              setCommandNotice({
                kind: 'info',
                message: `Skill selected: ${item.name} (${item.id}).`,
              });
            }}
            onCancel={() => {
              setSkillPickerOpen(false);
            }}
          />
        </Box>
      ) : outputsOpen ? (
        <Box
          flexDirection="column"
          height={workspaceRows}
          width={terminalColumns}
          overflowY="hidden"
          paddingX={1}
        >
          <OutputsScreen
            artifacts={outputArtifacts}
            events={state.events}
            columns={Math.max(20, terminalColumns - 2)}
            rows={workspaceRows}
            fetchArtifactPreview={
              tui && sessionOutputs
                ? (path) => tui.sessions.getOutputPreview(sessionOutputs.threadId, path)
                : configClient
                ? (artifactId) => configClient.getArtifactPreview(artifactId)
                : undefined
            }
            fetchArtifactContent={
              configClient
                ? (artifactId) => configClient.getArtifactContent(artifactId)
                : undefined
            }
            downloadArtifact={
              tui && sessionOutputs && sessionOutputs.threadId === state.threadId
                ? (artifactId, destPath, overwrite, signal) =>
                    tui.sessions.downloadOutput(sessionOutputs.threadId, artifactId, destPath, {
                      overwrite,
                      signal,
                    })
                : undefined
            }
            onCancel={() => {
              setOutputsOpen(false);
            }}
          />
        </Box>
      ) : statsOpen ? (
        <StatsScreen
          stats={selectCurrentRunStats(store.getState())}
          session={store.getState().sessionStats}
          columns={Math.max(20, terminalColumns - 2)}
          rows={workspaceRows}
          onCancel={() => {
            setStatsOpen(false);
          }}
        />
      ) : traceRecordsOpen ? (
        <RunRecordsView
          columns={Math.max(20, terminalColumns - 2)}
          rows={workspaceRows}
          list={listTraceRecords}
          detail={getTraceRecordDetail}
          onCancel={() => {
            setTraceRecordsOpen(false);
          }}
        />
      ) : (
        <WorkspaceFrame
          rows={workspaceRows}
          columns={terminalColumns}
          scrollableRows={scrollableRowCount}
          scrollable={
            <Box
              key={isHomeScreen ? 'home-scrollable' : 'chat-scrollable'}
              flexDirection="row"
              height={scrollableRowCount}
              width={chatPaneColumns}
              flexShrink={0}
              overflowY="hidden"
            >
              {isHomeScreen ? (
                  <Box
                    flexDirection="column"
                    height={scrollableRowCount}
                    width="100%"
                    flexShrink={0}
                    overflowY="hidden"
                  >
                    <HomeSplash
                      mounts={tui?.mounts}
                      rows={scrollableRowCount}
                      columns={chatPaneColumns}
                      startup={startup}
                      canResume={Boolean(configClient || tui)}
                      localAgent={Boolean(tui)}
                      input={(promptWidth) => (
                        <EnhancedInputBox
                          onChange={handleInputChange}
                          onSubmit={handleSubmit}
                          onFocusChange={setInputFocused}
                          onClearScreen={clearScreen}
                          onNewSession={startNewSession}
                          onExitRequest={requestCtrlCExit}
                          ctrlCExitPending={ctrlCPressedOnce}
                          notice={commandNotice}
                          choices={hitlChoices}
                          connectionStatus={state.connectionStatus}
                          cursorActive={!pickerOpen && !suspended}
                          disabled={inputDisabled}
                          commands={inputCommands}
                          restrictCommands={Boolean(tui)}
                          hideDatasource={Boolean(tui)}
                          placeholder={tui ? 'Ask a question… "Summarize 1, 2, 3"' : undefined}
                          contextReading={tui ? contextReading : undefined}
                          modelName={modelName}
                          directory={directory}
                          datasourceId={activeDatasourceId}
                          runStatus={state.runStatus}
                          inputWidth={promptWidth}
                          history={inputHistoryRef.current}
                          onShortcut={(shortcut) => {
                            if (shortcut === '1') {
                              void handleSubmit(tui ? 'Summarize the numbers 1, 2, 3.' : 'Show tables');
                              return true;
                            }
                            if (shortcut === '2' && (configClient || tui)) {
                              void handleCommandExecution('/resume latest');
                              return true;
                            }
                            return false;
                          }}
                          onEscape={handleComposerEscape}
                          restoreText={pendingRestoreText}
                          onRestoreConsumed={consumePendingRestore}
                          onRestoreQueuedMessages={popAllQueuedPrompts}
                        />
                      )}
                    />
                  </Box>
              ) : showResumeLoading ? (
                  <Box
                    flexDirection="column"
                    flexGrow={1}
                    paddingX={1}
                    overflowY="hidden"
                    justifyContent="center"
                  >
                    <Text color={inkColors.accent}>
                      {resumeLoadingSessionId === 'latest'
                        ? 'Loading latest session...'
                        : 'Loading selected session...'}
                    </Text>
                  </Box>
              ) : (
                  <>
                    <Box
                      flexDirection="column"
                      width={showLiveActivity ? '70%' : chatPaneColumns}
                      height={scrollableRowCount}
                      flexShrink={0}
                      paddingX={2}
                      overflowY="hidden"
                    >
                      {contextOpen ? (
                        <ContextDetails reading={contextReading} model={modelName} />
                      ) : (
                        <ChatArea
                          ref={chatAreaRef}
                          messages={visibleMessages}
                          artifacts={visibleArtifacts}
                          totalMessageCount={state.messages.length}
                          toolCalls={state.toolCalls}
                          viewportRows={chatViewportRowCount}
                          columns={chatPaneColumns}
                          startup={transcriptStartup}
                          compactMode={compactMode}
                          thoughtExpanded={thoughtExpanded}
                          runStartedAt={state.runStatus === 'running' ? runClockRef.current?.startedAt : undefined}
                          runTokens={state.tokenUsage}
                        />
                      )}
                    </Box>

                    {showLiveActivity && (
                      <Box
                        flexDirection="column"
                        width="30%"
                        borderStyle="single"
                        borderColor={inkColors.border}
                        paddingX={1}
                      >
                        <ActivityPanel
                          plan={liveActivity.plan}
                          toolCalls={liveActivity.toolCalls}
                          events={liveActivity.events}
                        />
                      </Box>
                    )}
                  </>
              )}
            </Box>
          }
          bottom={
            <Box ref={mainControlsRef} flexDirection="column" flexShrink={0}>
              {queuedPrompts.length > 0 && (
                <QueuedPromptDisplay prompts={queuedPrompts} />
              )}

              {!isHomeScreen && (
                <EnhancedInputBox
                  onChange={handleInputChange}
                  onSubmit={handleSubmit}
                  onFocusChange={setInputFocused}
                  onClearScreen={clearScreen}
                  onNewSession={startNewSession}
                  onExitRequest={requestCtrlCExit}
                  ctrlCExitPending={ctrlCPressedOnce}
                  notice={commandNotice}
                  choices={hitlChoices}
                  connectionStatus={state.connectionStatus}
                  cursorActive={!pickerOpen && !suspended}
                  onLayoutChange={requestControlsMeasurement}
                  disabled={inputDisabled}
                  commands={inputCommands}
                  restrictCommands={Boolean(tui)}
                  hideDatasource={Boolean(tui)}
                  placeholder={tui ? 'Ask a question… "Summarize 1, 2, 3"' : undefined}
                  contextReading={tui ? contextReading : undefined}
                  modelName={modelName}
                  directory={directory}
                  datasourceId={activeDatasourceId}
                  runStatus={state.runStatus}
                  inputWidth={chatPaneColumns}
                  history={inputHistoryRef.current}
                  onEscape={handleComposerEscape}
                  restoreText={pendingRestoreText}
                  onRestoreConsumed={consumePendingRestore}
                  onRestoreQueuedMessages={popAllQueuedPrompts}
                />
              )}

            </Box>
          }
        />
        )}
      </Box>
    </Box>
  );
};
