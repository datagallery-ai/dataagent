import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { Box, Text, useInput, usePaste, useStdin, useCursor, useBoxMetrics, type DOMElement, type Key } from 'ink';
import { textWidth } from '../text-width.js';
import { StatusBar, type ContextReading } from '../StatusBar.js';
import { useTerminalSize } from '../use-terminal-size.js';
import type { ConnectionStatus, LiveRunStatus } from '../../state/index.js';
import { isMouseInput } from '../../input/mouse-wheel.js';
import { CommandCompletion, CommandHistory, DEFAULT_COMMANDS } from '../keybindings.js';
import { inkColors } from '../theme.js';
import { TextBuffer, cpLen, cpSlice, toCodePoints } from './text-buffer.js';
import {
  SlashCommandPopover,
  filterSlashCommands,
} from '../SlashCommandPopover.js';
import { commandProcessor } from '../../commands/CommandProcessor.js';

interface EnhancedInputBoxProps {
  contextReading?: ContextReading | undefined;
  value?: string;
  onChange: (value: string) => void;
  onSubmit: (value: string) => void;
  onFocusChange?: (focused: boolean) => void;
  onClearScreen?: () => void;
  onNewSession?: () => void;
  onExitRequest?: (clearInputDraft: () => boolean) => void;
  /** Queued prompts popped by an interrupt; the composer merges this text into the input and acks it via onRestoreConsumed. */
  restoreText?: string | null;
  /** Pull the queued prompts into the input on demand (Esc / Up at the top of the buffer). */
  onRestoreQueuedMessages?: () => string | null;
  ctrlCExitPending?: boolean | undefined;
  notice?: { message: string; kind: 'info' | 'error' } | null | undefined;
  choices?: { id: string; options: readonly string[]; onSelect?: (value: string) => void } | undefined;
  cursorActive?: boolean | undefined;
  connectionStatus?: ConnectionStatus | undefined;
  onLayoutChange?: (rows: number) => void;
  disabled?: boolean;
  commands?: string[];
  restrictCommands?: boolean | undefined;
  hideDatasource?: boolean | undefined;
  placeholder?: string | undefined;
  modelName?: string | undefined;
  datasourceId?: string | undefined;
  directory?: string | undefined;
  /** Live run state; "running" appends the Esc-to-stop hint to the StatusBar. */
  runStatus?: LiveRunStatus | undefined;
  inputWidth?: number | undefined;
  history?: CommandHistory | undefined;
  onShortcut?: ((input: string) => boolean) | undefined;
  /** Return true when the Escape key was consumed (e.g. interrupt a running task). */
  onEscape?: (() => boolean) | undefined;
  /** Called once after restoreText has been merged into the input buffer. */
  onRestoreConsumed?: () => void;
}

const MAX_INPUT_VIEWPORT_HEIGHT = 6;
const MAX_CHOICE_VIEWPORT_ROWS = 4;
const LARGE_PASTE_CHAR_THRESHOLD = 1000;
const LARGE_PASTE_LINE_THRESHOLD = 10;

function inputBoxRowsFor(renderedInputRows: number): number {
  // Input rows plus one row of breathing room above and below.
  return Math.max(1, renderedInputRows) + 2;
}

export const ENHANCED_INPUT_RESERVED_ROWS = inputBoxRowsFor(1);

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function isModifiedReturn(key: Key): boolean {
  return key.return && (key.shift || key.ctrl || key.meta || key.super);
}

function isPlainReturn(key: Key): boolean {
  return key.return && !key.shift && !key.ctrl && !key.meta && !key.super;
}

function isNavigationKey(key: Key): boolean {
  return (
    key.upArrow ||
    key.downArrow ||
    key.leftArrow ||
    key.rightArrow ||
    key.pageUp ||
    key.pageDown ||
    key.home ||
    key.end
  );
}

function rawBackspaceCount(input: string): number {
  if (!input) return 0;
  let count = 0;
  for (const char of input) {
    if (char !== '\x7f' && char !== '\b') {
      return 0;
    }
    count++;
  }
  return count;
}

function isLikelyPaste(input: string, key: Key): boolean {
  if (
    !input
    || rawBackspaceCount(input) > 0
    || key.return
    || key.backspace
    || key.delete
    || key.escape
    || isNavigationKey(key)
  ) {
    return false;
  }
  return input.includes('\n') || cpLen(input) > LARGE_PASTE_CHAR_THRESHOLD;
}

