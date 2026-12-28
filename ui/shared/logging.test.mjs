import assert from "node:assert/strict";
import fs, { mkdtempSync, readFileSync, readdirSync, rmSync, statSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { execFileSync } from "node:child_process";
import { appendLog, clearLogFiles, logFiles } from "./log-files.mjs";
import { captureOutput, createLogger, redactLogText, registerLogSecrets } from "./logging.mjs";

for (const [consoleLevel, expected] of [["WARNING", ["WARNING"]], ["DEBUG", ["DEBUG", "INFO", "WARNING"]]]) test(`backend capture separates ${consoleLevel} console and file log levels`, () => {
  const home = mkdtempSync(path.join(tmpdir(), "dataagent-level-"));
  try {
    const logger = createLogger({ file: "backend", env: { DATAAGENT_HOME: home, DATAAGENT_CONSOLE_LOG_LEVEL: consoleLevel } });
    let echoed = "";
    const output = captureOutput(logger, { echo: { write: text => { echoed += text; } } });
    for (const level of ["DEBUG", "INFO", "WARNING"]) {
      output.append(JSON.stringify({ level, component: "backend", message: level }) + "\n");
    }
    assert.deepEqual(readFileSync(logger.path, "utf8").trim().split("\n").map(line => line.split(" ")[1]), ["INFO", "WARNING"]);
    assert.deepEqual(echoed.trim().split("\n").map(line => line.split(" ")[1]), expected);
  } finally { rmSync(home, { recursive: true, force: true }); }
});

test("large diagnostic redaction completes without catastrophic backtracking", () => {
  execFileSync(process.execPath, ["--input-type=module", "-e", `
    import { redactLogText } from ${JSON.stringify(new URL("./log-redaction.mjs", import.meta.url).href)};
    const result = redactLogText('x'.repeat(500000) + '\\nBearer fixture-large-token');
    if (result.includes('fixture-large-token') || result.length < 500000) process.exit(1);
  `], { timeout: 5000 });
});

test("all writers preserve correlation, full stacks and redact before persisting", () => {
  const home = mkdtempSync(path.join(tmpdir(), "dataagent-logs-"));
  try {
    const env = { DATAAGENT_HOME: home };
    registerLogSecrets(["review-short", "review-short-long-secret"]);
    for (const file of ["backend", "web", "tui"]) {
      const logger = createLogger({ file, env });
      const error = new Error("review-short-long-secret Bearer transport-key");
      error.stack = "Frame\n" + "x".repeat(5000) + "\nfinal-code-location";
      logger.error("Run failed", { threadId: "thread-1", runId: "run-1", code: "MODEL_ERROR", message: "failure" });
      logger.error("Transport failed", error, { threadId: "thread-1", runId: "run-2" });
      const text = readFileSync(logger.path, "utf8");
      assert(text.includes(` ERROR ${file} threadId=thread-1 runId=run-1 code=MODEL_ERROR errorMessage=failure | Run failed`));
      assert(text.includes("\n\tfinal-code-location"));
      assert(!text.includes("long-secret") && !text.includes("transport-key"));
      if (process.platform !== "win32") assert.equal(statSync(logger.path).mode & 0o777, 0o600);
    }
    assert.deepEqual(readdirSync(path.join(home, "runtime/logs")).sort(), ["backend", "tui", "web"]);
  } finally { rmSync(home, { recursive: true, force: true }); }
});

test("captured output redacts split credentials and signed URLs, flushes tails and preserves component", () => {
  const home = mkdtempSync(path.join(tmpdir(), "dataagent-capture-"));
  try {
    const logger = createLogger({ file: "backend", component: "launcher", env: { DATAAGENT_HOME: home } });
    let echoed = "";
    const output = captureOutput(logger, { echo: { write: text => { echoed += text; } } });
    output.append("LLM_API_KEY=split-");
    output.append("secret\nhttps://obs.invalid/log?X-Amz-Signature=signed-secret&ok=1\n");
    output.append(JSON.stringify({ level: "ERROR", component: "plugin", message: "failure", runId: "run-3" }) + "\n");
    output.append("last-line");
    output.flush();
    const text = readFileSync(logger.path, "utf8");
    assert(!text.includes("split-secret") && !text.includes("signed-secret"));
    assert(!echoed.includes("split-secret") && !echoed.includes("signed-secret"));
    assert.equal(echoed, text);
    assert(text.includes(" ERROR plugin runId=run-3 | failure\n"));
    assert(text.endsWith(" | last-line\n"));
  } finally { rmSync(home, { recursive: true, force: true }); }
});

test("rotation is bounded and circular or BigInt metadata cannot break error handling", () => {
  const home = mkdtempSync(path.join(tmpdir(), "dataagent-rotation-"));
  try {
    const logger = createLogger({ file: "tui", env: { DATAAGENT_HOME: home }, maxBytes: 250, totalMaxBytes: 750 });
    logger.info("legacy log");

    logger.warn("large".repeat(100));
    if (process.platform !== "win32") assert.equal(statSync(logger.path).mode & 0o777, 0o600);
    const metadata = { count: 1n }; metadata.self = metadata;
    for (let i = 0; i < 10; i++) assert.doesNotThrow(() => logger.warn("message".repeat(20), metadata));
    const names = readdirSync(path.dirname(logger.path)).filter(name => name !== ".writers");
    assert.equal(names.length, 3);
    assert(names.every(name => /^tui_\d{14}(?:-\d{6,})?\.log$/.test(name)));
    assert(names.every(name => statSync(path.join(path.dirname(logger.path), name)).size <= 250));
  } finally { rmSync(home, { recursive: true, force: true }); }
});

test("quoted credentials with spaces and secrets loaded after initialization stay private", () => {
  for (const input of ['{"password":"first middle last"}', "{'cookie': 'session=first; id=last'}"]) {
    const text = redactLogText(input);
    assert(!text.includes("first") && !text.includes("last"));
  }
  const home = mkdtempSync(path.join(tmpdir(), "dataagent-late-env-"));
  try {
    const env = { DATAAGENT_HOME: home };
    const logger = createLogger({ file: "web", env });
    env.LLM_API_KEY = "fixture-late-env-value";
    logger.error("failure: fixture-late-env-value");
    assert(!readFileSync(logger.path, "utf8").includes(env.LLM_API_KEY));
  } finally { rmSync(home, { recursive: true, force: true }); }
});

test("ordinary environment values survive while real credentials remain redacted", () => {
  const home = mkdtempSync(path.join(tmpdir(), "dataagent-credential-selection-"));
  try {
    const logger = createLogger({ file: "web", env: {
      DATAAGENT_HOME: home, KEYBOARD_LAYOUT: "en", TOKENIZERS_PARALLELISM: "false",
      TOKENIZER_MODEL_URL: "http://10.0.0.8:8080", MODEL_TOKEN_LIMIT: "128",
      LLM_API_KEY: "fixture-private-api-key",
    } });
    logger.error("open target=http://10.0.0.8:8080 tokenizer=false limit=128 credential=fixture-private-api-key", { token_count: 128 });
    const record = readFileSync(logger.path, "utf8");
    assert(record.includes("open target=http://10.0.0.8:8080 tokenizer=false limit=128"));
    assert(!record.includes("fixture-private-api-key"));
    assert(record.includes(" token_count=128 | "));
  } finally { rmSync(home, { recursive: true, force: true }); }
});

test("short credentials redact complete values without corrupting words or paths", () => {
  registerLogSecrets(["en"]);
  assert.equal(redactLogText("open /opt/en/client.py supplied en password=en"),
    "open /opt/en/client.py supplied [REDACTED] password=[REDACTED]");
  assert.equal(redactLogText("https://host/rpc?token_count=128&key=abc"),
    "https://host/rpc?token_count=128&key=[REDACTED]");
  assert.equal(redactLogText("https://user-only-token@host/path"), "https://[REDACTED]@host/path");
  assert.equal(redactLogText("denied \x1b[31men\x1b[0m"), "denied [REDACTED]");
  assert.equal(redactLogText(String.raw`open C:\opt\en\client.py en.config en/client.py`),
    String.raw`open C:\opt\en\client.py en.config en/client.py`);
});

test("short credentials remain private next to punctuation", () => {
  registerLogSecrets(["abc123"]);
  for (const suffix of [".", ":", ": denied", "...", ";", "!"]) {
    assert.equal(redactLogText(`Incorrect API key provided: abc123${suffix}`),
      `Incorrect API key provided: [REDACTED]${suffix}`);
    assert.equal(redactLogText(`provided:abc123${suffix}`), `provided:[REDACTED]${suffix}`);
  }
});

test("each module enforces its own byte budgets and leaves other files alone", () => {
  const home = mkdtempSync(path.join(tmpdir(), "dataagent-budgets-"));
  try {
    for (const [index, file] of ["backend", "web", "tui"].entries()) {
      const maximum = 200 + index * 100;
      const env = { DATAAGENT_HOME: home };
      const logger = createLogger({ file, env, maxBytes: maximum, totalMaxBytes: maximum * 2 });
      for (let i = 0; i < 4; i++) logger.info(i + "中文".repeat(300));
      const dir = path.dirname(logger.path);
      const names = logFiles(dir, file);
      assert.equal(names.length, 2);
      assert(names.every(name => statSync(name).size <= maximum));
      logger.info("4" + "中文".repeat(300));
      // Two nearly full files exceed the 95% target after an overflow.
      assert.deepEqual(logFiles(dir, file), [logger.path]);
      assert(readFileSync(logger.path, "utf8").includes("| 4"));
      assert.throws(() => createLogger({ file, env, maxBytes: maximum, totalMaxBytes: 1 }), /TOTAL_MAX_SIZE/);
    }
  } finally { rmSync(home, { recursive: true, force: true }); }
});

test("module log limits use 1024-based units and accept raw bytes", async () => {
  const { logLimits } = await import("./log-files.mjs");
  for (const file of ["backend", "web", "tui"]) {
    const prefix = "DATAAGENT_" + file.toUpperCase() + "_LOG_";
    const read = (value, total = "1GB") => logLimits(file, { [prefix + "MAX_SIZE"]: value, [prefix + "TOTAL_MAX_SIZE"]: total });
    assert.deepEqual(logLimits(file, {}), { maximum: 5_242_880, total: 20_971_520 });
    for (const [value, maximum] of [
      ["1MB", 1_048_576], [" 1024 kb ", 1_048_576], ["1048576B", 1_048_576], ["1048577", 1_048_577],
    ]) {
      assert.deepEqual(read(value), { maximum, total: 1_073_741_824 });
    }
    assert.throws(() => read("1048575"), new RegExp(prefix + "MAX_SIZE.*minimum 1MB"));
    assert.throws(() => read("1MB", "5242879B"), new RegExp(prefix + "TOTAL_MAX_SIZE.*minimum 5MB"));
    assert.deepEqual(read("1MB", "5MB"), { maximum: 1_048_576, total: 5_242_880 });
    assert.deepEqual(read("5MB", "5MB"), { maximum: 5_242_880, total: 5_242_880 });
    for (const value of ["0MB", "-5", "5XB", "1.5MB", "9007199254740992B", "2GB"]) {
      assert.throws(() => read(value), new RegExp(prefix));
    }
  }
});

test("cached appends and rotations never enumerate or stat historical files", t => {
  const dir = mkdtempSync(path.join(tmpdir(), "dataagent-append-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const limits = { maximum: 1000, total: 20000000 };
  for (let i = 0; i < 1000; i++) {
    fs.writeFileSync(path.join(dir, `backend_20261221165832-${String(i).padStart(6, "0")}.log`), "x".repeat(1000));
  }
  appendLog(dir, "backend", "first\n", limits);
  const active = logFiles(dir, "backend").at(-1);
  const scans = t.mock.method(fs, "readdirSync");
  const stats = [t.mock.method(fs, "statSync"), t.mock.method(fs, "lstatSync")];
  appendLog(dir, "backend", "next\n", limits);
  appendLog(dir, "backend", "x".repeat(1000), limits);
  assert.equal(scans.mock.calls.filter(call => call.arguments[0] === dir).length, 0);
  const logs = stats.flatMap(fn => fn.mock.calls.map(call => call.arguments[0])).filter(name => name.endsWith(".log"));
  assert.deepEqual(logs, [active, active]);
  assert.equal(readFileSync(active, "utf8"), "first\nnext\n");
  assert.equal(readFileSync(logFiles(dir, "backend").at(-1), "utf8"), "x".repeat(1000));
  assert.equal(readFileSync(path.join(dir, ".writers/backend.active"), "utf8").split(" ")[1], "1000011");
});

test("overflow prunes the oldest files to 95% and subsequent rotations reuse the cache", t => {
  const dir = mkdtempSync(path.join(tmpdir(), "dataagent-prune-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const write = i => appendLog(dir, "web", String(i).padStart(9, "0") + "\n", { maximum: 10, total: 400 });
  for (let i = 0; i < 40; i++) write(i);
  const before = logFiles(dir, "web");
  assert.equal(before.length, 40);
  const scans = t.mock.method(fs, "readdirSync");
  write(40);
  assert.equal(readFileSync(path.join(dir, ".writers/web.active"), "utf8").split(" ")[1], "370");
  write(41);
  write(42);
  assert.equal(scans.mock.calls.filter(call => call.arguments[0] === dir).length, 1);
  const after = logFiles(dir, "web");
  assert.equal(after.length, 40);
  assert.deepEqual(after.slice(0, 37), before.slice(3));
  assert.equal(readFileSync(after.at(-1), "utf8"), "000000042\n");
});

test("clock rollback increments variable-width sequences in the cache and after a rescan", t => {
  const dir = mkdtempSync(path.join(tmpdir(), "dataagent-sequence-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const name = sequence => path.join(dir, `tui_20991231235959-${sequence}.log`);
  const write = line => appendLog(dir, "tui", line, { maximum: 2, total: 20 });
  fs.writeFileSync(name(999998), "a\n");
  write("b\n");
  const scans = t.mock.method(fs, "readdirSync");
  write("c\n");
  write("d\n");
  assert.equal(scans.mock.calls.filter(call => call.arguments[0] === dir).length, 0);
  fs.unlinkSync(path.join(dir, ".writers/tui.active"));
  write("e\n");
  assert.deepEqual(logFiles(dir, "tui"), [999998, 999999, 1000000, 1000001, 1000002].map(name));
  assert.equal(readFileSync(name(1000002), "utf8"), "e\n");
});

test("cached appends enforce a reduced quota and recover after clear or invalid metadata", t => {
  const dir = mkdtempSync(path.join(tmpdir(), "dataagent-log-cache-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const append = (line, total = 20) => appendLog(dir, "web", line, { maximum: 10, total });
  const contents = () => logFiles(dir, "web").map(name => readFileSync(name, "utf8"));
  append("123456789\n");
  append("a\n");
  append("b\n", 13);
  assert.deepEqual(contents(), ["a\nb\n"]);
  const cache = path.join(dir, ".writers/web.active");
  fs.writeFileSync(cache, "partial");
  append("c\n");
  assert.deepEqual(contents(), ["a\nb\nc\n"]);
  clearLogFiles(dir, "web");
  assert.equal(fs.existsSync(cache), false);
  append("fresh\n");
  assert.deepEqual(contents(), ["fresh\n"]);
});

test("a stale generation cannot block a restarted writer using the same PID", () => {
  const home = mkdtempSync(path.join(tmpdir(), "dataagent-pid-reuse-"));
  try {
    const script = `
      import fs from "node:fs";
      import path from "node:path";
      import { createLogger } from ${JSON.stringify(new URL("./logging.mjs", import.meta.url).href)};
      const dir = process.env.DATAAGENT_HOME;
      const writers = path.join(dir, ".writers");
      fs.mkdirSync(writers);
      const ticket = path.join(writers, ".writer-0-" + process.pid + "-00000000000080000000000000000000");
      fs.writeFileSync(ticket, "");
      fs.utimesSync(ticket, 1, 1);
      const legacy = ticket.replace("8000", "4000");
      fs.writeFileSync(legacy, "");
      fs.utimesSync(legacy, 1, 1);
      createLogger({directory:dir}).info("recovered");
      if (fs.existsSync(ticket) || fs.existsSync(legacy) || !fs.readdirSync(dir).some(name => name.endsWith(".log"))) process.exit(1);
    `;
    execFileSync(process.execPath, ["--input-type=module", "-e", script], {
      env: { ...process.env, DATAAGENT_HOME: home, DATAAGENT_LOG_CAPTURE: "" },
    });
  } finally { rmSync(home, { recursive: true, force: true }); }
});

test("file threshold filters all modules independently from captured console output", () => {
  const home = mkdtempSync(path.join(tmpdir(), "dataagent-file-level-"));
  try {
    for (const file of ["backend", "web", "tui"]) {
      const env = { DATAAGENT_HOME: home, DATAAGENT_FILE_LOG_LEVEL: " warning ", DATAAGENT_CONSOLE_LOG_LEVEL: "DEBUG" };
      const logger = createLogger({ file, env });
      let echoed = "";
      const output = captureOutput(logger, { echo: { write: s => { echoed += s; } } });
      output.append(JSON.stringify({ level: "DEBUG", component: "worker", message: "console only" }) + "\n");
      output.append("plain info\n");
      logger.info("filtered");
      logger.warn("persisted");
      assert.match(echoed, /console only/);
      const text = readFileSync(logger.path, "utf8");
      assert.match(text, /persisted/);
      assert.doesNotMatch(text, /console only|plain info|filtered/);
      assert.throws(() => createLogger({ file, env: { ...env, DATAAGENT_FILE_LOG_LEVEL: "invalid" } }), /DATAAGENT_FILE_LOG_LEVEL/);
    }
  } finally { rmSync(home, { recursive: true, force: true }); }
});

test("captured execution previews stay within 4 KiB after launcher redaction", () => {
  const home = mkdtempSync(path.join(tmpdir(), "dataagent-preview-"));
  try {
    const env = {
      DATAAGENT_HOME: home, DATAAGENT_FILE_LOG_LEVEL: "DEBUG",
      DATAAGENT_CONSOLE_LOG_LEVEL: "DEBUG", LAUNCHER_TOKEN: "z9q",
    };
    const logger = createLogger({ env });
    let echoed = "";
    const output = captureOutput(logger, { echo: { write: text => { echoed += text; } } });
    output.append(JSON.stringify({
      component: "dataagent.execution", level: "DEBUG", event: "model.input",
      message: "z9q ".repeat(300) + "中文".repeat(240),
    }) + "\n");
    const text = readFileSync(logger.path, "utf8");
    assert.equal(text, echoed);
    assert(Buffer.byteLength(text) <= 4096);
    assert(text.endsWith(" [truncated]\n"));
    assert(!text.includes("z9q") && !text.includes("\uFFFD"));
  } finally { rmSync(home, { recursive: true, force: true }); }
});

test("backend execution line limit accepts size units and only bounds execution DEBUG", () => {
  const home = mkdtempSync(path.join(tmpdir(), "dataagent-execution-limit-"));
  try {
    const env = {
      DATAAGENT_HOME: home, DATAAGENT_FILE_LOG_LEVEL: "DEBUG",
      DATAAGENT_EXECUTION_LOG_MAX_SIZE: " 4 kb ",
    };
    const logger = createLogger({ env });
    const output = captureOutput(logger);
    const message = "中文🌐".repeat(800);
    for (const component of ["dataagent.execution", "ordinary"]) {
      output.append(JSON.stringify({ level: "DEBUG", component, message }) + "\n");
    }
    const [preview, ordinary] = readFileSync(logger.path, "utf8").trimEnd().split("\n");
    assert(Buffer.byteLength(preview) < 4096 && Buffer.byteLength(preview) >= 4092);
    assert(preview.endsWith("[truncated]") && !preview.includes("\uFFFD"));
    assert(ordinary.endsWith(message));
    assert.doesNotThrow(() => createLogger({ env: { ...env, DATAAGENT_EXECUTION_LOG_MAX_SIZE: "79B" } }));
    for (const value of ["0", "78B", "-1KB", "1.5MB", "bad"]) {
      assert.throws(() => createLogger({ env: { ...env, DATAAGENT_EXECUTION_LOG_MAX_SIZE: value } }),
        /DATAAGENT_EXECUTION_LOG_MAX_SIZE.*minimum 79B/);
    }
  } finally { rmSync(home, { recursive: true, force: true }); }
});
