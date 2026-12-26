#!/usr/bin/env node
"use strict";

// Cross-platform Python launcher used by .mcp.json and hooks.json.
//
// Usage: node run_with_python.js <import-check> <script-or-module> [args...]
//
// Resolution order:
//   1. DE_AGENT_PYTHON (explicit override)
//   2. VIRTUAL_ENV/Scripts/python.exe (Windows) or VIRTUAL_ENV/bin/python
//   3. <plugin>/python-runtime/runtime (bundled offline runtime)
//   4. <plugin>/.venv/Scripts/python.exe or <plugin>/.venv/bin/python
//   5. py -3 / python (Windows), python3 / python (POSIX)
//
// Node is used as the bootstrap because CodeAgent ships it on both platforms;
// the actual plugin code still runs under the resolved Python interpreter.

const { spawnSync } = require("child_process");
const path = require("path");

const ROOT = path.resolve(__dirname, "..");
const IS_WIN = process.platform === "win32";
const PYTHON_EXE = IS_WIN ? "python.exe" : "python";

function usable(value) {
  return Boolean(value) && !/^\$\{[^}]+\}$/.test(String(value).trim());
}

function normalize(value) {
  let text = String(value).trim();
  if (text.startsWith('"') && text.endsWith('"')) {
    text = text.slice(1, -1);
  }
  // Git Bash on Windows exposes paths as /c/Users/...; convert to C:\Users\...
  if (IS_WIN && /^\/[A-Za-z]\//.test(text)) {
    return `${text[1].toUpperCase()}:\\${text.slice(3).replace(/\//g, "\\")}`;
  }
  return text;
}

function prefixFor(command) {
  const base = path.basename(command).toLowerCase().replace(/\.exe$/, "");
  return base === "py" ? ["-3"] : [];
}

function candidates() {
  const list = [];
  if (usable(process.env.DE_AGENT_PYTHON)) {
    list.push(normalize(process.env.DE_AGENT_PYTHON));
  }
  if (usable(process.env.VIRTUAL_ENV)) {
    list.push(
      path.join(normalize(process.env.VIRTUAL_ENV), IS_WIN ? "Scripts" : "bin", PYTHON_EXE)
    );
  }
  list.push(
    path.join(ROOT, "python-runtime", "runtime", IS_WIN ? "python.exe" : path.join("bin", "python3"))
  );
  list.push(path.join(ROOT, ".venv", IS_WIN ? "Scripts" : "bin", PYTHON_EXE));
  if (IS_WIN) {
    list.push("py", "python");
  } else {
    list.push("python3", "python");
  }
  return list;
}

function canImport(command, moduleName) {
  const probe =
    `import sys; assert sys.version_info >= (3, 11), sys.version; ` +
    `import ${moduleName}`;
  const result = spawnSync(
    command,
    [...prefixFor(command), "-c", probe],
    { stdio: "ignore" }
  );
  return result.status === 0;
}

function main() {
  const [checkModule, script, ...args] = process.argv.slice(2);
  if (!checkModule || !script) {
    console.error("run_with_python: usage: node run_with_python.js <import-check> <script> [args...]");
    process.exit(2);
  }

  for (const candidate of candidates()) {
    if (!candidate) continue;
    if (!canImport(candidate, checkModule)) continue;

    const result = spawnSync(
      candidate,
      [...prefixFor(candidate), script, ...args],
      { stdio: "inherit" }
    );
    if (result.error) {
      console.error(`run_with_python: failed to start ${candidate}: ${result.error.message}`);
      process.exit(127);
    }
    process.exit(result.status === null ? 127 : result.status);
  }

  console.error(
    `de-agent: 未找到可导入 '${checkModule}' 的 Python；` +
      "请先激活 venv、设置 DE_AGENT_PYTHON，或安装 requirements.txt"
  );
  process.exit(127);
}

main();