function isPrintableInput(input: string, key: Key): boolean {
  if (!input || key.ctrl || key.meta || key.super || key.escape || isNavigationKey(key)) {
    return false;
  }
  if (key.return || key.backspace || key.delete || key.tab) {
    return false;
  }
  if (rawBackspaceCount(input) > 0) {
    return false;
  }
  for (const char of toCodePoints(input)) {
    const code = char.codePointAt(0);
    if (code === undefined) return false;
    if (code <= 0x1f || code === 0x7f || (code >= 0x80 && code <= 0x9f)) {
      return false;
    }
  }
  return true;
}

export interface InputLineFragment {
  text: string;
  isPastePlaceholder: boolean;
  hasCursor: boolean;
}

export function inputLineFragments(
  lineText: string,
  cursorPos: number | null,
): InputLineFragment[] {
  const chars = toCodePoints(lineText);
  const placeholderMask = Array.from({ length: chars.length }, () => false);

  for (const match of lineText.matchAll(/\[Pasted Content \d+ chars\](?: #\d+)?/g)) {
    const start = cpLen(lineText.slice(0, match.index));
    const end = start + cpLen(match[0]);
    placeholderMask.fill(true, start, end);
  }

  const fragments: InputLineFragment[] = [];
  chars.forEach((char, index) => {
    const isPastePlaceholder = placeholderMask[index] ?? false;
    const hasCursor = cursorPos === index;
    const previous = fragments.at(-1);
    if (
      previous
      && previous.isPastePlaceholder === isPastePlaceholder
      && previous.hasCursor === hasCursor
    ) {
      previous.text += char;
      return;
    }
    fragments.push({ text: char, isPastePlaceholder, hasCursor });
  });
  return fragments;
}

export const EnhancedInputBox: React.FC<EnhancedInputBoxProps> = ({
  value,
  onChange,
  onSubmit,
  onFocusChange,
  onClearScreen,
  onNewSession,
  onExitRequest,
  onRestoreQueuedMessages,
  ctrlCExitPending = false,
  notice,
  choices,
  cursorActive = true,
  connectionStatus = 'connected',
  onLayoutChange,
  disabled = false,
  commands = DEFAULT_COMMANDS,
  restrictCommands = false,
  hideDatasource = false,
  placeholder = 'Ask about your data... "Show tables"',
  modelName,
  contextReading,
  datasourceId,
  directory,
  runStatus = 'idle',
  inputWidth,
  history,
  onShortcut,
  onEscape,
  restoreText,
  onRestoreConsumed,
}) => {
  const [, forceRender] = useState(0);
  const [completionHint, setCompletionHint] = useState('');
  const [showSlashPopover, setShowSlashPopover] = useState(false);
  const [slashPopoverActiveIndex, setSlashPopoverActiveIndex] = useState(0);
  const pendingPastesRef = useRef<Map<string, string>>(new Map());
  const activePlaceholderIds = useRef<Map<number, Set<number>>>(new Map());
  const localHistoryRef = useRef(new CommandHistory());
  const commandHistory = history ?? localHistoryRef.current;
  const completionRef = useRef(new CommandCompletion(commands));
  const { isRawModeSupported } = useStdin();
  const { columns: fallbackWidth, rows: terminalRows } = useTerminalSize();
  const composerWidth = Math.max(8, Math.floor(inputWidth ?? fallbackWidth) - 4);
  // Prompt and horizontal padding, plus one cell for the real cursor.
  const visualWidth = Math.max(1, composerWidth - 5);
  const maxInputRows = Math.max(1, Math.min(MAX_INPUT_VIEWPORT_HEIGHT, Math.floor(terminalRows / 3)));
  const bufferRef = useRef<TextBuffer>(new TextBuffer('', 1, visualWidth));
  const buffer = bufferRef.current;
  const choiceSelectionRef = useRef<{ id: string; index: number } | undefined>(undefined);
  const choiceCount = choices?.options.length ?? 0;
  const choiceRows = Math.min(choiceCount, MAX_CHOICE_VIEWPORT_ROWS);
  const selectedChoice = choices && choiceSelectionRef.current?.id === choices.id
    ? Math.min(choiceSelectionRef.current.index, choiceCount - 1) : -1;
  const inputIsActive = isRawModeSupported && cursorActive && !disabled;
  const inputRef = useRef<DOMElement>(null);
  useBoxMetrics(inputRef);
  const { setCursorPosition } = useCursor();
  const [inputOrigin, setInputOrigin] = useState<{ x: number; y: number }>();

  // Include ancestors: the same composer lives in the home and chat dock.
  useLayoutEffect(() => {
    let node = inputRef.current;
    if (!node) return;
    let x = 0;
    let y = 0;
    while (node) {
      const layout = node.yogaNode?.getComputedLayout();
      x += layout?.left ?? 0;
      y += layout?.top ?? 0;
      node = node.parentNode ?? null;
    }
    setInputOrigin((previous) => previous?.x === x && previous?.y === y ? previous : { x, y });
  });

  const availableCommands = React.useMemo(() => commandProcessor.getCommands().filter(
    (command) => !restrictCommands || commands.includes(`/${command.name.replace(/^\//, '')}`),
  ), [commands, restrictCommands]);

  const accent = disabled ? inkColors.muted : inkColors.text;

  const redraw = useCallback(() => {
    forceRender((version) => version + 1);
  }, []);

  const lastReportedLayoutRows = useRef<number | null>(null);
  const reportLayoutRows = useCallback((rows: number) => {
    if (lastReportedLayoutRows.current === rows) return;
    lastReportedLayoutRows.current = rows;
    onLayoutChange?.(rows);
  }, [onLayoutChange]);

  const setPendingPaste = useCallback((placeholderText: string, pasted: string) => {
    pendingPastesRef.current.set(placeholderText, pasted);
  }, []);

  const clearPendingPastes = useCallback(() => {
    pendingPastesRef.current.clear();
    activePlaceholderIds.current.clear();
  }, []);

  const resetCompletion = useCallback(() => {
    completionRef.current.reset();
    setCompletionHint('');
  }, []);

  const updateCompletionHint = useCallback((text: string) => {
    const completions = completionRef.current.getCompletions(text);
    if (completions.length > 0) {
      setCompletionHint(
        `Tab: ${completions.slice(0, 3).join(', ')}${completions.length > 3 ? '...' : ''}`,
      );
    } else {
      setCompletionHint('');
    }
  }, []);

  const getSlashQuery = useCallback((): string | undefined => {
    if (!commandProcessor.isCommand(buffer.text)) return undefined;
    return buffer.text.match(/^\/([^\s]*)$/u)?.[1];
  }, [buffer]);

  const getFilteredCommands = useCallback(() => (
    filterSlashCommands(availableCommands, getSlashQuery() ?? '')
  ), [availableCommands, getSlashQuery]);

  const hint = ctrlCExitPending ? 'Press Ctrl+C again to exit.'
    : (notice?.message ?? (!disabled && choiceCount > 0
      ? '上下键选择，Enter 提交；也可直接输入回答。'
      : !disabled && !showSlashPopover ? completionHint : '')).replace(/\s*[\r\n]+\s*/g, ' ');
  const currentLayoutRows = useCallback(() => (
    inputBoxRowsFor(Math.min(maxInputRows, buffer.allVisualLines.length))
      + (modelName ? 1 : 0) + (hint ? 1 : 0)
      + choiceRows
  ), [buffer, maxInputRows, modelName, hint, choiceRows]);

  const syncChange = useCallback(() => {
    onChange(buffer.text);
    reportLayoutRows(currentLayoutRows());
    redraw();
  }, [buffer, currentLayoutRows, onChange, redraw, reportLayoutRows]);

  const selectSlashCommand = useCallback((index: number) => {
    const filtered = getFilteredCommands();
    const cmd = filtered[index];
    if (cmd) {
      buffer.setText(`/${cmd.name} `);
      buffer.move('end');
      setShowSlashPopover(false);
      setSlashPopoverActiveIndex(0);
      resetCompletion();
      syncChange();
    }
  }, [buffer, getFilteredCommands, resetCompletion, syncChange]);

  useEffect(() => {
    if (getSlashQuery() !== undefined && !disabled) {
      setShowSlashPopover(true);
      setSlashPopoverActiveIndex(0);
    } else {
      setShowSlashPopover(false);
    }
  }, [buffer.text, disabled, getSlashQuery]);

  const parsePlaceholder = useCallback(
    (placeholderText: string): { charCount: number; id: number } | null => {
      const match = placeholderText.match(/^\[Pasted Content (\d+) chars\](?: #(\d+))?$/);
      if (!match) return null;
      const charCount = Number.parseInt(match[1]!, 10);
      const id = match[2] ? Number.parseInt(match[2], 10) : 1;
      return { charCount, id };
    },
    [],
  );

  const freePlaceholderId = useCallback((charCount: number, id: number) => {
    const activeIds = activePlaceholderIds.current.get(charCount);
    if (!activeIds) return;
    activeIds.delete(id);
    if (activeIds.size === 0) {
      activePlaceholderIds.current.delete(charCount);
    }
  }, []);

  const nextLargePastePlaceholder = useCallback((charCount: number): string => {
    const activeIds = activePlaceholderIds.current.get(charCount) ?? new Set<number>();
    let id = 1;
    while (activeIds.has(id)) {
      id++;
    }
    activeIds.add(id);
    activePlaceholderIds.current.set(charCount, activeIds);

    const base = `[Pasted Content ${charCount} chars]`;
    return id === 1 ? base : `${base} #${id}`;
  }, []);

  const expandPendingPastes = useCallback((text: string): string => {
    if (pendingPastesRef.current.size === 0) {
      return text;
    }

    const placeholders = Array.from(pendingPastesRef.current.keys()).sort(
      (a, b) => b.length - a.length,
    );
    const regex = new RegExp(placeholders.map(escapeRegExp).join('|'), 'g');
    return text.replace(
      regex,
      (matchedPlaceholder) => pendingPastesRef.current.get(matchedPlaceholder) ?? matchedPlaceholder,
    );
  }, []);

  const submitText = useCallback((rawText: string, submit = onSubmit) => {
    const finalValue = expandPendingPastes(rawText);
    if (!finalValue.trim()) {
      return;
    }
    if (disabled && !commandProcessor.isCommand(finalValue)) {
      return;
    }

    choiceSelectionRef.current = undefined;
    commandHistory.add(finalValue);
    commandHistory.reset();
    completionRef.current.reset();
    clearPendingPastes();
    setCompletionHint('');
    buffer.setText('');
    onChange('');
    reportLayoutRows(currentLayoutRows());
    redraw();
    submit(finalValue);
  }, [
    buffer,
    clearPendingPastes,
    commandHistory,
    currentLayoutRows,
    disabled,
    expandPendingPastes,
    onChange,
    onSubmit,
    redraw,
    reportLayoutRows,
  ]);

  const submitBuffer = useCallback(() => {
    submitText(buffer.text);
  }, [buffer, submitText]);

  const submitSlashCommand = useCallback((index: number) => {
    const command = getFilteredCommands()[index];
    if (!command) return;
    setShowSlashPopover(false);
    setSlashPopoverActiveIndex(0);
    submitText(`/${command.name}`);
  }, [getFilteredCommands, submitText]);

  const clearBuffer = useCallback(() => {
    buffer.setText('');
    clearPendingPastes();
    resetCompletion();
    onChange('');
    reportLayoutRows(currentLayoutRows());
    redraw();
  }, [
    buffer,
    clearPendingPastes,
    currentLayoutRows,
    onChange,
    redraw,
    reportLayoutRows,
    resetCompletion,
  ]);

  const handlePaste = useCallback(
    (input: string) => {
      const pasted = input.replace(/\r\n/g, '\n').replace(/\r/g, '\n');
      const charCount = cpLen(pasted);
      const lineCount = pasted.split('\n').length;

      if (charCount > LARGE_PASTE_CHAR_THRESHOLD || lineCount > LARGE_PASTE_LINE_THRESHOLD) {
        const placeholderText = nextLargePastePlaceholder(charCount);
        setPendingPaste(placeholderText, pasted);
        buffer.insert(placeholderText);
      } else {
        buffer.insert(pasted);
      }

      syncChange();
      updateCompletionHint(buffer.text);
      completionRef.current.reset();
    },
    [buffer, nextLargePastePlaceholder, setPendingPaste, syncChange, updateCompletionHint],
  );

  // Bracketed paste keeps pasted newlines and control-like characters out of
  // the normal key handler. Without it, terminal paste shortcuts can be
  // parsed as individual key presses (and appear to do nothing).
  usePaste(handlePaste, { isActive: inputIsActive });

  const deletePlaceholderBeforeCursor = useCallback((): boolean => {
    if (pendingPastesRef.current.size === 0) {
      return false;
    }

    const cursorOffset = buffer.cursorOffset;
    const textBeforeCursor = cpSlice(buffer.text, 0, cursorOffset);

    for (const placeholderText of pendingPastesRef.current.keys()) {
      if (!textBeforeCursor.endsWith(placeholderText)) {
        continue;
      }
      const startOffset = cursorOffset - cpLen(placeholderText);
      buffer.replaceRangeByOffset(startOffset, cursorOffset, '');
      const parsed = parsePlaceholder(placeholderText);
      if (parsed) {
        freePlaceholderId(parsed.charCount, parsed.id);
      }
      pendingPastesRef.current.delete(placeholderText);
      syncChange();
      resetCompletion();
      return true;
    }

    return false;
  }, [buffer, freePlaceholderId, parsePlaceholder, resetCompletion, syncChange]);

  const backspaceOnce = useCallback(() => {
    if (deletePlaceholderBeforeCursor()) {
      return;
    }
    buffer.backspace();
  }, [buffer, deletePlaceholderBeforeCursor]);

  const restoreHistory = useCallback(
    (text: string | null, cursor: 'start' | 'end') => {
      if (text === null) {
        return;
      }
      buffer.setText(text, { cursor });
      clearPendingPastes();
      resetCompletion();
      onChange(buffer.text);
      reportLayoutRows(currentLayoutRows());
      redraw();
    },
    [
      buffer,
      clearPendingPastes,
      currentLayoutRows,
      onChange,
      redraw,
      reportLayoutRows,
      resetCompletion,
    ],
  );

  const applyRestoredText = useCallback((restoredText: string) => {
    const currentText = buffer.text;
    const currentCursorOffset = buffer.cursorOffset;
    if (currentText.length > 0) {
      buffer.setText(`${restoredText}\n${currentText}`);
      buffer.moveToOffset(cpLen(restoredText) + 1 + currentCursorOffset);
    } else {
      buffer.setText(restoredText);
    }

    // Keep the pending paste map: the draft's placeholders survive the merge
    // (clearing the map here would leave literal "[Pasted Content ...]" text
    // on submit instead of the pasted content). submitText expands and
    // clears the map when the merged draft is actually sent.
    resetCompletion();
    onChange(buffer.text);
    reportLayoutRows(currentLayoutRows());
    redraw();
  }, [
    buffer,
    currentLayoutRows,
    onChange,
    redraw,
    reportLayoutRows,
    resetCompletion,
  ]);

  // App owns the restored text as state and hands it down; consuming it acks
  // back through onRestoreConsumed. The value latch makes the merge
  // once-per-text even across effect re-runs, while a remount starts with a
  // fresh latch — so text that arrived while the composer was unmounted (a
  // fullscreen picker open during the interrupt) still merges on mount. The
  // old signal-counter latch initialized from the mount value swallowed
  // exactly those bumps.
  const lastRestoredTextRef = useRef<string | null>(null);
  useEffect(() => {
    if (!restoreText) {
      // The ack clears the prop; reset the latch so a later restore carrying
      // the same text (the same prompt queued again) still merges.
      lastRestoredTextRef.current = null;
      return;
    }
    if (lastRestoredTextRef.current === restoreText) return;
    lastRestoredTextRef.current = restoreText;
    applyRestoredText(restoreText);
    onRestoreConsumed?.();
  }, [restoreText, onRestoreConsumed, applyRestoredText]);

  // On-demand pull: the queue may still hold prompts (a run is active) when
  // the user asks for them back with Esc or Up at the top of the buffer.
  const pullQueuedMessages = useCallback((): boolean => {
    const queuedText = onRestoreQueuedMessages?.();
    if (!queuedText) {
      return false;
    }
    applyRestoredText(queuedText);
    return true;
  }, [onRestoreQueuedMessages, applyRestoredText]);

  useEffect(() => {
    completionRef.current.setCommands(commands);
  }, [commands]);

  useEffect(() => {
    buffer.setViewport(visualWidth, Math.min(maxInputRows, buffer.allVisualLines.length));
    redraw();
  }, [buffer, redraw, visualWidth, maxInputRows]);

  useEffect(() => {
    if (value !== undefined && value !== buffer.text) {
      buffer.setText(value);
      redraw();
    }
  }, [buffer, redraw, value]);

  useEffect(() => {
    onFocusChange?.(inputIsActive);
    return () => onFocusChange?.(false);
  }, [inputIsActive, onFocusChange]);

  useInput(
    (input, key) => {
      if (isMouseInput(input)) {
        return;
      }

      // Esc belongs to the topmost layer: an open slash popover closes first
      // (regardless of run state — a menu owns Esc even while a run streams),
      // then a popover-free Esc while a run streams is the interrupt control,
      // and an idle Esc falls through to the composer-local dismissals below.
      if (key.escape) {
        if (showSlashPopover) {
          setShowSlashPopover(false);
          setSlashPopoverActiveIndex(0);
          return;
        }
        if (onEscape?.()) {
          return;
        }
        if (completionHint) {
          resetCompletion();
        } else if (pullQueuedMessages()) {
          return;
        } else if (buffer.text.length > 0) {
          clearBuffer();
        }
        return;
      }

      if (choices && choiceCount > 0 && !buffer.text
        && !key.shift && !key.ctrl && !key.meta && !key.super) {
        const selected = choiceSelectionRef.current?.id === choices.id
          ? Math.min(choiceSelectionRef.current.index, choiceCount - 1) : -1;
        if (key.upArrow || key.downArrow) {
          const step = key.upArrow ? -1 : 1;
          const index = selected < 0 ? (step > 0 ? 0 : choiceCount - 1)
            : (selected + step + choiceCount) % choiceCount;
          choiceSelectionRef.current = { id: choices.id, index };
          redraw();
          return;
        }
        if (isPlainReturn(key)) {
          if (selected >= 0) submitText(choices.options[selected]!, choices.onSelect);
          return;
        }
      }

      const backspaceCount = rawBackspaceCount(input);
      if (backspaceCount > 0) {
        for (let index = 0; index < backspaceCount; index++) {
          backspaceOnce();
        }
        syncChange();
        resetCompletion();
        return;
      }

      if (isLikelyPaste(input, key)) {
        handlePaste(input);
        return;
      }

      if (isModifiedReturn(key) || (key.ctrl && input === 'j') || /^\[27;[2-8];13~$/.test(input)) {
        buffer.newline();
        syncChange();
        resetCompletion();
        return;
      }

      if (isPlainReturn(key)) {
        if (showSlashPopover) {
          const filtered = getFilteredCommands();
          if (filtered.length > 0) {
            submitSlashCommand(slashPopoverActiveIndex);
            return;
          }
          setShowSlashPopover(false);
        }
        submitBuffer();
        return;
      }

      if (key.ctrl && input === 'c') {
        if (onExitRequest) {
          onExitRequest(() => {
            if (buffer.text.length === 0) {
              return false;
            }
            clearBuffer();
            return true;
          });
        } else if (buffer.text.length > 0) {
          clearBuffer();
        }
        return;
      }

      if (key.ctrl && input === 'l') {
        onClearScreen?.();
        return;
      }

      if (key.ctrl && input === 'n') {
        onNewSession?.();
        return;
      }

      if (key.ctrl && input === 'u') {
        buffer.killLineLeft();
        syncChange();
        resetCompletion();
        return;
      }

      if (key.ctrl && input === 'k') {
        buffer.killLineRight();
        syncChange();
        resetCompletion();
        return;
      }

      if (key.ctrl && input === 'w') {
        buffer.deleteWordLeft();
        syncChange();
        resetCompletion();
        return;
      }

      if ((key.ctrl || key.meta) && key.leftArrow) {
        buffer.move('wordLeft');
        redraw();
        return;
      }

      if ((key.ctrl || key.meta) && key.rightArrow) {
        buffer.move('wordRight');
        redraw();
        return;
      }

      if (key.ctrl && input === 'a') {
        buffer.move('home');
        redraw();
        return;
      }

      if (key.ctrl && input === 'e') {
        buffer.move('end');
        redraw();
        return;
      }

      if (key.home) {
        buffer.move('home');
        redraw();
        return;
      }

      if (key.end) {
        buffer.move('end');
        redraw();
        return;
      }

      // Ink reports the DEL byte (\x7f), which most terminals send for the
      // Backspace key, as `key.delete`. Treat both as backward deletion.
      if (key.backspace || key.delete) {
        backspaceOnce();
        syncChange();
        resetCompletion();
        return;
      }

      if (key.leftArrow) {
        buffer.move('left');
        redraw();
        return;
      }

      if (key.rightArrow) {
        buffer.move('right');
        redraw();
        return;
      }

      // Leave Shift/Ctrl+Arrows and PageUp/PageDown for App chat scrolling.
      if (
        key.pageUp
        || key.pageDown
        || ((key.shift || key.ctrl) && (key.upArrow || key.downArrow))
      ) {
        return;
      }

      if (key.upArrow || (key.ctrl && input === 'p')) {
        if (showSlashPopover) {
          const filtered = getFilteredCommands();
          if (filtered.length > 0) {
            setSlashPopoverActiveIndex((previous) => Math.max(0, previous - 1));
          }
          return;
        }

        const [visualRow, visualCol] = buffer.visualCursor;
        if (visualRow > 0) {
          buffer.move('up');
          redraw();
          return;
        }
        if (visualCol > 0) {
          buffer.move('home');
          redraw();
          return;
        }
        if (pullQueuedMessages()) {
          return;
        }
        restoreHistory(commandHistory.previous(buffer.text), 'start');
        return;
      }

      if (key.downArrow) {
        if (showSlashPopover) {
          const filtered = getFilteredCommands();
          if (filtered.length > 0) {
            setSlashPopoverActiveIndex((previous) => (
              Math.min(filtered.length - 1, previous + 1)
            ));
          }
          return;
        }

        const [visualRow, visualCol] = buffer.visualCursor;
        const lastVisualRow = buffer.allVisualLines.length - 1;
        const lastVisualLineLength = cpLen(buffer.allVisualLines[lastVisualRow] ?? '');
        if (visualRow < lastVisualRow) {
          buffer.move('down');
          redraw();
          return;
        }
        if (visualCol < lastVisualLineLength) {
          buffer.move('end');
          redraw();
          return;
        }
        restoreHistory(commandHistory.next(), 'end');
        return;
      }

      if (key.tab) {
        if (showSlashPopover) {
          const filtered = getFilteredCommands();
          if (filtered.length > 0) {
            selectSlashCommand(slashPopoverActiveIndex);
          } else {
            setShowSlashPopover(false);
          }
          return;
        }

        const completion = completionRef.current.complete(buffer.text);
        if (completion !== null) {
          buffer.setText(completion);
          onChange(buffer.text);
          reportLayoutRows(currentLayoutRows());
          redraw();
          setCompletionHint('');
        } else {
          const completions = completionRef.current.getCompletions(buffer.text);
          setCompletionHint(completions.length > 0 ? completions.join(', ') : '');
        }
        return;
      }

      if (!isPrintableInput(input, key)) {
        return;
      }

      if (buffer.text.length === 0 && onShortcut?.(input)) {
        resetCompletion();
        return;
      }

      buffer.insert(input);
      syncChange();
      updateCompletionHint(buffer.text);
      completionRef.current.reset();
    },
    { isActive: inputIsActive },
  );

  const inputRows = Math.min(maxInputRows, buffer.allVisualLines.length);
  buffer.setViewportHeight(inputRows);
  const lines = buffer.viewportVisualLines;
  const [cursorVisualRow, cursorVisualCol] = buffer.visualCursor;
  const relativeCursorRow = cursorVisualRow - buffer.visualScrollOffset;
  const cursorCell = textWidth(cpSlice(lines[relativeCursorRow] ?? '', 0, cursorVisualCol));
  setCursorPosition(inputIsActive && inputOrigin ? {
    x: inputOrigin.x + Math.min(cursorCell, visualWidth),
    y: inputOrigin.y + relativeCursorRow,
  } : undefined);
  const layoutRows = currentLayoutRows();
  const layoutSignature = [layoutRows, visualWidth].join(':');
  const isBufferEmpty = buffer.text.length === 0;
  // A bounded vertical list keeps the selected option visible and leaves room for input.
  const choiceLabels = choices?.options.map(option => `[${option}]`) ?? [];
  const activeChoice = isBufferEmpty ? selectedChoice : -1;
  const firstChoice = Math.max(0, Math.min(choiceCount - choiceRows, activeChoice - choiceRows + 1));
  const lastChoice = firstChoice + choiceRows;

  useLayoutEffect(() => {
    reportLayoutRows(layoutRows);
  }, [layoutRows, layoutSignature, reportLayoutRows]);

  /**
   * Unified rendering function for all input lines.
   * This approach eliminates conditional rendering branches that can cause
   * incomplete terminal redraws, leading to visual artifacts (ghosting).
   */
  const renderInputLine = (index: number) => {
    // Determine line content based on buffer state
    let lineText: string;
    let shouldShowCursor = false;

    if (isBufferEmpty) {
      // Empty buffer: show placeholder on first line, padding on others
      lineText = index === 0 ? placeholder : '';
    } else {
      // Buffer has content: show actual lines
      lineText = lines[index] || '';
      shouldShowCursor = index === relativeCursorRow && !disabled;
    }

    // Render placeholder line (first line when empty)
    if (isBufferEmpty && index === 0) {
      return (
        <Box key={`input-line-${index}`} minHeight={1}>
          <Text color={inkColors.muted} wrap="truncate-end">
            {placeholder}
          </Text>
        </Box>
      );
    }

    // Render empty line (padding lines or empty content lines)
    if (!lineText || lineText === '') {
      return (
        <Box key={`input-line-${index}`} minHeight={1}>
          <Text wrap="truncate-end"> </Text>
        </Box>
      );
    }

    const codePoints = toCodePoints(lineText);
    const cursorPos = shouldShowCursor
      ? Math.min(cursorVisualCol, codePoints.length)
      : null;
    const fragments = inputLineFragments(lineText, cursorPos);
    const textColor = disabled ? inkColors.muted : inkColors.text;

    return (
      <Box key={`input-line-${index}`} minHeight={1}>
        <Text color={textColor} wrap="truncate-end">
          {fragments.map((fragment, fragmentIndex) => (
            <Text
              key={`${index}:${fragmentIndex}`}
              color={fragment.isPastePlaceholder ? inkColors.accent : textColor}
              bold={fragment.isPastePlaceholder}
            >
              {fragment.text}
            </Text>
          ))}
          {cursorPos === codePoints.length && ' '}
        </Text>
      </Box>
    );
  };
  return (
    <Box
      flexDirection="column"
      flexShrink={0}
      height={layoutRows}
      width={composerWidth}
      maxWidth="100%"
      alignSelf="flex-start"
      marginX={2}
      position="relative"
    >
      {showSlashPopover && !disabled && (
        <Box
          position="absolute"
          left={0}
          right={0}
          bottom={layoutRows}
        >
          <SlashCommandPopover
            commands={getFilteredCommands()}
            activeIndex={slashPopoverActiveIndex}
          />
        </Box>
      )}

      {hint && <Box height={1} flexShrink={0} overflowY="hidden">
        <Text color={ctrlCExitPending ? inkColors.warning : notice?.kind === 'error' ? inkColors.error : inkColors.muted} wrap="truncate-end">{hint}</Text>
      </Box>}
      {choiceCount > 0 && <Box flexDirection="column" height={choiceRows} flexShrink={0} overflowY="hidden">
        {choiceLabels.slice(firstChoice, lastChoice).map((label, offset) => {
          const index = firstChoice + offset;
          const active = index === activeChoice && inputIsActive;
          return <Box key={index} height={1} flexShrink={0}>
            <Text bold={active} color={active ? inkColors.accent : inkColors.muted} wrap="truncate-end">
              {active ? `› ${label}` : `  ${label}`}
            </Text>
          </Box>;
        })}
      </Box>}
      <Box
        flexDirection="column"
        width="100%"
        flexShrink={0}
        backgroundColor={inkColors.surface}
        paddingY={1}
      >
        {/* 主输入区域 */}
        <Box
          flexDirection="row"
          width="100%"
          paddingLeft={1}
          paddingRight={1}
        >
          <Text color={accent} bold>›</Text>
          <Box
            flexDirection="column"
            flexGrow={1}
            paddingLeft={1}
          >
            <Box
              flexDirection="column"
              ref={inputRef}
              height={inputRows}
              overflowY="hidden"
              flexShrink={0}
            >
              {Array.from({ length: inputRows }).map((_, index) => renderInputLine(index))}
            </Box>
          </Box>
        </Box>
      </Box>
      {modelName && <StatusBar context={contextReading} columns={composerWidth} startup={{
        modelName, connectionStatus, datasourceId: hideDatasource ? undefined : datasourceId,
        threadId: undefined, runStatus, directory: directory ?? '',
      }} />}
    </Box>
  );
};
