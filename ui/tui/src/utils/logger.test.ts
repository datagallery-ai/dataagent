import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { it } from "node:test";
import { initLogger } from "./logger.js";

it("records RUN_ERROR metadata and the original transport exception", () => {
  const directory = mkdtempSync(path.join(tmpdir(), "tui-logging-"));
  try {
    const logger = initLogger({ logDir: directory });
    logger.error("Run failed", { threadId: "thread-1", runId: "run-1", code: "MODEL_ERROR", message: "upstream failure" });
    logger.error("Stream failed", new Error("Bearer synthetic-token"), { threadId: "thread-1", runId: "run-2" });
    const text = readFileSync(logger.getLogFilePath(), "utf8");
    assert(text.includes('threadId=thread-1 runId=run-1 code=MODEL_ERROR errorMessage="upstream failure" | Run failed'));
    assert.match(text, /\n\t.*logger.test/);
    assert(!text.includes("synthetic-token"));
  } finally { rmSync(directory, { recursive: true, force: true }); }
});

it("allows TUI debug records through when the file threshold is DEBUG", () => {
  const previous = process.env.DATAAGENT_FILE_LOG_LEVEL;
  const directory = mkdtempSync(path.join(tmpdir(), "tui-file-debug-"));
  try {
    process.env.DATAAGENT_FILE_LOG_LEVEL = "DEBUG";
    const logger = initLogger({ logDir: directory });
    logger.debug("TUI debug detail");
    assert.match(readFileSync(logger.getLogFilePath(), "utf8"), /DEBUG tui \| TUI debug detail/);
  } finally {
    if (previous === undefined) delete process.env.DATAAGENT_FILE_LOG_LEVEL;
    else process.env.DATAAGENT_FILE_LOG_LEVEL = previous;
    rmSync(directory, { recursive: true, force: true });
  }
});
