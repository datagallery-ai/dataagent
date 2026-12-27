import React, { useEffect, useState } from 'react';
import { Box, Text, useInput } from 'ink';
import { isMouseInput } from '../input/mouse-wheel.js';
import { inkColors } from './theme.js';
import type { TraceRunDetail, TraceRunSummary } from '../protocol/session-client.js';

interface RunRecordsViewProps {
  columns: number;
  rows: number;
  list: () => Promise<TraceRunSummary[]>;
  detail: (runId: string) => Promise<TraceRunDetail>;
  onCancel: () => void;
}

function formatDuration(ms?: number | null): string {
  if (ms === undefined || ms === null) return '—';
  if (ms < 1000) return `${ms}ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)}s`;
  const minutes = Math.floor(ms / 60_000);
  return `${minutes}m ${Math.floor((ms % 60_000) / 1000)}s`;
}

function formatTokens(value?: number | null): string {
  return typeof value === 'number' ? value.toLocaleString('en-US') : '—';
}

function formatClock(iso?: string | null): string {
  if (!iso) return '—';
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? '—' : date.toLocaleTimeString('en-US');
}

function summaryLine(run: TraceRunSummary): string {
  const usage = run.usage;
  const tokens =
    usage && (usage.inputTokens != null || usage.outputTokens != null)
      ? `${formatTokens(usage.inputTokens)} in / ${formatTokens(usage.outputTokens)} out`
      : 'usage unknown';
  return [
    formatClock(run.startedAt),
    formatDuration(run.durationMs),
    tokens,
    `${run.totals.toolCalls} tools / ${run.totals.toolRounds} rounds / ${run.totals.modelCalls} models`,
  ].join(' · ');
}

function TraceStatus({ status, success }: {
  status: TraceRunSummary['status'] | TraceRunDetail['steps'][number]['status'];
  success: '✓' | '·';
}) {
  if (status === 'waiting_for_input') {
    return <Text color={inkColors.warning}>Waiting for input</Text>;
  }
  return (
    <Text color={status === 'error' ? inkColors.error : inkColors.success}>
      {status === 'error' ? '✖' : success}
    </Text>
  );
}

function DetailSection({ detail }: { detail: TraceRunDetail }) {
  return (
    <Box flexDirection="column" paddingLeft={2}>
      {detail.steps.map((step, index) => (
        <Box key={index} flexDirection="column" marginTop={index === 0 ? 0 : 1}>
          <Text>
            <TraceStatus status={step.status} success="✓" />{' '}
            <Text bold>{step.kind === 'model' ? 'Model calls' : 'Tool calls'}</Text>
            <Text dimColor> · {formatDuration(step.durationMs)}</Text>
          </Text>
          {step.calls.map((call, callIndex) => (
            <Box key={callIndex} flexDirection="column" paddingLeft={2}>
              <Text wrap="truncate-end">
                <TraceStatus status={call.status} success="·" />{' '}
                <Text>{call.model ?? call.name ?? '—'}</Text>
                <Text dimColor>
                  {' '}
                  {formatDuration(call.durationMs)}
                  {call.usage && call.usage.totalTokens != null
                    ? ` · ${formatTokens(call.usage.totalTokens)} tokens`
                    : ''}
                </Text>
              </Text>
              {call.subagent ? (
                <Box paddingLeft={2}>
                  <Text wrap="truncate-end" dimColor>
                    ⤷ {call.subagent.name} · {call.subagent.modelCalls} models ·{' '}
                    {call.subagent.toolCalls} tools · {formatDuration(call.subagent.durationMs)}
                    {call.subagent.usage?.totalTokens != null
                      ? ` · ${formatTokens(call.subagent.usage.totalTokens)} tokens`
                      : ''}
                  </Text>
                </Box>
              ) : null}
              {call.errorMessage ? (
                <Box paddingLeft={2}>
                  <Text color={inkColors.error} wrap="truncate-end">
                    {call.errorMessage}
                  </Text>
                </Box>
              ) : null}
            </Box>
          ))}
        </Box>
      ))}
    </Box>
  );
}

/**
 * Saved run records for the current session (backend trace files). Enter
 * expands the selected run into its model/tool timeline; a failed detail
 * fetch shows the error in place of the timeline. Esc goes back one
 * level (detail or error), or closes the screen from the list.
 */
