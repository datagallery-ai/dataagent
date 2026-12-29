import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { existsSync, mkdtempSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { mkdtemp, readdir, readFile, writeFile, mkdir, rm } from "node:fs/promises";
import { createServer } from "node:http";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { readServerListen } from "../../ui/shared/server-listen.mjs";
import { pythonControlPlaneLaunch, resolveStackRuntimeConfig } from "../stack-runtime-config.mjs";
import { parseDeployArgs } from "./args.mjs";
import { isProcessAlive, readDeploymentState, startManagedStack, stopManagedStack, writeDeploymentState } from "./process-state.mjs";
import {
  configureDeploymentInteractively,
  collectManagedPorts,
  apiListenFromState,
  healthProbeUrls,
  inspectWritablePath,
  main,
  managedWebStartArgs,
  prepareStartEnvironment,
  resolveTuiRuntimeUrl,
  runDeploymentDoctor,
  webListenFromState
} from "./cli.mjs";

// Use the test fixture's Home and Python environment.
process.env.DATAAGENT_HOME = mkdtempSync(path.join(os.tmpdir(), "dataagent-deploy-test-home-"));
delete process.env.UV_PROJECT_ENVIRONMENT;

function createAsk(answers) {
  const queue = [...answers];
  return async () => {
    if (queue.length === 0) throw new Error("unexpected prompt");
    return queue.shift();
  };
}

test("health probes use the configured web and api hosts", () => {
  const home = mkdtempSync(path.join(os.tmpdir(), "df-listen-"));
  writeFileSync(path.join(home, "config.yaml"), JSON.stringify({
    server: { host: "0.0.0.0", port: 8877 }
  }));
  const env = { DATAAGENT_HOME: home };
  try {
    assert.deepEqual(healthProbeUrls(env, { host: "::1", port: "3000" }), {
      apiBaseUrl: "http://0.0.0.0:8877",
      webUrl: "http://[::1]:3000"
    });
    assert.equal(
      resolveTuiRuntimeUrl(env),
      "http://127.0.0.1:8877/api/v1/runs"
    );
    writeFileSync(path.join(home, "config.yaml"), JSON.stringify({
      server: { host: "::", port: 8877 }
    }));
    assert.deepEqual(healthProbeUrls(env, { host: "::", port: "3000" }), {
      apiBaseUrl: "http://[::]:8877",
      webUrl: "http://[::]:3000"
    });
    assert.equal(
      resolveTuiRuntimeUrl(env),
      "http://[::1]:8877/api/v1/runs"
    );
  } finally {
    rmSync(home, { recursive: true, force: true });
  }
});

test("later commands use the API address recorded at start", () => {
  const home = mkdtempSync(path.join(os.tmpdir(), "df-listen-"));
  writeFileSync(path.join(home, "config.yaml"), JSON.stringify({
    server: { host: "127.0.0.1", port: 8790 }
  }));
  const env = { DATAAGENT_HOME: home };
  const saved = { host: "0.0.0.0", port: "8877" };
  try {
    assert.deepEqual(healthProbeUrls(env, { host: "127.0.0.1", port: "3000" }, saved), {
      apiBaseUrl: "http://0.0.0.0:8877",
      webUrl: "http://127.0.0.1:3000"
    });
    assert.equal(
      resolveTuiRuntimeUrl(env, null, saved),
      "http://127.0.0.1:8877/api/v1/runs"
    );
    assert.equal(
      resolveTuiRuntimeUrl(env, null, { host: "10.0.0.8", port: "8802" }),
      "http://10.0.0.8:8802/api/v1/runs"
    );
    assert.deepEqual(
      apiListenFromState({
        listen: { webHost: "127.0.0.1", apiHost: "0.0.0.0", configPath: "team.yaml" },
        ports: { web: 3000, api: 8877 }
      }),
      { host: "0.0.0.0", port: "8877" }
    );
    assert.equal(
      apiListenFromState({ ports: { api: 8787 }, listen: { webHost: "127.0.0.1" } }),
      null
    );
  } finally {
    rmSync(home, { recursive: true, force: true });
  }
});

test("a running deployment remembers the web listen host", () => {
  assert.deepEqual(
    webListenFromState({ ports: { web: 3000 }, listen: { webHost: "::1" } }),
    { host: "::1", port: "3000" }
  );
  assert.deepEqual(
    webListenFromState({ ports: { web: 3000 } }, { host: "127.0.0.1", port: "3000" }),
    { host: "127.0.0.1", port: "3000" }
  );
});

test("relative config and env flags stay anchored when the stack cwd changes", () => {
  const outside = realpathSync(mkdtempSync(path.join(os.tmpdir(), "df-caller-")));
  const repo = realpathSync(mkdtempSync(path.join(os.tmpdir(), "df-repo-")));
  const env = { DATAAGENT_HOME: outside };
  const selected = path.join(outside, "review-team.yaml");
  const dotenv = path.join(outside, "launch.env");
  writeFileSync(selected, JSON.stringify({ server: { host: "0.0.0.0", port: "$env{TEST_DEPLOY_PORT}" } }));
  writeFileSync(dotenv, "TEST_DEPLOY_PORT=8877\n");
  const previous = process.cwd();
  try {
    process.chdir(outside);
    const parsed = parseDeployArgs(["start", "--config", "./review-team.yaml", "--env-file", "./launch.env"]);
    assert.equal(parsed.config, selected);
    assert.equal(parsed.envFile, dotenv);
    const startArgs = managedWebStartArgs({ host: "127.0.0.1", port: "3000" }, parsed.config, parsed.envFile);
    assert.deepEqual(startArgs.slice(-4), ["--config", selected, "--env-file", dotenv]);

    process.chdir(repo);
    assert.deepEqual(readServerListen(env, parsed.config, parsed.envFile), { host: "0.0.0.0", port: "8877" });
    assert.throws(
      () => readServerListen(env, "review-team.yaml"),
      /Configuration file does not exist: review-team\.yaml/,
    );
    writeFileSync(
      path.join(repo, "review-team.yaml"),
      JSON.stringify({ server: { host: "127.0.0.1", port: 1 } }),
    );
    assert.equal(readServerListen(env, "review-team.yaml").port, "1");
    const child = resolveStackRuntimeConfig(env, startArgs);
    assert.equal(child.configPath, selected);
    assert.equal(child.envFile, dotenv);
    assert.equal(child.apiPort, "8877");
    assert.deepEqual(
      pythonControlPlaneLaunch(repo, env, child.configPath, child.envFile).args.slice(-4),
      ["--config", selected, "--env-file", dotenv],
    );
  } finally {
    process.chdir(previous);
    rmSync(outside, { recursive: true, force: true });
    rmSync(repo, { recursive: true, force: true });
  }
});

test("deploy start uses the same web host and port flags as npm run start", () => {
  assert.deepEqual(managedWebStartArgs({ host: "127.0.0.1", port: "3310" }), [
    "--api", "--web", "--web-host", "127.0.0.1", "--web-port", "3310"
  ]);
  assert.deepEqual(managedWebStartArgs({}), [
    "--api", "--web", "--web-host", "127.0.0.1", "--web-port", "3000"
  ]);
  assert.deepEqual(managedWebStartArgs({ host: "127.0.0.1", port: "3000" }, "team.yaml"), [
    "--api", "--web", "--web-host", "127.0.0.1", "--web-port", "3000", "--config", "team.yaml"
  ]);
});

test("first run selects Web and API ports with defaults", async () => {
  const lines = [];
  const root = await mkdtemp(path.join(os.tmpdir(), "df-cli-"));
  await mkdir(path.join(root, "ui/web"), { recursive: true });
  const result = await configureDeploymentInteractively({
    root,
    sourceText: "",
    reconfigure: false,
    nonInteractive: false,
    ask: createAsk(["1", "1", ""]),
    print: (line) => lines.push(String(line)),
    probe: async () => ({ available: true, owner: null })
  });
  assert.equal(result.web.port, "3000");
  assert.equal(result.listen.port, "8790");
});

test("an existing Home env file skips prompts", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "df-cli-kept-"));
  await mkdir(path.join(root, "ui/web"), { recursive: true });
  const source = "NOTE=left-alone\n";
  let asked = 0;
  const result = await configureDeploymentInteractively({
    root,
    sourceText: source,
    reconfigure: false,
    nonInteractive: false,
    ask: async () => {
      asked += 1;
      throw new Error("must not prompt");
    },
    print: () => {},
    probe: async () => ({ available: true, owner: null })
  });
  assert.equal(asked, 0);
  assert.equal(result.web.port, "3000");
});

