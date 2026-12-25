import React from 'react';
import assert from 'node:assert/strict';
import { PassThrough } from 'node:stream';
import { afterEach, describe, it } from 'node:test';
import { stripVTControlCharacters } from 'node:util';
import chalk from 'chalk';
import { Box, render } from 'ink';
import { CommandHistory } from '../keybindings.js';
import { OutputsScreen } from '../OutputsView.js';
import { ResourcePicker } from '../ResourcePicker.js';
import { SessionPicker } from '../SessionPicker.js';
import { SlashCommandPopover } from '../SlashCommandPopover.js';
import { StatusBar } from '../StatusBar.js';
import { selectionColors } from '../theme.js';
import { EnhancedInputBox, inputLineFragments } from './EnhancedInputBox.js';

const waitForInput = () => new Promise<void>((resolve) => setImmediate(resolve));

it('lists HITL choices vertically and selects with up/down before Enter', async () => {
  const submissions: string[] = [];
  const view = renderInputBox(<EnhancedInputBox
    choices={{ id: 'ask-1', options: ['允许执行', '拒绝执行', '重新规划'] }}
    onChange={() => {}} onSubmit={value => submissions.push(value)} />);
  await waitForInput();
  const rows = stripVTControlCharacters(view.output.at(-1)!).split('\n');
  const first = rows.findIndex(row => row.includes('[允许执行]'));
  assert.equal(rows.findIndex(row => row.includes('[拒绝执行]')), first + 1);
  assert.equal(rows.findIndex(row => row.includes('[重新规划]')), first + 2);
  view.stdin.write('\r');
  await waitForInput();
  assert.deepEqual(submissions, [], 'Enter alone must not authorize a command');
  view.stdin.write('\x1b[C');
  await waitForInput();
  view.stdin.write('\r');
  await waitForInput();
  assert.deepEqual(submissions, [], 'left/right must not select a candidate');
  view.stdin.write('\x1b[B');
  await waitForInput();
  assert.match(view.output.at(-1)!, /› \[允许执行\]/);
  view.stdin.write('\x1b[B');
  await waitForInput();
  assert.match(view.output.at(-1)!, /› \[拒绝执行\]/);
  view.stdin.write('\x1b[A');
  await waitForInput();
  assert.match(view.output.at(-1)!, /› \[允许执行\]/);
  view.stdin.write('\x1b[B');
  await waitForInput();
  view.stdin.write('\r');
  await waitForInput();
  view.stdin.write('\r');
  await waitForInput();
  assert.deepEqual(submissions, ['拒绝执行'], 'repeated Enter must not submit another answer');
});

it('keeps free-text editing available alongside HITL choices', async () => {
  const submissions: string[] = [];
  const view = renderInputBox(<EnhancedInputBox
    choices={{ id: 'ask-1', options: ['允许执行', '拒绝执行'] }}
    onChange={() => {}} onSubmit={value => submissions.push(value)} />);
  await waitForInput();
  view.stdin.write('\x1b[B');
  await waitForInput();
  view.stdin.write('custom');
  await waitForInput();
  view.stdin.write('\x1b[D');
  await waitForInput();
  view.stdin.write('!');
  await waitForInput();
  view.stdin.write('\r');
  await waitForInput();
  assert.deepEqual(submissions, ['custo!m']);
});

it('resets candidate selection for a new interaction and keeps long selected labels visible', async () => {
  const submissions: string[] = [];
  const input = (id: string, options: string[]) => <EnhancedInputBox
    choices={{ id, options }} onChange={() => {}} onSubmit={value => submissions.push(value)} />;
  const long = 'A very long candidate '.repeat(12);
  const view = renderInputBox(input('ask-1', [long, 'Visible choice']));
  await waitForInput();
  view.stdin.write('\x1b[A');
  await waitForInput();
  assert.match(view.output.at(-1)!, /› \[Visible choice\]/);
  view.rerender(input('ask-2', ['New choice']));
  await waitForInput();
  view.stdin.write('\r');
  await waitForInput();
  assert.deepEqual(submissions, []);
  view.stdin.write('\x1b[A');
  await waitForInput();
  view.stdin.write('\r');
  await waitForInput();
  assert.deepEqual(submissions, ['New choice']);
});

