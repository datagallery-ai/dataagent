import React from 'react';
import assert from 'node:assert/strict';
import { PassThrough } from 'node:stream';
import { it } from 'node:test';
import { stripVTControlCharacters } from 'node:util';
import { render } from 'ink';
import { StatsView } from './StatsView.js';
import type { RunUsageSnapshot, SessionUsageStats } from '../../state/index.js';

/** The full panel needs ~26 rows; the compact layout must fit 21. */
const RUN: RunUsageSnapshot = {
  runStatus: 'completed',
  errorMessage: undefined,
  durationMs: 4100,
  toolCalls: { total: 1, success: 1, failed: 0, byTool: {} },
  sql: { total: 0, success: 0, failed: 0, rowsScanned: 0, elapsedMs: 0 },
  artifactCount: 0,
  tokens: { inputTokens: 5000, outputTokens: 200 },
  tokenUsageReported: true,
};

const SESSION: SessionUsageStats = {
  runCount: 1,
  completedRuns: 1,
  failedRuns: 0,
  toolCalls: { total: 0, success: 0, failed: 0, byTool: {} },
  sql: { total: 0, success: 0, failed: 0, rowsScanned: 0, elapsedMs: 0 },
  artifactCount: 0,
  tokens: { inputTokens: 5000, outputTokens: 200 },
  tokenUsageReported: true,
};

function renderStats(props: { compact?: boolean }) {
  const stdout = Object.assign(new PassThrough(), { isTTY: true, columns: 80, rows: 40 });
  const frames: string[] = [];
  stdout.on('data', (chunk) => frames.push(String(chunk)));
  render(React.createElement(StatsView, {
    stats: RUN,
    session: SESSION,
    ...(props.compact ? { compact: true } : {}),
  }), {
    stdout: stdout as unknown as NodeJS.WriteStream,
    debug: true, interactive: true, exitOnCtrlC: false, patchConsole: false,
  });
  return frames;
}

const renderOut = async (props: { compact?: boolean }) => {
  const frames = renderStats(props);
  await new Promise((resolve) => setTimeout(resolve, 50));
  return stripVTControlCharacters(frames.at(-1) ?? '');
};

it('compact layout keeps every session stat on its own line', async () => {
  const text = await renderOut({ compact: true });
  const lines = text.split('\n').map((line) => line.trimEnd());

  // The reviewer's 80×24 symptom: Ink clipped the 26-row panel from the
  // bottom and overprinted rows ("Input Tokens: 5,000/ 0 failed"). The
  // condensed layout must show the run count and all three token numbers,
  // each readable on its own line.
  const runsLine = lines.find((line) => /Runs:/.test(line));
  const tokensLine = lines.find((line) => /in 5,000 \/ out 200 \/ total 5,200/.test(line));
  assert.ok(runsLine, 'Runs row rendered');
  assert.ok(tokensLine, 'condensed token row rendered');
  assert.match(runsLine!, /Runs:\s+1 ok \/ 0 failed\s*$/);
  // No mid-line overprint artifacts like "Runs:on Total" / "Success:lls:".
  assert.doesNotMatch(text, /[a-z]:[a-z]{2,}/);

  // The compact panel fits the 21 usable rows of an 80×24 terminal.
  assert.ok(lines.filter((line) => line.length).length <= 21);
});

it('full layout stays untouched when the viewport is tall enough', async () => {
  const text = await renderOut({});
  const lines = text.split('\n').map((line) => line.trimEnd());
  assert.match(text, /Session Total/);
  assert.match(text, /Input Tokens:\s+5,000/);
  assert.match(text, /Output Tokens:\s+200/);
  assert.match(text, /Total Tokens:\s+5,200/);
  // Progress bars and per-row layout are exclusive to the full layout.
  assert.match(text, /Success Rate:/);
  assert.ok(lines.filter((line) => line.length).length > 21);
});
