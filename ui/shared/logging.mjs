import { appendLog, boundedLogLine, clearLogFiles, logFiles, logLimits, readSize } from "./log-files.mjs";
import { homedir } from "node:os";
import path from "node:path";
import { format } from "node:util";

import { isSecretName, redactLogText, registerLogSecrets } from "./log-redaction.mjs";
export { redactLogText, registerLogSecrets } from "./log-redaction.mjs";

const files = new Set(["backend", "web", "tui"]);

export function logDirectory(file, env = process.env) {
  if (!files.has(file)) throw new Error("Unknown log destination");
  const raw = env.DATAAGENT_HOME?.trim() || path.join(homedir(), ".dataagent");
  const home = raw === "~" || raw.startsWith("~/") ? path.join(homedir(), raw.slice(1)) : raw;
  return path.resolve(home, "runtime", "logs", file);
}

export function logPath(file, env = process.env) {
  const dir = logDirectory(file, env);
  return logFiles(dir, file).at(-1) ?? dir;
}

function clean(value, seen = new WeakSet()) {
  if (typeof value === "string") return redactLogText(value);
  if (typeof value === "bigint") return String(value);
  if (!value || typeof value !== "object") return value;
  if (seen.has(value)) return "[Circular]";
  seen.add(value);
  if (value instanceof Error) return clean({ name: value.name, message: value.message, stack: value.stack, cause: value.cause, ...value }, seen);
  if (Array.isArray(value)) return value.map(item => clean(item, seen));
  return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, isSecretName(key) ? "[REDACTED]" : clean(item, seen)]));
}

function field(value) {
  return typeof value === "string" && !/[\s"=|]/u.test(value) ? value : JSON.stringify(value);
}

const fieldOrder = ["threadId", "runId", "requestId", "event", "stage", "code"];

function formatText(record, file) {
  const { timestamp, level, component, message: rawMessage, ...fields } = record;
  delete fields.module;
  const prefix = [timestamp, level === "WARN" ? "WARNING" : level, field(component || file)];
  let message = String(rawMessage);
  const stack = fields.stack ?? fields.error?.stack;
  delete fields.stack;
  if (fields.error?.stack) {
    fields.error = { ...fields.error };
    delete fields.error.stack;
  }
  if (stack) message += "\n" + stack;
  for (const key of new Set([...fieldOrder, ...Object.keys(fields)])) {
    const value = fields[key];
    if (value == null || value === "") continue;
    prefix.push(field(key) + "=" + field(value));
  }
  return prefix.join(" ") + " | " + message.replace(/\r\n?|\n/g, "\n\t");
}

const levels = { DEBUG: 10, INFO: 20, WARNING: 30, WARN: 30, ERROR: 40, CRITICAL: 50 };

export function createLogger({ file = "backend", component = file, env = process.env, directory, maxBytes, totalMaxBytes } = {}) {
  if (!files.has(file)) throw new Error("Unknown log destination");
  const dir = directory ?? logDirectory(file, env);
  const configuredLevel = env.DATAAGENT_FILE_LOG_LEVEL?.trim().toUpperCase();
  if (configuredLevel !== undefined && !["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"].includes(configuredLevel)) {
    throw new Error("DATAAGENT_FILE_LOG_LEVEL must be DEBUG, INFO, WARNING, ERROR or CRITICAL");
  }
  const fileThreshold = levels[configuredLevel ?? (file === "backend" ? "INFO" : "DEBUG")];
  const limits = logLimits(file, env, maxBytes, totalMaxBytes);
  // Minimum Python capture record with level, component, truncation marker and newline.
  const executionLimit = file === "backend" ? readSize(env, "DATAAGENT_EXECUTION_LOG_MAX_BYTES", 4096, undefined, 79) : undefined;
  let warned = false;
  const write = (level, message, metadata = {}, { persist = true, echo } = {}) => {
    try {
      registerLogSecrets(Object.entries(env).filter(([key]) => isSecretName(key)).map(([, value]) => value));
      const record = clean({ ...metadata, ...(metadata.message ? { errorMessage: metadata.message } : {}), timestamp: metadata.timestamp ?? new Date().toISOString(), level, component: metadata.component ?? component, message });
      // The owning launcher collects this process's output through this same writer.
      if (env.DATAAGENT_LOG_CAPTURE === file) {
        if (persist) process.stderr.write(JSON.stringify(record) + "\n");
        return;
      }
      let line = formatText(record, file) + "\n";
      // Launcher-only credentials can expand to longer placeholders after Python capture.
      if (executionLimit && (metadata.component ?? component) === "dataagent.execution" && level === "DEBUG") {
        line = boundedLogLine(line, executionLimit).toString("utf8");
      }
      echo?.write(line);
      if (!persist || (levels[level.toUpperCase()] ?? levels.INFO) < fileThreshold) return;
      appendLog(dir, file, line, limits);
    } catch {
      if (!warned) { warned = true; process.stderr.write(`DataAgent: unable to write ${file}.log\n`); }
    }
  };
  return {
    get path() { return logFiles(dir, file).at(-1) ?? dir; },
    clear() { clearLogFiles(dir, file); },
    write, file, env,
    debug: (message, metadata) => write("DEBUG", message, metadata),
    info: (message, metadata) => write("INFO", message, metadata),
    warn: (message, metadata) => write("WARN", message, metadata),
    error: (message, errorOrMetadata, metadata) => write("ERROR", message,
      errorOrMetadata instanceof Error ? { ...metadata, error: errorOrMetadata }
        : errorOrMetadata != null && typeof errorOrMetadata !== "object"
          ? { ...metadata, error: { message: String(errorOrMetadata) } }
          : { ...errorOrMetadata, ...metadata }),
  };
}

/** Buffer whole lines so credentials split across chunks are redacted before any output. */
export function captureOutput(logger, { stage = "run", level = "INFO", echo } = {}) {
  let pending = "";
  const emit = line => {
    if (!line) return;
    let record;
    try { record = JSON.parse(line); } catch { /* Plain output from a child process. */ }
    if (typeof record?.message !== "string" || typeof record.level !== "string" || typeof record.component !== "string") {
      logger.write(level, line, { stage }, { echo });
      return;
    }
    const { message, level: severity, ...metadata } = record;
    const value = logger.file === "backend" ? levels[severity.toUpperCase()] : undefined;
    const threshold = levels[logger.env?.DATAAGENT_CONSOLE_LOG_LEVEL?.trim().toUpperCase()] ?? 20;
    logger.write(severity, message, metadata, {
      echo: value === undefined || value >= threshold ? echo : undefined,
    });
  };
  return {
    append(chunk) { pending += String(chunk); let end; while ((end = pending.indexOf("\n")) >= 0) { emit(pending.slice(0, end)); pending = pending.slice(end + 1); } },
    flush() { emit(pending); pending = ""; },
  };
}

const consoleInstalled = Symbol.for("dataagent.consoleLogging");
export function installConsoleLogging(options) {
  if (globalThis[consoleInstalled]) return;
  globalThis[consoleInstalled] = true;
  const logger = createLogger(options);
  for (const [method, level] of [["log", "INFO"], ["info", "INFO"], ["warn", "WARN"], ["error", "ERROR"]]) {
    const original = console[method].bind(console);
    console[method] = (...args) => {
      const message = format(...args);
      logger.write(level, message, { stage: "run" }, { echo: { write: line => original(line.slice(0, -1)) } });
    };
  }
}