it('scrolls a long candidate list while keeping the composer height bounded', async () => {
  const submissions: string[] = [];
  const layoutRows: number[] = [];
  const view = renderInputBox(<EnhancedInputBox
    choices={{ id: 'many', options: Array.from({ length: 20 }, (_, i) => `Option ${i}`) }}
    onChange={() => {}} onSubmit={value => submissions.push(value)}
    onLayoutChange={rows => layoutRows.push(rows)} />);
  await waitForInput();
  const height = layoutRows.at(-1)!;
  assert.ok(height <= 8);
  assert.doesNotMatch(view.output.at(-1)!, /\[Option 19\]/);
  view.stdin.write('\x1b[A');
  await waitForInput();
  assert.match(view.output.at(-1)!, /› \[Option 19\]/);
  assert.equal(layoutRows.at(-1), height);
  view.stdin.write('\r');
  await waitForInput();
  assert.deepEqual(submissions, ['Option 19']);
});

type TestInput = PassThrough & {
  isTTY: boolean;
  isRaw: boolean;
  setRawMode: (mode: boolean) => void;
  ref: () => TestInput;
  unref: () => TestInput;
};

type TestOutput = PassThrough & {
  columns: number;
  rows: number;
  isTTY: boolean;
};

const activeViews: Array<ReturnType<typeof render>> = [];

function renderInputBox(element: React.ReactElement) {
  const stdin = new PassThrough() as TestInput;
  stdin.isTTY = true;
  stdin.isRaw = false;
  stdin.setRawMode = (mode) => {
    stdin.isRaw = mode;
  };
  stdin.ref = () => stdin;
  stdin.unref = () => stdin;

  const stdout = new PassThrough() as TestOutput;
  stdout.columns = 100;
  stdout.rows = 40;
  stdout.isTTY = true;
  const stderr = new PassThrough() as TestOutput;
  stderr.columns = 100;
  stderr.rows = 40;
  stderr.isTTY = true;
  const output: string[] = [];
  stdout.on('data', (chunk: Buffer) => output.push(chunk.toString()));

  const view = render(element, {
    stdin: stdin as unknown as NodeJS.ReadStream,
    stdout: stdout as unknown as NodeJS.WriteStream,
    stderr: stderr as unknown as NodeJS.WriteStream,
    debug: true,
    exitOnCtrlC: false,
    patchConsole: false,
    interactive: true,
  });
  activeViews.push(view);
  return { ...view, stdin, output };
}

afterEach(() => {
  for (const view of activeViews.splice(0)) {
    view.unmount();
    view.cleanup();
  }
});

describe('EnhancedInputBox paste handling', () => {
  it('folds a paste over 1000 characters and expands it on submit', async () => {
    const changes: string[] = [];
    const submissions: string[] = [];
    const largePaste = 'x'.repeat(1001);
    const view = renderInputBox(
      <EnhancedInputBox
        commands={[]}
        onChange={(value) => changes.push(value)}
        onSubmit={(value) => submissions.push(value)}
      />,
    );
    await waitForInput();

    view.stdin.write(`\x1b[200~${largePaste}\x1b[201~`);
    await waitForInput();

    assert.equal(changes.at(-1), '[Pasted Content 1001 chars]');
    assert.match(view.output.join(''), /\[Pasted Content 1001 chars\]/);
    assert.deepEqual(
      inputLineFragments('before [Pasted Content 1001 chars] after', null),
      [
        { text: 'before ', isPastePlaceholder: false, hasCursor: false },
        {
          text: '[Pasted Content 1001 chars]',
          isPastePlaceholder: true,
          hasCursor: false,
        },
        { text: ' after', isPastePlaceholder: false, hasCursor: false },
      ],
    );

    view.stdin.write('\r');
    await waitForInput();

    assert.deepEqual(submissions, [largePaste]);
  });

  it('keeps the pasted content when a queued-prompt restore merges into the draft', async () => {
    // The queue restore prepends queued text to a draft holding a paste
    // placeholder: the placeholder map must survive the merge, or the submit
    // would send the literal placeholder instead of the pasted content.
    const submissions: string[] = [];
    const largePaste = 'y'.repeat(1050);
    const view = renderInputBox(
      <EnhancedInputBox
        commands={[]}
        restoreText="queued prompt"
        onRestoreConsumed={() => {}}
        onChange={() => {}}
        onSubmit={(value) => submissions.push(value)}
      />,
    );
    await waitForInput();
    await waitForInput();

    view.stdin.write(`\x1b[200~${largePaste}\x1b[201~`);
    await waitForInput();

    view.stdin.write('\r');
    await waitForInput();

    // The placeholder map survived the merge, so the submit expands the paste
    // instead of sending the literal placeholder.
    assert.deepEqual(submissions, [`queued prompt${largePaste}`]);
  });

  it('folds a paste with more than 10 lines', async () => {
    const changes: string[] = [];
    const multiLinePaste = Array.from({ length: 11 }, () => 'line').join('\n');
    const view = renderInputBox(
      <EnhancedInputBox
        commands={[]}
        onChange={(value) => changes.push(value)}
        onSubmit={() => {}}
      />,
    );
    await waitForInput();

    view.stdin.write(`\x1b[200~${multiLinePaste}\x1b[201~`);
    await waitForInput();

    assert.equal(
      changes.at(-1),
      `[Pasted Content ${multiLinePaste.length} chars]`,
    );
  });

  it('keeps a small multiline paste editable in the buffer', async () => {
    const changes: string[] = [];
    const view = renderInputBox(
      <EnhancedInputBox
        commands={[]}
        onChange={(value) => changes.push(value)}
        onSubmit={() => {}}
      />,
    );
    await waitForInput();

    view.stdin.write('\x1b[200~first\nsecond\x1b[201~');
    await waitForInput();

    assert.equal(changes.at(-1), 'first\nsecond');
  });
});