test("non-interactive never calls ask and uses loopback defaults", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "df-cli-"));
  await mkdir(path.join(root, "ui/web"), { recursive: true });
  const result = await configureDeploymentInteractively({
    root,
    sourceText: "",
    reconfigure: false,
    nonInteractive: true,
    ask: async () => assert.fail("must not prompt"),
    print: () => {},
    probe: async () => ({ available: true, owner: null })
  });
  assert.equal(result.web.port, "3000");
  assert.equal(result.web.host, "127.0.0.1");
});

test("port menu rejects n with explicit hint", async () => {
  const lines = [];
  const root = await mkdtemp(path.join(os.tmpdir(), "df-cli-"));
  await mkdir(path.join(root, "ui/web"), { recursive: true });
  const ask = createAsk(["n", "1", "1", ""]);
  await configureDeploymentInteractively({
    root,
    sourceText: "",
    reconfigure: false,
    nonInteractive: false,
    ask,
    print: (line) => lines.push(String(line)),
    probe: async () => ({ available: true, owner: null })
  });
  assert.match(lines.join("\n"), /请输入 1 或 2/);
});

test("port menu aborts after too many invalid choices", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "df-cli-"));
  await mkdir(path.join(root, "ui/web"), { recursive: true });
  await assert.rejects(
    () =>
      configureDeploymentInteractively({
        root,
        sourceText: "",
        reconfigure: false,
        nonInteractive: false,
        ask: createAsk(["n", "n", "n", "n", "n"]),
        print: () => {},
        probe: async () => ({ available: true, owner: null })
      }),
    /too many invalid choices/
  );
});

test("collectManagedPorts ignores ports without a verified running state", async () => {
  const bare = await collectManagedPorts();
  assert.deepEqual([...bare], []);

  const deadPid = await collectManagedPorts(
    {
      pid: 99999999,
      launchId: "launch-1",
      ports: { web: 3310, api: 8877 }
    }
  );
  assert.deepEqual([...deadPid], []);
});

test("collectManagedPorts marks state ports only when pid is alive and launchId verifies", async () => {
  const unmanaged = await collectManagedPorts(
    {
      pid: process.pid,
      launchId: "expected-launch",
      ports: { web: 3310, api: 8877 }
    },
    {
      readLaunchId: async () => "other-launch",
      forceLaunchIdCheck: true
    }
  );
  assert.deepEqual([...unmanaged], []);

  const managed = await collectManagedPorts(
    {
      pid: process.pid,
      launchId: "launch-1",
      ports: { web: 3310, api: 8877 }
    },
    {
      readLaunchId: async () => "launch-1",
      forceLaunchIdCheck: true
    }
  );
  assert.deepEqual([...managed].sort((a, b) => a - b), [3310, 8877]);
});

test("non-interactive fails when ports are occupied without a running managed state", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "df-cli-occupied-"));
  await mkdir(path.join(root, "ui/web"), { recursive: true });
  const source = `LLM_MODEL=qwen-plus\nDATAAGENT_HOME=${path.join(root, "home")}\n`;

  await assert.rejects(
    () =>
      configureDeploymentInteractively({
        root,
        sourceText: source,
        reconfigure: false,
        nonInteractive: true,
        ask: async () => assert.fail("must not prompt"),
        print: () => {},
        probe: async () => ({ available: false, owner: "nginx pid=42" })
      }),
    /already in use/i
  );
});

