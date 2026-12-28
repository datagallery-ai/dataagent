import assert from "node:assert/strict";
import { mkdtempSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { setTimeout } from "node:timers/promises";
import { createLogger } from "../../ui/shared/logging.mjs";
import { followLogs } from "./follow-logs.mjs";

test("followLogs discovers modules and follows successive timestamped files once", async () => {
  const home = mkdtempSync(path.join(tmpdir(), "dataagent-follow-"));
  const env = { DATAAGENT_HOME: home };
  const controller = new AbortController();
  let text = "";
  const reader = followLogs(env, { write(chunk) { text += chunk.toString(); } }, controller.signal);
  try {
    const logger = createLogger({ env, maxBytes: 100 });
    logger.info("first-" + "a".repeat(55));
    logger.info("second-" + "b".repeat(55));
    createLogger({ file: "web", env }).info("web-created");
    for (let i = 0; i < 20 && !text.includes("web-created"); i++) await setTimeout(100);
    for (const message of ["first-", "second-", "web-created"]) assert.equal(text.split(message).length, 2);
  } finally {
    controller.abort();
    await reader;
    rmSync(home, { recursive: true, force: true });
  }
});

test("followLogs reads the transition from six to seven sequence digits once", async () => {
  const home = mkdtempSync(path.join(tmpdir(), "dataagent-follow-digits-"));
  const env = { DATAAGENT_HOME: home };
  const controller = new AbortController();
  const logger = createLogger({ env, maxBytes: 100 });
  logger.info("before-boundary" + "x".repeat(100));
  renameSync(logger.path, path.join(path.dirname(logger.path), "backend_20991231235959-999999.log"));
  let text = "";
  const reader = followLogs(env, {
    write(chunk) {
      text += chunk.toString();
      if (chunk.includes("before-boundary")) logger.info("after-boundary");
    },
  }, controller.signal);
  try {
    for (let i = 0; i < 40 && !text.includes("after-boundary"); i++) await setTimeout(50);
    assert.match(text, /-999999\.log[\s\S]*before-boundary[\s\S]*-1000000\.log[\s\S]*after-boundary/);
    for (const message of ["before-boundary", "after-boundary"]) assert.equal(text.split(message).length, 2);
  } finally {
    controller.abort();
    await reader;
    rmSync(home, { recursive: true, force: true });
  }
});

test("followLogs follows a reset rotation sequence after clearing in the same second", async t => {
  t.mock.timers.enable({ apis: ["Date"], now: new Date(2026, 11, 24, 12, 0, 2).getTime() });
  const home = mkdtempSync(path.join(tmpdir(), "dataagent-follow-sequence-"));
  const env = { DATAAGENT_HOME: home };
  const controller = new AbortController();
  const logger = createLogger({ env, maxBytes: 160 });
  logger.info("x".repeat(100));
  const base = logger.path;
  logger.info("rotated-record");
  assert.match(logger.path, /-000001\.log$/);
  createLogger({ file: "web", env }).info("web-record");
  let text = "";
  const reader = followLogs(env, { write(chunk) { text += chunk.toString(); } }, controller.signal);
  async function waitFor(message) {
    for (let i = 0; i < 40 && !text.includes(message); i++) await setTimeout(50);
    assert.ok(text.includes(message), text);
  }
  try {
    await waitFor("web-record"); // The backend's numbered file was read first.
    logger.clear();
    logger.info("after-clear");
    assert.equal(logger.path, base);
    await waitFor("after-clear");
    t.mock.timers.tick(2000);
    logger.info("later-append");
    assert.equal(logger.path, base);
    await waitFor("later-append");
    for (const message of ["rotated-record", "web-record", "after-clear", "later-append"]) {
      assert.equal(text.split(message).length, 2, text);
    }
  } finally {
    controller.abort();
    await reader;
    rmSync(home, { recursive: true, force: true });
  }
});

for (const change of ["clear-shorter", "clear-longer", "truncate"]) {
  test(`followLogs resets the offset after ${change} at the same path`, async t => {
    t.mock.timers.enable({ apis: ["Date"], now: Date.UTC(2026, 11, 21, 16, 58, 32) });
    const home = mkdtempSync(path.join(tmpdir(), "dataagent-follow-reset-"));
    const env = { DATAAGENT_HOME: home };
    const controller = new AbortController();
    const logger = createLogger({ env });
    logger.info("original-record");
    const name = logger.path;
    let text = "";
    const reader = followLogs(env, {
      write(chunk) {
        text += chunk.toString();
        if (chunk.includes("original-record")) {
          // Keep the reader's old handle open so the new file gets a different inode.
          if (change === "truncate") {
            writeFileSync(name, "fresh\n");
          } else {
            logger.clear();
            logger.info(change === "clear-longer" ? "fresh-" + "x".repeat(100) : "fresh");
          }
        } else if (chunk.includes("fresh")) {
          logger.info("later-append");
        }
      },
    }, controller.signal);
    try {
      for (let i = 0; i < 40 && !text.includes("later-append"); i++) await setTimeout(50);
      assert.equal(logger.path, name);
      for (const message of ["original-record", "fresh", "later-append"]) {
        assert.equal(text.split(message).length, 2, text);
      }
    } finally {
      controller.abort();
      await reader;
      rmSync(home, { recursive: true, force: true });
    }
  });
}

test("followLogs waits for drain before writing the first data chunk", async () => {
  const { EventEmitter } = await import("node:events");
  const home = mkdtempSync(path.join(tmpdir(), "dataagent-drain-"));
  const env = { DATAAGENT_HOME: home };
  const controller = new AbortController();
  const sink = new EventEmitter();
  const chunks = [];
  sink.write = chunk => { chunks.push(String(chunk)); return chunks.length > 1; };
  createLogger({ env }).info("buffered-message");
  const reader = followLogs(env, sink, controller.signal);
  try {
    for (let i = 0; i < 50 && chunks.length === 0; i++) await setTimeout(10);
    await setTimeout(50);
    assert.equal(chunks.length, 1);
    assert.match(chunks[0], /^==>/);
    sink.emit("drain");
    for (let i = 0; i < 50 && chunks.length === 1; i++) await setTimeout(10);
    assert.match(chunks[1], /buffered-message/);
  } finally { controller.abort(); await reader; rmSync(home, { recursive: true, force: true }); }
});