describe('EnhancedInputBox history navigation', () => {
  it('moves to the first column before restoring older history', async () => {
    const history = new CommandHistory();
    history.add('previous command');
    const changes: string[] = [];
    const view = renderInputBox(
      <EnhancedInputBox
        commands={[]}
        history={history}
        onChange={(value) => changes.push(value)}
        onSubmit={() => {}}
      />,
    );
    await waitForInput();

    view.stdin.write('draft');
    await waitForInput();
    const callsAfterTyping = changes.length;

    view.stdin.write('\x1b[A');
    await waitForInput();

    assert.equal(changes.at(-1), 'draft');
    assert.equal(changes.length, callsAfterTyping);

    view.stdin.write('\x1b[A');
    await waitForInput();

    assert.equal(changes.at(-1), 'previous command');

    view.stdin.write('X');
    await waitForInput();

    assert.equal(changes.at(-1), 'Xprevious command');
  });

  it('moves to the last column before restoring the original draft', async () => {
    const history = new CommandHistory();
    history.add('previous command');
    const changes: string[] = [];
    const view = renderInputBox(
      <EnhancedInputBox
        commands={[]}
        history={history}
        onChange={(value) => changes.push(value)}
        onSubmit={() => {}}
      />,
    );
    await waitForInput();

    view.stdin.write('draft');
    await waitForInput();
    view.stdin.write('\x1b[A');
    await waitForInput();
    view.stdin.write('\x1b[A');
    await waitForInput();
    const callsAfterHistoryRestore = changes.length;

    view.stdin.write('\x1b[B');
    await waitForInput();

    assert.equal(changes.at(-1), 'previous command');
    assert.equal(changes.length, callsAfterHistoryRestore);

    view.stdin.write('\x1b[B');
    await waitForInput();

    assert.equal(changes.at(-1), 'draft');
  });

  it('retains submitted history when the composer is remounted', async () => {
    const history = new CommandHistory();
    const firstSubmissions: string[] = [];
    const firstView = renderInputBox(
      <EnhancedInputBox
        commands={[]}
        history={history}
        onChange={() => {}}
        onSubmit={(value) => firstSubmissions.push(value)}
      />,
    );
    await waitForInput();

    firstView.stdin.write('remember me');
    await waitForInput();
    firstView.stdin.write('\r');
    await waitForInput();
    assert.deepEqual(firstSubmissions, ['remember me']);
    firstView.unmount();

    const changes: string[] = [];
    const secondView = renderInputBox(
      <EnhancedInputBox
        commands={[]}
        history={history}
        onChange={(value) => changes.push(value)}
        onSubmit={() => {}}
      />,
    );
    await waitForInput();

    secondView.stdin.write('\x1b[A');
    await waitForInput();

    assert.equal(changes.at(-1), 'remember me');
  });
});