test("non-interactive deployment checks the requested bind address", async t => {
  if (process.platform !== "linux") return t.skip("fixture uses two Linux loopback addresses");
  const listener = createServer();
  await new Promise(resolve => listener.listen(0, "127.0.0.1", resolve));
  t.after(() => new Promise(resolve => listener.close(resolve)));
  const web = { host: "127.0.0.2", port: String(listener.address().port) };
  const result = await configureDeploymentInteractively({
    sourceText: "", nonInteractive: true, web, processEnv: process.env,
    ask: async () => assert.fail("must not prompt")
  });
  assert.deepEqual(result.web, web);
});

test("interactive deploy checks explicit ports without asking", async t => {
  const root = await mkdtemp(path.join(os.tmpdir(), "df-cli-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const home = path.join(root, "home");
  const selected = path.join(root, "team.yaml");
  await mkdir(home, { recursive: true });
  await writeFile(
    path.join(home, "config.yaml"),
    `${JSON.stringify({ server: { host: "10.0.0.1", port: 8801 } })}\n`
  );
  await writeFile(
    selected,
    `${JSON.stringify({ server: { host: "0.0.0.0", port: 8877 } })}\n`
  );
  const configure = available => configureDeploymentInteractively({
    root,
    sourceText: `LLM_MODEL=qwen-plus\nDATAAGENT_HOME=${path.join(root, "home")}\n`,
    reconfigure: true,
    fixedWebPort: true,
    ask: async () => assert.fail("must not prompt"),
    print: () => {},
    probe: async () => ({ available, owner: null }),
    processEnv: { DATAAGENT_HOME: home },
    configPath: selected,
    web: { host: "127.0.0.1", port: "3000" }
  });
  await assert.rejects(configure(false), /Web port 3000 is already in use/);
  const result = await configure(true);
  assert.equal(result.web.port, "3000");
  assert.equal(result.listen.host, "0.0.0.0");
  assert.equal(result.listen.port, "8877");
});

test("runDeploymentDoctor reports os, deps, config, ports, permissions, disk, pid, and health", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "df-cli-doctor-"));
  await mkdir(path.join(root, "storage"), { recursive: true });
  await writeFile(
    path.join(root, ".env"),
    `LLM_MODEL=qwen-plus\nDATAAGENT_HOME=${path.join(root, "home")}\n`
  );
  const beforeEntries = await readdir(path.join(root, "storage"));
  const lines = [];
  const result = await runDeploymentDoctor(root, {
    print: (line) => lines.push(line),
    run: async (command, args = []) => {
      const key = [command, ...args].join(" ");
      if (key === "node --version") return { stdout: "v22.14.0\n" };
      if (key === "npm --version") return { stdout: "10.9.0\n" };
      throw new Error(`missing mock for ${key}`);
    },
    probe: async () => ({ available: true, owner: null })
  });
  const joined = lines.join("\n");
  assert.match(joined, /^os: /m);
  assert.match(joined, /^arch: /m);
  assert.match(joined, /dependency node: ok/);
  assert.match(joined, /config: listen address checked.*backend schema skipped/);
  assert.match(joined, /config web=http:\/\/127\.0\.0\.1:3000/);
  assert.match(joined, /port web 3000: available/);
  assert.match(joined, /permissions storage: writable/);
  assert.match(joined, /disk free:/);
  assert.match(joined, /pid: none/);
  assert.match(joined, /health: skipped/);
  assert.ok(result.lines.length >= 8);
  const afterEntries = await readdir(path.join(root, "storage"));
  assert.deepEqual(afterEntries, beforeEntries);
  assert.ok(afterEntries.every((entry) => !entry.startsWith(".doctor-write-")));
});

