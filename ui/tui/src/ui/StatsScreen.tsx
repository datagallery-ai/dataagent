import React from 'react';
import { Box, Text, useInput } from 'ink';
import type { RunUsageSnapshot, SessionUsageStats } from '../state/index.js';
import { isMouseInput } from '../input/mouse-wheel.js';
import { StatsView } from './components/StatsView.js';

interface StatsScreenProps {
  stats: RunUsageSnapshot;
  session?: SessionUsageStats | undefined;
  columns: number;
  rows: number;
  onCancel: () => void;
}

/**
 * Full-screen stats overlay around the (previously unwired) StatsView panel.
 * Esc / Backspace / q close it; the reconciled run record feeds `stats` when
 * the run has settled, so tokens and duration match the task record.
 *
 * The full panel needs ~26 rows; a short terminal (80×24 leaves 20 usable)
 * used to let Ink clip from the bottom, which overprinted earlier rows
 * mid-line ("Input Tokens: 5,000/ 0 failed"). Below the compact threshold
 * the view switches to a condensed layout: the run totals, SQL detail and
 * by-tool breakdown fold into single rows so every number stays on its own
 * line.
 */
export function StatsScreen({ stats, session, columns, rows, onCancel }: StatsScreenProps) {
  useInput((input, key) => {
    if (isMouseInput(input)) return;
    if (key.escape || key.backspace || key.delete || input === 'q') {
      onCancel();
    }
  });

  const bodyRows = Math.max(6, rows - 3);
  const compact = countStatsRows(stats, session) > bodyRows;

  return (
    <Box flexDirection="column" width={Math.max(20, columns - 2)} height={Math.max(6, rows - 1)}>
      <Box marginBottom={0} paddingX={1}>
        <Text bold>Run statistics</Text>
        <Text dimColor> · Esc to close</Text>
      </Box>
      <StatsView stats={stats} session={session} compact={compact} />
    </Box>
  );
}

/**
 * Row budget of the StatsView render for one state: section headers + rows +
 * conditional blocks. Kept in sync with StatsView's layout by construction —
 * over-estimating one row only switches to the condensed layout earlier,
 * while under-estimating would clip, so conditional branches count as
 * rendered whenever their data can show up.
 */
function countStatsRows(stats: RunUsageSnapshot, session?: SessionUsageStats | undefined): number {
  // Run Status: header + margin + status (+ optional error row)
  let rows = 3 + (stats.errorMessage ? 1 : 0);
  // Session Total: header + Runs row (+ token rows when reported)
  if (session && session.runCount > 0) {
    rows += 2;
    if (session.tokenUsageReported) rows += 3;
  }
  // Tool Calls: header + 3 rows (+ progress + by-tool block)
  rows += 4;
  if (stats.toolCalls.total > 0) rows += 1;
  const tools = Object.keys(stats.toolCalls.byTool).length;
  if (tools) rows += 1 + tools;
  // SQL Queries: header + 5 rows (+ 4 conditional)
  rows += 6;
  if (stats.sql.total > 0) rows += 4;
  // Token Usage: header + 3 rows (+ progress) — only when reported
  if (stats.tokenUsageReported) {
    rows += 3;
    if (stats.tokens.inputTokens + stats.tokens.outputTokens > 0) rows += 1;
  }
  // Artifacts: header + 1 (+ detail line)
  rows += 2;
  if (stats.artifactCount > 0) rows += 1;
  // Summary box (completed / failed)
  if (stats.runStatus === 'completed' || stats.runStatus === 'failed') rows += 1;
  return rows;
}