describe('EnhancedInputBox slash command menu', () => {
  it('paints a solid surface behind the overlaid command rows', async () => {
    const previousColorLevel = chalk.level;
    chalk.level = 3;
    try {
      const view = renderInputBox(
        <SlashCommandPopover
          activeIndex={0}
          commands={[
            { name: 'reset', description: 'Reset session and start fresh' },
            { name: 'resume', description: 'Resume a server session' },
          ]}
        />,
      );
      await waitForInput();

      const output = view.output.join('');
      assert.match(output, /\u001B\[48;2;38;38;38m/);
      assert.match(output, /\u001B\[48;2;58;58;58m/);
    } finally {
      chalk.level = previousColorLevel;
    }
  });

  it('keeps the composer height fixed while the menu overlays the chat viewport', async () => {
    const layoutRows: number[] = [];
    const view = renderInputBox(
      <Box height={20} width="100%" flexDirection="column" justifyContent="flex-end">
        <EnhancedInputBox
          onChange={() => {}}
          onSubmit={() => {}}
          onLayoutChange={(rows) => layoutRows.push(rows)}
        />
      </Box>,
    );
    await waitForInput();

    assert.equal(layoutRows.at(-1), 3);

    view.stdin.write('/');
    await waitForInput();
    await waitForInput();

    assert.equal(layoutRows.at(-1), 3);
    assert.match(view.output.join(''), /\/clear\s+Clear chat history/);
    assert.doesNotMatch(view.output.join(''), /Slash Commands/);
  });

  it('uses Enter to execute the selected command immediately', async () => {
    const submissions: string[] = [];
    const view = renderInputBox(
      <Box height={20} width="100%" flexDirection="column" justifyContent="flex-end">
        <EnhancedInputBox
          onChange={() => {}}
          onSubmit={(value) => submissions.push(value)}
        />
      </Box>,
    );
    await waitForInput();

    view.stdin.write('/');
    await waitForInput();
    view.stdin.write('\x1b[B');
    await waitForInput();
    view.stdin.write('\r');
    await waitForInput();

    assert.deepEqual(submissions, ['/context']);
  });

  it('keeps Tab as completion without executing the selected command', async () => {
    const changes: string[] = [];
    const submissions: string[] = [];
    const view = renderInputBox(
      <Box height={20} width="100%" flexDirection="column" justifyContent="flex-end">
        <EnhancedInputBox
          onChange={(value) => changes.push(value)}
          onSubmit={(value) => submissions.push(value)}
        />
      </Box>,
    );
    await waitForInput();

    view.stdin.write('/');
    await waitForInput();
    view.stdin.write('\x1b[B');
    await waitForInput();
    view.stdin.write('\t');
    await waitForInput();

    assert.equal(changes.at(-1), '/context ');
    assert.deepEqual(submissions, []);
  });

  it('submits an unmatched slash command instead of trapping Enter in an empty menu', async () => {
    const submissions: string[] = [];
    const view = renderInputBox(
      <Box height={20} width="100%" flexDirection="column" justifyContent="flex-end">
        <EnhancedInputBox
          onChange={() => {}}
          onSubmit={(value) => submissions.push(value)}
        />
      </Box>,
    );
    await waitForInput();

    view.stdin.write('/no-such-command');
    await waitForInput();
    assert.match(view.output.join(''), /No matching commands/);

    view.stdin.write('\r');
    await waitForInput();

    assert.deepEqual(submissions, ['/no-such-command']);
  });
});

describe('EnhancedInputBox layout', () => {
  it('grows to three visible input rows inside the padded surface', async () => {
    const view = renderInputBox(
      <Box width={88}>
        <EnhancedInputBox
          value={'first\nsecond\nthird'}
          inputWidth={88}
          datasourceId="orders"
          onChange={() => {}}
          onSubmit={() => {}}
        />
      </Box>,
    );
    await waitForInput();
    await waitForInput();

    assert.match(view.output.join(''), /third/);
  });

  it('uses a single model footer at the 76-column home width', async () => {
    const view = renderInputBox(
      <Box width={76}>
        <EnhancedInputBox
          inputWidth={76}
          modelName="GLM-5.2"
          datasourceId="orders"
          onChange={() => {}}
          onSubmit={() => {}}
        />
      </Box>,
    );
    await waitForInput();

    const output = view.output.join('');
    assert.doesNotMatch(output, /ANALYZE/);
    assert.match(output, /GLM-5.2/);
    assert.match(output, /orders/);
    assert.doesNotMatch(output, /\[Enter\]/);
    assert.doesNotMatch(output, /\[Shift\+Enter\]/);
  });

  it('intercepts configured home shortcuts before inserting text', async () => {
    const changes: string[] = [];
    const shortcuts: string[] = [];
    const view = renderInputBox(
      <EnhancedInputBox
        onChange={(nextValue) => changes.push(nextValue)}
        onSubmit={() => {}}
        onShortcut={(input) => {
          shortcuts.push(input);
          return input === '1';
        }}
      />,
    );
    await waitForInput();

    view.stdin.write('1');
    await waitForInput();

    assert.deepEqual(shortcuts, ['1']);
    assert.deepEqual(changes, []);
  });
});

describe('queued prompt restore', () => {
  it('merges pending restore text when the prop arrives and acks once', async () => {
    const changes: string[] = [];
    const acks: string[] = [];
    let restoreText: string | null = null;
    const element = () => <EnhancedInputBox
      restoreText={restoreText}
      onRestoreConsumed={() => { acks.push(restoreText!); }}
      onChange={(nextValue) => changes.push(nextValue)}
      onSubmit={() => {}} />;
    const view = renderInputBox(element());
    await waitForInput();
    assert.deepEqual(acks, [], 'nothing is restored before the prop arrives');

    restoreText = 'queued prompt\n\nsecond prompt';
    view.rerender(element());
    await waitForInput();
    await waitForInput();

    assert.ok(changes.includes('queued prompt\n\nsecond prompt'), 'restored text lands in the buffer');
    assert.deepEqual(acks, ['queued prompt\n\nsecond prompt']);
  });

  it('merges pending restore text that arrived while the composer was unmounted', async () => {
    // An interrupt landed while a fullscreen picker had the composer
    // unmounted: the pending text survives in App state and must merge on
    // the remount, not be swallowed by a mount-initialized signal latch.
    const changes: string[] = [];
    const view = renderInputBox(<EnhancedInputBox
      restoreText="prompt queued before the interrupt"
      onRestoreConsumed={() => {}}
      onChange={(nextValue) => changes.push(nextValue)}
      onSubmit={() => {}} />);
    await waitForInput();
    await waitForInput();

    assert.ok(changes.includes('prompt queued before the interrupt'));
  });

  it('merges the same text again after the ack cleared it', async () => {
    const changes: string[] = [];
    let restoreText: string | null = 'same prompt';
    const element = () => <EnhancedInputBox
      restoreText={restoreText}
      onRestoreConsumed={() => {}}
      onChange={(nextValue) => changes.push(nextValue)}
      onSubmit={() => {}} />;
    const view = renderInputBox(element());
    await waitForInput();
    await waitForInput();
    assert.equal(changes.filter((text) => text === 'same prompt').length, 1);

    // App clears the prop once acked; the same prompt queued again later must
    // merge again rather than be dropped by a stale value latch. The buffer
    // still holds the first copy, so the second merge prepends to it.
    restoreText = null;
    view.rerender(element());
    await waitForInput();
    restoreText = 'same prompt';
    view.rerender(element());
    await waitForInput();
    await waitForInput();
    assert.deepEqual(changes, ['same prompt', 'same prompt\nsame prompt']);
  });

  it('pulls queued prompts back into the buffer on Esc', async () => {
    const submissions: string[] = [];
    const changes: string[] = [];
    const view = renderInputBox(<EnhancedInputBox
      onRestoreQueuedMessages={() => 'pulled prompt'}
      onChange={(nextValue) => changes.push(nextValue)}
      onSubmit={(value) => submissions.push(value)} />);
    await waitForInput();

    // A lone ESC is buffered by ink as a pending escape sequence and flushed
    // after a short delay, so give the flush timer time to fire.
    view.stdin.write('\x1b');
    await new Promise((resolve) => setTimeout(resolve, 60));
    await waitForInput();
    assert.ok(changes.includes('pulled prompt'), 'Esc pulls the queued text into the buffer');
    view.stdin.write('\r');
    await waitForInput();

    assert.deepEqual(submissions, ['pulled prompt']);
  });
});

describe('StatusBar', () => {
  const startup = {
    threadId: 'thread-1',
    connectionStatus: 'connected',
    runStatus: 'running',
    modelName: 'Qwen3-32B',
    directory: '/tmp',
    datasourceId: 'orders-file',
  } as const;

  it('shows model and optional datasource without a healthy connection badge', async () => {
    const view = renderInputBox(
      <Box width={80}>
        <StatusBar columns={80} startup={startup} />
      </Box>,
    );
    await waitForInput();

    const output = view.output.join('');
    assert.doesNotMatch(output, /Running|Ready|●/);
    assert.match(output, /source: /);
    assert.match(output, /orders/);
    assert.match(output, /Qwen3-32B/);
    assert.match(output, /Qwen3-32B/);
  });

  it('keeps the model visible on narrow terminals', async () => {
    const view = renderInputBox(
      <Box width={39}>
        <StatusBar columns={39} startup={startup} />
      </Box>,
    );
    await waitForInput();

    const output = view.output.join('');
    assert.doesNotMatch(output, /Running|Ready|●/);
    assert.doesNotMatch(output, /source: /);
    assert.match(output, /Qwen3-32B/);
  });
});

describe('SessionPicker search', () => {
  it('finds a session when j and k are typed as part of the query', async () => {
    const selected: string[] = [];
    const view = renderInputBox(
      <SessionPicker
        sessions={[
          { id: 'orders', threadId: 'orders', title: 'Orders', updatedAt: '2026-01-01T00:00:00Z' },
          { id: 'journal', threadId: 'journal', title: 'Market journal', updatedAt: '2026-01-01T00:00:00Z' },
        ]}
        loading={false}
        columns={72}
        rows={20}
        onSelect={(id) => selected.push(id)}
        onCancel={() => {}}
      />,
    );
    await waitForInput();

    for (const character of 'market journal') {
      view.stdin.write(character);
      await waitForInput();
    }
    view.stdin.write('\r');
    await waitForInput();

    assert.deepEqual(selected, ['journal']);
  });
});

describe('shared selection theme', () => {
  it('uses the same mist palette for session, resource, and output selection screens', async () => {
    const previousColorLevel = chalk.level;
    chalk.level = 3;
    try {
      const sessionView = renderInputBox(
        <SessionPicker
          sessions={[
            {
              id: 'session-1',
              threadId: 'thread-1',
              title: 'Revenue analysis',
              updatedAt: new Date().toISOString(),
            },
          ]}
          loading={false}
          columns={72}
          rows={20}
          onSelect={() => {}}
          onCancel={() => {}}
        />,
      );
      const resourceView = renderInputBox(
        <ResourcePicker
          title="Select a data source"
          items={[
            {
              id: 'orders',
              name: 'Orders',
              description: 'SQLite orders file',
              enabled: true,
            },
          ]}
          loading={false}
          columns={72}
          rows={20}
          emptyMessage="No data sources configured."
          onSelect={() => {}}
          onCancel={() => {}}
        />,
      );
      const outputsView = renderInputBox(
        <OutputsScreen
          artifacts={[
            {
              id: 'artifact-1',
              title: 'Revenue by channel',
              kind: 'csv',
              type: 'dataset',
              summary: 'Monthly revenue grouped by channel',
            },
          ]}
          events={[]}
          columns={72}
          rows={20}
          onCancel={() => {}}
        />,
      );
      await waitForInput();
      await waitForInput();

      for (const output of [
        sessionView.output.join(''),
        resourceView.output.join(''),
        outputsView.output.join(''),
      ]) {
        assert.match(output, /\u001B\[48;2;38;38;38m/);
        assert.match(output, /\u001B\[48;2;58;58;58m/);
        assert.match(output, /\u001B\[38;2;121;165;169m/);
      }
    } finally {
      chalk.level = previousColorLevel;
    }
  });

  it('uses the fixed default palette for selection colors', () => {
    assert.equal(selectionColors.accent, '#79A5A9');
    assert.equal(selectionColors.background, '#262626');
  });
});

for (const [label, sequence] of [
  ['CSI-u Shift+Enter', '\x1b[13;2u'],
  ['xterm Shift+Enter', '\x1b[27;2;13~'],
  ['Ctrl+J', '\n'],
  ['Alt+Enter', '\x1b\r'],
]) it(`${label} inserts a newline; plain Enter submits once`, async () => {
  const submissions: string[] = [];
  const view = renderInputBox(<EnhancedInputBox onChange={() => {}} onSubmit={(text) => submissions.push(text)} />);
  await waitForInput();
  view.stdin.write('你好');
  await waitForInput();
  view.stdin.write(sequence);
  await waitForInput();
  view.stdin.write('e\u0301👨‍👩‍👧‍👦');
  await waitForInput();
  assert.equal(submissions.length, 0);
  view.stdin.write('\r');
  await waitForInput();
  assert.deepEqual(submissions, ['你好\ne\u0301👨‍👩‍👧‍👦'.normalize('NFC')]);
});

it('grows from one to six visible rows, scrolls internally, and shrinks on submit', async () => {
  const rows: number[] = [];
  const submissions: string[] = [];
  const view = renderInputBox(<EnhancedInputBox modelName="GLM-5.2" onChange={() => {}}
    onSubmit={(text) => submissions.push(text)} onLayoutChange={(height) => rows.push(height)} />);
  await waitForInput();
  assert.equal(rows.at(-1), 4);
  view.stdin.write('\x1b[200~one\ntwo\nthree\nfour\nfive\nsix\nseven\x1b[201~');
  await waitForInput();
  assert.equal(rows.at(-1), 9);
  assert.match(view.output.at(-1)!, /seven/);
  view.stdin.write('\r');
  await waitForInput();
  assert.equal(submissions.length, 1);
  assert.equal(rows.at(-1), 4);
});

it('prioritizes exit reminder over command notice and completion without metadata duplication', async () => {
  const view = renderInputBox(<EnhancedInputBox ctrlCExitPending notice={{ message: 'Command notice', kind: 'info' }}
    modelName="GLM-5.2" onChange={() => {}} onSubmit={() => {}} />);
  await waitForInput();
  assert.match(view.output.at(-1)!, /Press Ctrl\+C again/);
  assert.doesNotMatch(view.output.at(-1)!, /Command notice|ANALYZE|LOCAL AGENT|Ready/);
});

it('keeps multiline notices within the single reserved hint row', async () => {
  const layoutRows: number[] = [];
  const view = renderInputBox(<EnhancedInputBox
    notice={{ kind: 'info', message: 'Question\nCandidate A\nCandidate B\nReply below' }}
    modelName="test-model" onChange={() => {}} onSubmit={() => {}}
    onLayoutChange={rows => layoutRows.push(rows)}
  />);
  await waitForInput();
  const output = view.output.at(-1)!;
  assert.match(output, /Question Candidate A Candidate B Reply below/);
  assert.match(output, /›/);
  assert.equal(layoutRows.at(-1), 5);
  assert.equal(output.trimEnd().split('\n').length, 5);
});

it('places connection failure beside a cell-truncated model and hides optional datasource first', async () => {
  const view = renderInputBox(<StatusBar columns={39} startup={{
    modelName: '中文模型'.repeat(12), connectionStatus: 'disconnected', runStatus: 'idle',
    datasourceId: 'optional-source', threadId: undefined, directory: '',
  }} />);
  await waitForInput();
  const output = view.output.at(-1)!;
  assert.match(output, /中文模型/);
  assert.match(output, /Disconnected/);
  assert.doesNotMatch(output, /optional-source/);
  assert.equal(output.trimEnd().split('\n').length, 1);
});

it('keeps scrolled transcript anchored as the composer changes height and the timer ticks', async () => {
  const { ChatArea } = await import('../ChatArea.js');
  const { stripVTControlCharacters } = await import('node:util');
  const ref = React.createRef<import('../ChatArea.js').ChatAreaRef>();
  const messages: import('../../state/index.js').DisplayMessage[] = [{
    id: 'long-answer', role: 'assistant', timestamp: 1,
    elements: [{ type: 'text', content: Array.from({ length: 50 }, (_, i) => `Line ${i}`).join('\n'), timestamp: 1 }],
  }];
  const startedAt = performance.now();
  const element = (viewportRows: number) => <ChatArea ref={ref} messages={messages} artifacts={[]}
    columns={80} viewportRows={viewportRows} runStartedAt={startedAt} />;
  const view = renderInputBox(element(15));
  const settle = () => new Promise((resolve) => setTimeout(resolve, 60));
  await settle();
  ref.current?.scrollBy(8);
  await settle();
  const topLine = () => stripVTControlCharacters(view.output.at(-1)!).split('\n')[0];
  const anchor = topLine();
  view.rerender(element(10));
  await settle();
  assert.equal(topLine(), anchor);
  assert.equal(ref.current?.getScrollbackRows(), 13);
  await new Promise((resolve) => setTimeout(resolve, 1100));
  assert.equal(topLine(), anchor);
  view.rerender(element(15));
  await settle();
  assert.equal(topLine(), anchor);
  assert.equal(ref.current?.getScrollbackRows(), 8);
});
