import React from 'react';
import { Box, Text } from 'ink';
import type { StartupInfo } from './transcript-lines.js';
import { textWidth, truncateToWidth } from './text-width.js';
import { inkColors } from './theme.js';
import type { ContextUsage, ContextWindow } from '../protocol/context-usage.js';

export interface ContextReading {
  limits?: ContextWindow | undefined;
  usage?: ContextUsage | undefined;
}

const compactNumber = new Intl.NumberFormat('en-US', {
  notation: 'compact', maximumFractionDigits: 1, useGrouping: false,
});
function tokens(value: number): string {
  return compactNumber.format(value).toLowerCase();
}

function contextLabel({ limits, usage }: ContextReading, narrow: boolean): string {
  const limit = limits?.maxInputTokens;
  const input = usage?.inputTokens;
  const count = input != null ? tokens(input) : '—';
  const prefix = input != null && usage?.source === 'estimated' ? '≈' : '';
  const percent = limit && input != null ? ` (${Math.round(100 * input / limit)}%)` : '';
  const status = usage?.compacting ? ' · 压缩中' : '';
  return `${narrow ? 'Ctx' : 'Context'} ${prefix}${count}/${limit ? tokens(limit) : '?'}${narrow ? '' : ' tokens'}${percent}${status}`;
}

interface StatusBarProps {
  context?: ContextReading | undefined;
  columns: number;
  startup: StartupInfo;
}

/** One quiet context line, aligned with the composer's text rather than its prompt. */
export function StatusBar({ columns, startup, context }: StatusBarProps) {
  const width = Math.max(1, Math.floor(columns));
  const inset = Math.min(3, width - 1);
  const contentWidth = width - inset;
  const error = startup.connectionStatus === 'error' ? 'Error'
    : startup.connectionStatus === 'disconnected' ? 'Disconnected' : '';
  const metric = context ? contextLabel(context, width < 68) : '';
  const right = error || metric;
  const rightWidth = Math.min(contentWidth, textWidth(right));
  const budget = Math.max(0, contentWidth - (right ? rightWidth + 2 : 0));
  const model = truncateToWidth(startup.modelName || 'auto', budget);
  let remaining = Math.max(0, budget - textWidth(model));
  const directory = startup.directory && remaining >= 8
    ? truncateToWidth(startup.directory, remaining - 3) : '';
  if (directory) remaining -= textWidth(directory) + 3;
  const source = startup.datasourceId && startup.datasourceId !== 'undefined'
    ? `source: ${startup.datasourceId}` : '';
  const showSource = Boolean(source) && textWidth(source) + 3 <= remaining;
  if (showSource) remaining -= textWidth(source) + 3;
  // While a run is active, the Esc key interrupts it — surface that where the
  // other keybinding hints live instead of next to the run timer.
  const hint = startup.runStatus === 'running'
    ? 'Ctrl+O details · / commands · Esc stop'
    : 'Ctrl+O details · / commands';
  const showHint = !error && remaining >= textWidth(hint) + 3;

  return (
    <Box width={width} height={1} paddingLeft={inset} flexShrink={0} overflowX="hidden" justifyContent="space-between">
      <Text wrap="truncate-end">
        <Text color={inkColors.emphasis}>{model}</Text>
        {directory && <Text color={inkColors.muted}> · <Text color={inkColors.success}>{directory}</Text></Text>}
        {showSource && <Text color={inkColors.muted}> · {source}</Text>}
        {showHint && <Text color={inkColors.muted}> · {hint}</Text>}
      </Text>
      {right && <Text color={error ? inkColors.error : context?.usage?.compacting ? inkColors.warning : inkColors.text}
        wrap="truncate-end">{truncateToWidth(right, rightWidth)}</Text>}
    </Box>
  );
}