test("doctor probes configured sources without downloads or credential disclosure", async t => {
  const root = await mkdtemp(path.join(os.tmpdir(), "df-doctor-sources-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const home = path.join(root, "home");
  await mkdir(home);
  await writeFile(path.join(home, "config.yaml"), JSON.stringify({ server: { host: "127.0.0.1", port: 38473 } }));
  const requests = [];
  const commands = [];
  const result = await runDeploymentDoctor(root, {
    env: { DATAAGENT_HOME: home, UV_PYTHON: "/opt/python 3.12/bin/python", UV_DEFAULT_INDEX: "https://mirror.example/simple/" },
    run: async (command, args) => {
      commands.push([command, ...args]);
      if (args.join(" ") === "config get registry") return { stdout: "https://svc:fixture-password@registry.example/npm/?token=fixture-query\n" };
      if (command === "uv" && args[0] === "python") return { stdout: "3.12.10\n" };
      return { stdout: command === "node" ? "v22.14.0" : command === "uv" ? "uv 0.8.0" : "10.9.0" };
    },
    fetch: async (url, options) => {
      assert.equal(options.method, "HEAD");
      assert.equal(url.username + url.password, "");
      if (url.host === "registry.example") {
        assert.equal(options.headers.Authorization, `Basic ${Buffer.from("svc:fixture-password").toString("base64")}`);
      }
      requests.push(url.href);
      return new Response(null, { status: 200 });
    },
    probe: async () => ({ available: true }),
  });
  assert.equal(requests.length, 2);
  assert.ok(commands.some(args => args.includes("/opt/python 3.12/bin/python") && args.includes("--no-python-downloads")));
  assert.match(result.lines.join("\n"), /source npm: https:\/\/registry\.example\/npm\/ HTTP 200/);
  assert.match(result.lines.join("\n"), /python local: 3.12.10/);
  assert.match(result.lines.join("\n"), /api=http:\/\/127\.0\.0\.1:38473/);
  assert.doesNotMatch(result.lines.join("\n"), /fixture-password|fixture-query/);
});

for (const override of [false, true]) {
  test(`doctor ${override ? "prefers process variables" : "uses Home installer settings"} for Python and download sources`, async t => {
    const root = await mkdtemp(path.join(os.tmpdir(), "df-doctor-env-"));
    t.after(() => rm(root, { recursive: true, force: true }));
    const home = path.join(root, "home");
    await mkdir(home);
    await writeFile(path.join(root, ".env"), "UV_DEFAULT_INDEX=https://ignored.example/simple/\n");
    await writeFile(path.join(home, ".env"), [
      "TEST_MODEL_SECRET=keep-in-home",
      'MIRROR_HOST=file.example',
      'UV_DEFAULT_INDEX="https://${MIRROR_HOST}/simple/" # mirror',
      'UV_PYTHON="/file/python" # interpreter',
      "npm_config_registry=https://file.example/npm/",
      "DATAAGENT_NODE_PACKAGE_URL=https://file.example/node.rpm",
    ].join("\n"));
    const env = override ? {
      UV_DEFAULT_INDEX: "https://process.example/simple/",
      UV_PYTHON: "/process/python",
      npm_config_registry: "https://process.example/npm/",
      DATAAGENT_NODE_PACKAGE_URL: "https://process.example/node.rpm",
    } : {};
    env.DATAAGENT_HOME = home;
    const expected = override ? "process" : "file";
    const requests = [];
    const result = await runDeploymentDoctor(root, {
      env,
      run: async (command, args, options) => {
        if (args.join(" ") === "config get registry") {
          assert.equal(options.env.TEST_MODEL_SECRET, undefined);
          assert.equal(options.env.UV_DEFAULT_INDEX, `https://${expected}.example/simple/`);
          return { stdout: options.env.npm_config_registry };
        }
        if (command === "uv" && args[0] === "python") {
          assert.equal(args[2], `/${expected}/python`);
          assert.equal(options.env.UV_PYTHON, `/${expected}/python`);
          return { stdout: "3.12.10" };
        }
        return { stdout: command === "node" ? "v22.12.0" : command === "uv" ? "uv 0.11.11" : "10.9.0" };
      },
      fetch: async url => { requests.push(url.href); return new Response(null, { status: 200 }); },
      probe: async () => ({ available: true }),
    });
    assert(requests.includes(`https://${expected}.example/simple/`));
    assert(requests.includes(`https://${expected}.example/npm/`));
    assert(!requests.includes("https://file.example/node.rpm"));
    assert.equal(requests.includes("https://process.example/node.rpm"), override);
    assert.match(result.lines.join("\n"), /python local: 3.12.10/);
  });
}

test("inspectWritablePath checks access without creating files", async t => {
  const root = await mkdtemp(path.join(os.tmpdir(), "df-writable-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const missingChild = path.join(root, "storage", "nested");
  const result = await inspectWritablePath(missingChild);
  assert.equal(result.writable, true);
  assert.equal(result.exists, false);
  assert.equal(existsSync(missingChild), false);
  assert.equal(existsSync(path.join(root, "storage")), false);
  await writeFile(path.join(root, "storage"), "not a directory");
  assert.equal((await inspectWritablePath(missingChild)).writable, false);
});

test("runDeploymentDoctor reports actionable fix for stale launchId state", async (t) => {
  if (process.platform !== "linux") {
    t.skip("proc launchId verification is Linux-only");
    return;
  }

  const root = await mkdtemp(path.join(os.tmpdir(), "df-cli-doctor-stale-"));
  await mkdir(path.join(root, "storage/run"), { recursive: true });
  const home = path.join(root, "home");
  await mkdir(home);
  await writeFile(path.join(home, ".env"), "LLM_MODEL=qwen-plus\n");
  await writeFile(
    path.join(root, "storage/run/deployment.json"),
    `${JSON.stringify({
      pid: process.pid,
      launchId: "not-this-process",
      status: "healthy",
      startedAt: "2026-07-26T00:00:00.000Z",
      ports: { web: 3000, api: 8787 }
    })}\n`
  );

  const lines = [];
  await runDeploymentDoctor(root, {
    env: { DATAAGENT_HOME: home },
    print: (line) => lines.push(line),
    run: async (command, args = []) => {
      const key = [command, ...args].join(" ");
      if (key === "node --version") return { stdout: "v22.14.0\n" };
      if (key === "npm --version") return { stdout: "10.9.0\n" };
      throw new Error(`missing mock for ${key}`);
    },
    probe: async () => ({ available: true, owner: null })
  });
  const joined = lines.join("\n");
  assert.match(joined, /stale/i);
  assert.match(joined, /\.\/deploy\.sh stop/);
  assert.match(joined, /permissions \.env: present mode=/);
});
for (const target of ["running", "explicit", "stale"]) test(`doctor selects the ${target === "stale" ? "Home" : target} configuration`, async t => {
  const root = await mkdtemp(path.join(os.tmpdir(), "df-cli-doctor-target-"));
  const home = path.join(root, "home");
  const savedConfig = path.join(root, "saved.yaml");
  const explicitConfig = path.join(root, "explicit.yaml");
  t.after(async () => {
    await stopManagedStack(root);
    await rm(root, { recursive: true, force: true });
  });
  await mkdir(home);
  await writeFile(path.join(home, "config.yaml"), "server:\n  port: 8791\n");
  await writeFile(savedConfig, "server:\n  host: 127.0.0.2\n  port: 8877\n");
  await writeFile(explicitConfig, "server:\n  host: 127.0.0.3\n  port: 9888\n");
  const env = { ...process.env, DATAAGENT_HOME: home };
  const saved = {
    ports: { web: 3411, api: 8877 },
    listen: { webHost: "127.0.0.2", apiHost: "127.0.0.2" },
    configPath: savedConfig
  };
  if (target === "stale") {
    await writeDeploymentState(root, {
      ...saved, pid: 99999999, pgid: 99999999, launchId: "exited-deployment"
    });
  } else {
    await startManagedStack(root, {
      ...saved, env, command: process.execPath, args: ["-e", "setInterval(() => {}, 1000)"]
    });
  }
  const { lines } = await runDeploymentDoctor(root, {
    ...(target === "explicit" ? { configPath: explicitConfig, webHost: "127.0.0.3", webPort: "3310" } : {}),
    env,
    run: async (command, args = []) => {
      const key = [command, ...args].join(" ");
      if (key === "node --version") return { stdout: "v22.14.0\n" };
      if (key === "npm --version") return { stdout: "10.9.0\n" };
      throw new Error(`missing mock for ${key}`);
    },
    probe: async () => ({ available: true }),
    healthOptions: { probeTimeoutMs: 100 }
  });
  const expected = {
    running: "config web=http://127.0.0.2:3411 api=http://127.0.0.2:8877",
    explicit: "config web=http://127.0.0.3:3310 api=http://127.0.0.3:9888",
    stale: "config web=http://127.0.0.1:3000 api=http://127.0.0.1:8791"
  }[target];
  assert.ok(lines.includes(expected), lines.join("\n"));
});

test("resolveTuiRuntimeUrl defaults to deployed API port", () => {
  const home = mkdtempSync(path.join(os.tmpdir(), "df-listen-"));
  writeFileSync(path.join(home, "config.yaml"), JSON.stringify({
    server: { host: "0.0.0.0", port: 8877 }
  }));
  try {
    assert.equal(
      resolveTuiRuntimeUrl({ DATAAGENT_HOME: home }),
      "http://127.0.0.1:8877/api/v1/runs"
    );
  } finally {
    rmSync(home, { recursive: true, force: true });
  }
  assert.equal(
    resolveTuiRuntimeUrl({}, "http://example/api/v1/runs"),
    "http://example/api/v1/runs"
  );
});

test("deploy tui inherits the terminal Home and connects only to the explicit runtime", async t => {
  const root = await mkdtemp(path.join(os.tmpdir(), "df-tui-attach-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const previousHome = process.env.DATAAGENT_HOME;
  const home = path.join(root, "terminal-home");
  process.env.DATAAGENT_HOME = home;
  t.after(() => { process.env.DATAAGENT_HOME = previousHome; });
  await writeFile(path.join(root, ".env"), "DATAAGENT_HOME=ignored-home\nREPO_ONLY_VAR=ignored\n");
  const requests = [];
  const selected = createServer((request, response) => {
    requests.push(request.url);
    response.writeHead(200).end();
  });
  await new Promise(resolve => selected.listen(0, "127.0.0.1", resolve));
  t.after(() => new Promise(resolve => selected.close(resolve)));
  const fallback = t.mock.method(globalThis, "fetch", async () => new Response(null, { status: 503 }));

  const target = `http://127.0.0.1:${selected.address().port}`;
  await mkdir(path.join(root, "storage/run"), { recursive: true });
  await writeFile(path.join(root, "storage/run/deployment.json"), JSON.stringify({
    ports: { api: 8790 }, listen: { apiHost: "127.0.0.1" },
  }));
  await mkdir(path.join(root, "ui/tui/dist"), { recursive: true });
  await writeFile(path.join(root, "ui/tui/dist/index.js"), `
    (async () => {
      const [flag, target] = process.argv.slice(2);
      const response = await fetch(new URL("/healthz", target));
      if (flag !== "--runtime-url" || !response.ok || process.env.REPO_ONLY_VAR || process.env.DATAAGENT_HOME !== ${JSON.stringify(home)}) process.exitCode = 1;
    })().catch(() => { process.exitCode = 1; });
  `);

  const result = await main(["tui", "--runtime-url", target], {
    root, print() {}, ask: createAsk([]),
  });
  assert.equal(result, 0);
  assert.equal(fallback.mock.callCount(), 0);
  assert.deepEqual(requests, ["/healthz"]);
});

async function preparePython(root) {
  const directory = process.platform === "win32" ? "Scripts" : "bin";
  const python = process.platform === "win32" ? "python.exe" : "python";
  const location = path.join(root, ".venv", directory);
  await mkdir(location, { recursive: true });
  // These lifecycle fixtures exercise JS guards. The real schema check runs in the deploy smoke.
  await writeFile(path.join(location, python), "#!/bin/sh\nexit 0\n", { mode: 0o755 });
}

test("start preflight only checks the existing artifacts", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "df-start-"));
  await mkdir(path.join(root, "ui/web/.next"), { recursive: true });
  await writeFile(path.join(root, "ui/web/.next/BUILD_ID"), "test");
  await preparePython(root);
  await prepareStartEnvironment(root);
  assert.equal(existsSync(path.join(root, "ui/web/.env.local")), false);
  assert.equal(existsSync(path.join(root, ".env")), false);
});

test("start refuses a missing Python environment instead of preparing it", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "df-start-python-"));
  try {
    await mkdir(path.join(root, "ui/web/.next"), { recursive: true });
    await writeFile(path.join(root, "ui/web/.next/BUILD_ID"), "fixture");
    await assert.rejects(() => prepareStartEnvironment(root, {}), /\.venv.*python.*deploy/);
    assert.equal(existsSync(path.join(root, ".venv")), false);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

function setTestEnv(t, key, value) {
  const previous = process.env[key];
  process.env[key] = value;
  t.after(() => {
    if (previous === undefined) delete process.env[key];
    else process.env[key] = previous;
  });
}

test("an unusable backend log directory does not mask the deployment failure", async t => {
  const root = await mkdtemp(path.join(os.tmpdir(), "df-deploy-log-error-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  setTestEnv(t, "DATAAGENT_HOME", root);
  await mkdir(path.join(root, "storage/run"), { recursive: true });
  await writeFile(path.join(root, "storage/run/deployment.json"), "[]");
  await mkdir(path.join(root, "runtime/logs"), { recursive: true });
  const blocked = path.join(root, "runtime/logs/backend");
  await writeFile(blocked, "not a directory");
  const lines = [];
  const result = await main(["deploy"], { root, print: line => lines.push(line), ask: createAsk([]) });
  const output = lines.join("\n");
  assert.equal(result, 1);
  assert.match(output, /deployment state must be an object/);
  assert.match(output, /现有数据未被修改/);
  assert.match(output, /日志目录不可用/);
  assert.ok(output.includes(blocked));
  assert.doesNotMatch(output, /完整日志/);
  assert.equal(await readFile(blocked, "utf8"), "not a directory");
});

test("standalone stop warns on invalid logging and terminates the managed service once", async t => {
  if (process.platform === "win32") return t.skip("process-group semantics are Unix-only");
  const root = await mkdtemp(path.join(os.tmpdir(), "df-stop-log-"));
  t.after(async () => {
    await stopManagedStack(root);
    await rm(root, { recursive: true, force: true });
  });
  const { pid } = await startManagedStack(root, {
    command: process.execPath, args: ["-e", "setInterval(() => {}, 1000)"],
  });
  setTestEnv(t, "DATAAGENT_BACKEND_LOG_MAX_SIZE", "0");
  let stderr = "";
  t.mock.method(process.stderr, "write", chunk => { stderr += chunk; return true; });
  const kill = t.mock.method(process, "kill");
  const result = await main(["stop"], { root, print: () => {}, ask: createAsk([]) });
  assert.equal(result, 0);
  assert.match(stderr, /DATAAGENT_BACKEND_LOG_MAX_SIZE/);
  const signals = kill.mock.calls.filter(call => call.arguments[1] === "SIGTERM");
  assert.equal(signals.length, 1);
  assert.equal(signals[0].arguments[0], -pid);
  assert.equal(isProcessAlive(pid), false);
  assert.equal(existsSync(path.join(root, "storage/run/deployment.json")), false);
});

for (const [command, key, value, expected = key] of [
  ["restart", "DATAAGENT_WEB_LOG_MAX_SIZE", "1023KB", "DATAAGENT_WEB_LOG_MAX_SIZE.*minimum 1MB"],
  ["restart", "DATAAGENT_BACKEND_LOG_TOTAL_MAX_SIZE", "5119KB", "DATAAGENT_BACKEND_LOG_TOTAL_MAX_SIZE.*minimum 5MB"],
  ["restart", "DATAAGENT_EXECUTION_LOG_MAX_SIZE", "78B", "DATAAGENT_EXECUTION_LOG_MAX_SIZE.*minimum 79B"],
  ["start", "DATAAGENT_FILE_LOG_LEVEL", "invalid"],
  ["deploy", "DATAAGENT_TUI_LOG_MAX_SIZE", "1KB", "DATAAGENT_TUI_LOG_MAX_SIZE.*minimum 1MB"],
  ["deploy", "DATAAGENT_FILE_LOG_LEVEL", "invalid"],
  // Restart does not build the TUI, so it must reach the artifact check.
  ["restart", "DATAAGENT_TUI_LOG_MAX_SIZE", "0", "BUILD_ID"],
]) test(`${command} preflight with invalid ${key}`, async t => {
  const root = await mkdtemp(path.join(os.tmpdir(), "df-log-preflight-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  setTestEnv(t, key, value);
  if (command === "deploy") {
    if (process.platform === "win32") return t.skip("fixture commands use sh");
    // Only dependency version probes should run before the deployment is rejected.
    for (const [tool, version] of [["node", process.version], ["npm", "10"], ["uv", "uv 0.8.0"]]) {
      await writeFile(path.join(root, tool), `#!/bin/sh\n[ "$1" = "--version" ] || exit 1\necho '${version}'\n`, { mode: 0o755 });
    }
    setTestEnv(t, "PATH", root + path.delimiter + process.env.PATH);
  }
  const lines = [];
  const result = await main([command], { root, print: line => lines.push(line), ask: createAsk([]) });
  assert.equal(result, 1);
  assert.match(lines.join("\n"), new RegExp(expected));
  if (key === "DATAAGENT_FILE_LOG_LEVEL") assert.doesNotMatch(lines.join("\n"), /完整日志/);
});

for (const blocked of ["config", "port", "legacy config", "web log limit"]) test(`restart preflights the selected ${blocked} before stopping the current service`, async t => {
  if (process.platform !== "linux") return t.skip("managed process verification uses procfs");
  const root = await mkdtemp(path.join(os.tmpdir(), "df-restart-config-"));
  t.after(async () => {
    await stopManagedStack(root);
    await rm(root, { recursive: true, force: true });
  });
  await mkdir(path.join(root, "ui/web/.next"), { recursive: true });
  await writeFile(path.join(root, "ui/web/.next/BUILD_ID"), "fixture");
  await preparePython(root);
  const { pid } = await startManagedStack(root, {
    command: process.execPath, args: ["-e", "setInterval(() => {}, 1000)"],
  });
  const lines = [];
  const server = createServer();
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  t.after(() => new Promise(resolve => server.close(resolve)));
  const port = server.address().port;
  if (blocked === "web log limit") setTestEnv(t, "DATAAGENT_WEB_LOG_MAX_SIZE", "0");
  if (blocked === "legacy config") {
    const statePath = path.join(root, "storage/run/deployment.json");
    const state = JSON.parse(await readFile(statePath, "utf8"));
    delete state.configPath;
    await writeFile(statePath, JSON.stringify({
      ...state, ports: { api: port }, listen: { apiHost: "127.0.0.1" }
    }));
  }
  const args = {
    config: ["--config", path.join(root, "missing.yaml")],
    port: ["--web-port", String(port)],
    "legacy config": [],
    "web log limit": []
  }[blocked];
  const result = await main(["restart", ...args], {
    root, print: line => lines.push(line), ask: createAsk([]),
  });
  assert.equal(result, 1);
  assert.match(lines.join("\n"), {
    config: /Configuration file does not exist/,
    port: /Web port .* already in use/,
    "legacy config": /prior config path was not recorded/,
    "web log limit": /DATAAGENT_WEB_LOG_MAX_SIZE/
  }[blocked]);
  assert.equal(isProcessAlive(pid), true);
});

test("start preflight uses the interpreter selected by the process environment", async t => {
  const root = await mkdtemp(path.join(os.tmpdir(), "df-start-env-priority-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const previous = process.env.UV_PROJECT_ENVIRONMENT;
  t.after(() => {
    if (previous === undefined) delete process.env.UV_PROJECT_ENVIRONMENT;
    else process.env.UV_PROJECT_ENVIRONMENT = previous;
  });
  await mkdir(path.join(root, "ui/web/.next"), { recursive: true });
  await writeFile(path.join(root, "ui/web/.next/BUILD_ID"), "fixture");
  await preparePython(root);
  process.env.UV_PROJECT_ENVIRONMENT = path.join(root, ".venv");
  await prepareStartEnvironment(root);
});

test("start rejects a missing Home before deployment preflight", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "df-start-missing-home-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const env = { ...process.env, HOME: root, USERPROFILE: root };
  delete env.DATAAGENT_HOME;
  const result = spawnSync(process.execPath, [fileURLToPath(new URL("./cli.mjs", import.meta.url)), "start"], {
    env, encoding: "utf8", timeout: 5000,
  });
  assert.equal(result.status, 1, result.stderr);
  assert.match(result.stderr, /DATAAGENT_HOME is required/);
  assert.equal(existsSync(path.join(root, ".dataagent")), false);
});

test("deploy start validates configuration with the selected Home and env file", async (t) => {
  if (process.platform === "win32") return t.skip("fixture interpreter uses a shebang");
  const root = realpathSync(await mkdtemp(path.join(os.tmpdir(), "df-start-home-sources-")));
  t.after(() => rm(root, { recursive: true, force: true }));
  const fallback = path.join(root, ".dataagent");
  const defaultHome = path.join(root, "from default");
  const fileHome = path.join(root, "from file");
  const processHome = path.join(root, "from process");
  const envFile = path.join(root, "launch.env");
  await mkdir(fallback);
  await writeFile(path.join(fallback, ".env"), `DATAAGENT_HOME="${defaultHome}"\n`);
  await writeFile(envFile, `DATAAGENT_HOME="${fileHome}"\n`);
  await writeFile(path.join(root, "empty.env"), "OTHER=value\n");
  await mkdir(path.join(root, "ui/web/.next"), { recursive: true });
  await writeFile(path.join(root, "ui/web/.next/BUILD_ID"), "fixture");
  await preparePython(root);
  await writeFile(path.join(root, ".venv/bin/python"), `#!/usr/bin/env node
console.error(JSON.stringify({ home: process.env.DATAAGENT_HOME, dotenv: process.argv.at(-1) }));
process.exit(1);
`);

  const script = `
    import { main } from ${JSON.stringify(new URL("./cli.mjs", import.meta.url).href)};
    process.exitCode = await main(process.argv.slice(1), { root: process.cwd() });
  `;
  const env = { ...process.env, HOME: root, USERPROFILE: root };
  for (const [processValue, args, expectedHome] of [
    ["", [], defaultHome],
    ["", ["--env-file", "launch.env"], fileHome],
    [processHome, ["--env-file", "launch.env"], processHome],
    ["", ["--env-file", "empty.env"], null],
  ]) {
    const result = spawnSync(process.execPath, ["--input-type=module", "-e", script, "--", "start", ...args], {
      cwd: root, env: { ...env, DATAAGENT_HOME: processValue }, encoding: "utf8", timeout: 5000,
    });
    assert.equal(result.status, 1, result.stderr);
    if (!expectedHome) {
      assert.match(result.stderr, /DATAAGENT_HOME is required/);
      assert.equal(result.stdout, "");
      continue;
    }
    assert.ok(result.stdout.includes(JSON.stringify({
      home: expectedHome, dotenv: args.length ? envFile : "",
    })), result.stdout || result.stderr);
  }
  assert.equal(existsSync(path.join(root, "storage/run/deployment.json")), false);
});

test("start reports missing dependencies without entering the installer", async (t) => {
  if (process.platform === "win32") return t.skip("fixture commands use bash");
  const root = await mkdtemp(path.join(os.tmpdir(), "df-start-dependencies-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  await preparePython(root);
  await mkdir(path.join(root, "ui/web/.next"), { recursive: true });
  await writeFile(path.join(root, "ui/web/.next/BUILD_ID"), "fixture");
  await mkdir(path.join(root, "bin"));
  await writeFile(path.join(root, "bin/npm"), "#!/bin/bash\nexit 1\n", { mode: 0o755 });
  await writeFile(path.join(root, "bin/uv"), "#!/bin/bash\necho 'uv 0.8.0'\n", { mode: 0o755 });
  const result = spawnSync(process.execPath, ["--input-type=module", "-e", `
    import { main } from ${JSON.stringify(new URL("./cli.mjs", import.meta.url).href)};
    process.exitCode = await main(["start"], {
      root: process.env.TEST_DEPLOY_ROOT,
      ask: async () => { throw new Error("unexpected install prompt"); },
    });
  `], {
    env: { ...process.env, TEST_DEPLOY_ROOT: root, DATAAGENT_HOME: path.join(root, "home"),
      PATH: `${path.join(root, "bin")}${path.delimiter}${process.env.PATH}` },
    encoding: "utf8", timeout: 5000,
  });
  assert.equal(result.status, 1, result.stderr);
  assert.match(result.stdout, /Missing dependencies: npm.*deploy/);
  assert.doesNotMatch(result.stdout, /unexpected install prompt/);
});

test("restart preflights the saved Home and env file before stopping the stack", async (t) => {
  if (process.platform === "win32") return t.skip("fixture interpreter uses a shebang");
  const root = realpathSync(await mkdtemp(path.join(os.tmpdir(), "df-restart-env-file-")));
  t.after(async () => {
    await stopManagedStack(root);
    await rm(root, { recursive: true, force: true });
  });
  const home = path.join(root, "saved-home");
  const alternate = path.join(root, "alternate-home");
  const caller = path.join(root, "caller");
  const saved = path.join(caller, "saved.env");
  const override = path.join(root, "override.env");
  await mkdir(caller);
  await mkdir(path.join(root, ".dataagent"));
  await writeFile(path.join(root, ".dataagent/.env"), `DATAAGENT_HOME="${alternate}"\n`);
  await writeFile(saved, "OTHER=value\n");
  await writeFile(override, `DATAAGENT_HOME="${alternate}"\n`);
  await mkdir(path.join(root, "ui/web/.next"), { recursive: true });
  await writeFile(path.join(root, "ui/web/.next/BUILD_ID"), "fixture");
  await preparePython(root);
  await writeFile(path.join(root, ".venv/bin/python"), `#!/usr/bin/env node
console.error(JSON.stringify({ home: process.env.DATAAGENT_HOME, dotenv: process.argv.at(-1), cwd: process.env.DATAAGENT_LAUNCH_CWD }));
process.exit(1);
`);
  const { pid } = await startManagedStack(root, {
    command: process.execPath, args: ["-e", "setInterval(() => {}, 1000)"],
    env: { ...process.env, DATAAGENT_HOME: home, DATAAGENT_LAUNCH_CWD: caller },
    home, envFile: saved, homeCwd: caller,
  });
  const state = await readDeploymentState(root);
  assert.equal(state.home, home);
  assert.equal(state.envFile, saved);
  assert.equal(state.homeCwd, caller);

  const script = `
    import { main } from ${JSON.stringify(new URL("./cli.mjs", import.meta.url).href)};
    process.exitCode = await main(process.argv.slice(1), { root: process.cwd() });
  `;
  const env = { ...process.env, HOME: root, USERPROFILE: root };
  const restart = (value, args = []) => spawnSync(process.execPath,
    ["--input-type=module", "-e", script, "--", "restart", ...args], {
      cwd: root, env: { ...env, DATAAGENT_HOME: value }, encoding: "utf8", timeout: 5000,
    });
  for (const [value, args, expected] of [
    ["", [], { home, dotenv: saved, cwd: caller }],
    ["", ["--env-file", override], { home: alternate, dotenv: override, cwd: root }],
    [alternate, [], { home: alternate, dotenv: saved, cwd: caller }],
  ]) {
    const result = restart(value, args);
    assert.equal(result.status, 1, result.stderr);
    assert.ok(result.stdout.includes(JSON.stringify(expected)), result.stdout || result.stderr);
    assert.equal(isProcessAlive(pid), true);
  }
  await rm(saved);
  const missing = restart("");
  assert.equal(missing.status, 1, missing.stderr);
  assert.match(missing.stdout + missing.stderr, /environment file does not exist/i);
  assert.equal(isProcessAlive(pid), true);
});

test("logs and doctor use the running deployment Home and env file", async (t) => {
  if (process.platform === "win32") return t.skip("fixture cleanup uses a Unix process group");
  const root = realpathSync(await mkdtemp(path.join(os.tmpdir(), "df-active-home-")));
  t.after(async () => {
    await stopManagedStack(root);
    await rm(root, { recursive: true, force: true });
  });
  const home = path.join(root, "active-home");
  const other = path.join(root, ".dataagent");
  const saved = path.join(root, "saved.env");
  const override = path.join(root, "override.env");
  await writeFile(saved, "TEST_ACTIVE_API_PORT=8877\n");
  await writeFile(override, `DATAAGENT_HOME="${other}"\nTEST_ACTIVE_API_PORT=9888\n`);
  for (const [directory, text] of [[home, "active-log-marker"], [other, "other-log-marker"]]) {
    await mkdir(path.join(directory, "runtime/logs/backend"), { recursive: true });
    await writeFile(path.join(directory, "runtime/logs/backend/backend_20990101000000.log"), text + "\n");
    await writeFile(path.join(directory, "config.yaml"), "server:\n  port: $env{TEST_ACTIVE_API_PORT}\n");
    await writeFile(path.join(directory, ".env"), "TEST_ACTIVE_API_PORT=8791\n");
  }
  await startManagedStack(root, {
    command: process.execPath, args: ["-e", "setInterval(() => {}, 1000)"],
    env: { ...process.env, DATAAGENT_HOME: home }, home, envFile: saved,
    ports: { web: 3000, api: 8877 }, listen: { webHost: "127.0.0.1", apiHost: "127.0.0.1" },
  });
  const env = { ...process.env, HOME: root, USERPROFILE: root, DATAAGENT_HOME: "" };
  delete env.TEST_ACTIVE_API_PORT;
  const script = `
    import { main } from ${JSON.stringify(new URL("./cli.mjs", import.meta.url).href)};
    process.exitCode = await main(process.argv.slice(1), { root: process.cwd() });
  `;
  for (const [args, marker] of [[[], "active-log-marker"], [["--env-file", override], "other-log-marker"]]) {
    const result = spawnSync(process.execPath, ["--input-type=module", "-e", script, "--", "logs", ...args], {
      cwd: root, env, encoding: "utf8", timeout: 1800,
    });
    assert.match(result.stdout, new RegExp(marker));
  }
  for (const [file, port] of [[undefined, 8877], [override, 9888]]) {
    const { lines } = await runDeploymentDoctor(root, {
      env, envFile: file,
      run: async command => ({ stdout: command === "node" ? "v22.12.0" : "10.9.0" }),
      fetch: async () => new Response(null, { status: 200 }),
      probe: async () => ({ available: true }),
      healthOptions: { probeTimeoutMs: 100 },
    });
    assert.ok(lines.includes(`environment file: ${file ?? saved}`), lines.join("\n"));
    assert.ok(lines.some(line => line.endsWith(`api=http://127.0.0.1:${port}`)), lines.join("\n"));
  }
});

test("status uses the terminal Home before the project env Home", async t => {
  const root = await mkdtemp(path.join(os.tmpdir(), "df-status-env-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  for (const [home, port] of [["file-home", 8877], ["terminal-home", 9988]]) {
    await mkdir(path.join(root, home));
    await writeFile(path.join(root, home, "config.yaml"), JSON.stringify({ server: { host: "127.0.0.1", port } }));
  }
  await writeFile(path.join(root, ".env"), `DATAAGENT_HOME=${JSON.stringify(path.join(root, "file-home"))}\n`);
  const result = spawnSync(process.execPath, ["--input-type=module", "-e", `
    import assert from "node:assert/strict";
    import { main } from ${JSON.stringify(new URL("./cli.mjs", import.meta.url).href)};
    const requests = [];
    globalThis.fetch = async url => { requests.push(url); return new Response(null, { status: 200 }); };
    assert.equal(await main(["status"], { root: process.env.TEST_DEPLOY_ROOT, print() {} }), 0);
    assert.equal(requests[0], "http://127.0.0.1:9988/healthz");
  `], {
    env: { ...process.env, TEST_DEPLOY_ROOT: root, DATAAGENT_HOME: path.join(root, "terminal-home") },
    encoding: "utf8", timeout: 5000,
  });
  assert.equal(result.status, 0, result.stderr);
});