export function RunRecordsView({ columns, rows, list, detail, onCancel }: RunRecordsViewProps) {
  const [runs, setRuns] = useState<TraceRunSummary[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [selectedIndex, setSelectedIndex] = useState(0);
  const [detailRun, setDetailRun] = useState<TraceRunDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);

  useEffect(() => {
    let canceled = false;
    list()
      .then((value) => {
        if (!canceled) setRuns(value);
      })
      .catch((error: unknown) => {
        if (!canceled) setLoadError(error instanceof Error ? error.message : String(error));
      });
    return () => {
      canceled = true;
    };
  }, [list]);

  useInput((input, key) => {
    if (isMouseInput(input)) return;
    if (key.escape || key.backspace || key.delete) {
      if (detailRun || detailError) {
        setDetailRun(null);
        setDetailError(null);
      } else {
        onCancel();
      }
      return;
    }
    if (detailRun || detailError) return;
    if (key.upArrow || (key.ctrl && input === 'p')) {
      setSelectedIndex((current) => Math.max(0, current - 1));
      return;
    }
    if (key.downArrow || (key.ctrl && input === 'n')) {
      const total = runs?.length ?? 0;
      setSelectedIndex((current) => Math.min(Math.max(0, total - 1), current + 1));
      return;
    }
    if (key.return || input === ' ') {
      const run = runs?.[selectedIndex];
      if (!run || detailLoading) return;
      setDetailLoading(true);
      setDetailError(null);
      detail(run.runId)
        .then((value) => {
          setDetailRun(value);
        })
        .catch((error: unknown) => {
          setDetailError(error instanceof Error ? error.message : String(error));
        })
        .finally(() => {
          setDetailLoading(false);
        });
    }
  });

  const width = Math.max(20, columns - 2);
  const height = Math.max(6, rows - 1);

  if (loadError) {
    return (
      <Box flexDirection="column" width={width} height={height} paddingX={1}>
        <Text bold>Run records</Text>
        <Text color={inkColors.error}>{loadError}</Text>
        <Text dimColor>Esc to close</Text>
      </Box>
    );
  }

  if (runs === null) {
    return (
      <Box flexDirection="column" width={width} height={height} paddingX={1}>
        <Text bold>Run records</Text>
        <Text dimColor>Loading…</Text>
      </Box>
    );
  }

  if (detailRun || detailLoading || detailError) {
    return (
      <Box flexDirection="column" width={width} height={height} paddingX={1}>
        <Text bold>
          Run {detailRun?.runId ?? '…'}
          <Text dimColor> · Esc back</Text>
        </Text>
        {detailLoading ? <Text dimColor>Loading…</Text> : null}
        {detailError ? <Text color={inkColors.error}>{detailError}</Text> : null}
        {detailRun ? <DetailSection detail={detailRun} /> : null}
      </Box>
    );
  }

  if (runs.length === 0) {
    return (
      <Box flexDirection="column" width={width} height={height} paddingX={1}>
        <Text bold>Run records</Text>
        <Text dimColor>No saved run records yet. Records appear after a run finishes.</Text>
        <Text dimColor>Esc to close</Text>
      </Box>
    );
  }

  const selected = Math.min(selectedIndex, runs.length - 1);
  // The list window follows the selection (SessionPicker/ResourcePicker
  // pattern): a fixed top slice let the ❯ cursor leave the screen once the
  // selection passed the window bottom, hiding which run Enter would open.
  const visibleCount = Math.max(1, height - 2);
  const windowStart = Math.max(
    0,
    Math.min(
      selected - Math.floor(visibleCount / 2),
      Math.max(0, runs.length - visibleCount),
    ),
  );
  const visibleRuns = runs.slice(windowStart, windowStart + visibleCount);
  const showScrollUp = windowStart > 0;
  const showScrollDown = windowStart + visibleRuns.length < runs.length;
  return (
    <Box flexDirection="column" width={width} height={height} paddingX={1}>
      <Text bold>
        Run records
        <Text dimColor> · ↑/↓ select · Enter expand · Esc close</Text>
      </Text>
      {visibleRuns.map((run, index) => {
        const absoluteIndex = windowStart + index;
        const isCursor = absoluteIndex === selected;
        const prefix = isCursor
          ? '❯ '
          : index === 0 && showScrollUp
            ? '^ '
            : index === visibleRuns.length - 1 && showScrollDown
              ? 'v '
              : '  ';
        return (
          <Box key={run.runId}>
            <Text
              {...(isCursor ? { color: inkColors.accent } : {})}
              wrap="truncate-end"
            >
              {prefix}
              <TraceStatus status={run.status} success="✓" />{' '}
              {summaryLine(run)}
              {run.model ? ` · ${run.model}` : ''}
            </Text>
          </Box>
        );
      })}
    </Box>
  );
}
