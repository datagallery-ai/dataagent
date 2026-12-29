import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import test from "node:test";
import { readServerListen } from "../ui/shared/server-listen.mjs";
import { controlPlaneIsRunning } from "./stack-runner.mjs";
import { venvPython } from "../ui/shared/python-environment.mjs";
import {
  formatStackEndpoints,
  pythonControlPlaneLaunch,
  resolveStackRuntimeConfig,
  webLaunch,
} from "./stack-runtime-config.mjs";

test("uses native deployment defaults", () => {
  const config = resolveStackRuntimeConfig({ DATAAGENT_HOME: "/no/such/dataagent-home" });
  assert.equal(config.apiHost, "127.0.0.1");
  assert.equal(config.apiPort, "8790");
  assert.equal(config.webHost, "127.0.0.1");
  assert.equal(config.webPort, "3000");
});

test("startup uses the selected interpreter without exporting a synchronization policy", () => {
  const env = { UV_PROJECT_ENVIRONMENT: "custom env" };
  const launch = pythonControlPlaneLaunch("/project", env);
  assert.equal(launch.command, venvPython("/project/.", env));
  assert.deepEqual(launch.args, ["-m", "dataagent", "serve"]);
  assert.equal(launch.env, env);
  assert.equal(launch.env.UV_NO_SYNC, undefined);
});

test("web launch passes host and port only as next arguments", () => {
  const config = resolveStackRuntimeConfig({ DATAAGENT_HOME: "/no/such/test-home" }, ["--web-host", "127.0.0.2", "--web-port", "3310"]);
  const launch = webLaunch(config, { PATH: "/usr/bin", HOSTNAME: "10.0.0.8", PORT: "9" });
  assert.equal(launch.command, "npm");
  assert.deepEqual(launch.args, [
    "--prefix", "ui/web", "run", "start", "--",
    "--hostname", "127.0.0.2",
    "--port", "3310",
  ]);
  assert.equal(launch.env.PATH, "/usr/bin");
  assert.equal(launch.env.HOSTNAME, "10.0.0.8");
  assert.equal(launch.env.PORT, "9");
  assert.equal(launch.env.API_PROXY_TARGET, `http://${config.apiHost}:${config.apiPort}`);
});

test("prints actual configured endpoints", () => {
  const home = mkdtempSync(join(tmpdir(), "dataagent-listen-"));
  writeFileSync(join(home, "config.yaml"), JSON.stringify({
    server: { host: "0.0.0.0", port: 8877 },
  }));
  try {
    const config = resolveStackRuntimeConfig({
      DATAAGENT_HOME: home,
    }, ["--web-port", "3310"]);
    const output = formatStackEndpoints(config, { startApi: true, startWeb: true });
    assert.match(output, /http:\/\/0\.0\.0\.0:8877/);
    assert.match(output, /http:\/\/127\.0\.0\.1:3310/);
  } finally {
    rmSync(home, { recursive: true, force: true });
  }
});

test("rejects invalid ports", () => {
  assert.throws(() => resolveStackRuntimeConfig({ DATAAGENT_HOME: "/no/such/test-home" }, ["--web-port", " "]), /--web-port/);
  assert.throws(() => resolveStackRuntimeConfig({ DATAAGENT_HOME: "/no/such/test-home" }, ["--web-port", "70000"]), /--web-port/);
});

test("web address comes from start flags", () => {
  const config = resolveStackRuntimeConfig({ DATAAGENT_HOME: "/no/such/test-home" }, ["--web-host", "192.168.1.9", "--web-port", "3310"]);
  assert.equal(config.webHost, "192.168.1.9");
  assert.equal(config.webPort, "3310");
  const defaults = resolveStackRuntimeConfig({ DATAAGENT_HOME: "/no/such/test-home" });
  assert.equal(defaults.webHost, "127.0.0.1");
  assert.equal(defaults.webPort, "3000");
});

test("web listen flags require a value", () => {
  assert.throws(() => resolveStackRuntimeConfig({ DATAAGENT_HOME: "/no/such/test-home" }, ["--web-host"]), /--web-host requires a value/);
  assert.throws(() => resolveStackRuntimeConfig({ DATAAGENT_HOME: "/no/such/test-home" }, ["--web-port", "--web"]), /--web-port requires a value/);
  assert.throws(() => resolveStackRuntimeConfig({ DATAAGENT_HOME: "/no/such/test-home" }, ["--env-file", "--api"]), /--env-file requires a value/);
});

test("control plane probe accepts the conversation health envelope", async () => {
  const ready = await controlPlaneIsRunning("http://127.0.0.1:8790", async () => Response.json({
    success: true,
    data: { conversation: { ready: true } },
  }));
  const down = await controlPlaneIsRunning("http://127.0.0.1:8790", async () => {
    throw new Error("down");
  });
  assert.equal(ready, true);
  assert.equal(down, false);
});

function startupFixture(t) {
  const root = mkdtempSync(join(tmpdir(), "dataagent-start-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const source = fileURLToPath(new URL("../", import.meta.url));
  cpSync(join(source, "scripts"), join(root, "scripts"), { recursive: true });
  cpSync(join(source, "ui/shared"), join(root, "ui/shared"), { recursive: true });
  symlinkSync(join(source, "node_modules"), join(root, "node_modules"), process.platform === "win32" ? "junction" : "dir");
  return root;
}

test("invalid log limits fail before the stack starts any child", (t) => {
  const root = startupFixture(t);
  const env = { ...process.env, DATAAGENT_HOME: join(root, "home"), UV_PROJECT_ENVIRONMENT: join(root, ".venv") };
  const python = venvPython(root, env);
  mkdirSync(dirname(python), { recursive: true });
  writeFileSync(python, "");
  mkdirSync(join(root, "ui/web/.next"), { recursive: true });
  writeFileSync(join(root, "ui/web/.next/BUILD_ID"), "fixture");
  writeFileSync(join(root, "launch.mjs"), `
    import childProcess from "node:child_process";
    import { syncBuiltinESMExports } from "node:module";
    childProcess.spawn = () => { console.error("unexpected spawn"); process.exit(2); };
    syncBuiltinESMExports();
    globalThis.fetch = async () => ({ ok: false });
    await import("./scripts/start.mjs");
  `);
  for (const [args, key] of [[[], "DATAAGENT_WEB_LOG_MAX_SIZE"], [["--web"], "DATAAGENT_BACKEND_LOG_MAX_SIZE"]]) {
    const result = spawnSync(process.execPath, ["launch.mjs", ...args], {
      cwd: root, env: { ...env, [key]: "0" }, encoding: "utf8", timeout: 5000,
    });
    assert.equal(result.status, 1, result.stderr);
    assert.ok(result.stderr.startsWith("[stack] " + key + " must be a positive size"), result.stderr);
  }
});

test("API startup requires an explicit Home before looking for the interpreter", (t) => {
  const root = startupFixture(t);
  const home = join(root, ".dataagent");
  mkdirSync(home);
  writeFileSync(join(home, "config.yaml"), "server:\n  port: $env{TEST_STACK_PORT}\n");
  writeFileSync(join(home, ".env"), "TEST_STACK_PORT=8790\n");
  writeFileSync(join(root, ".env"), "TEST_STACK_PORT=invalid\n");
  const env = { ...process.env, HOME: root, USERPROFILE: root, UV_PROJECT_ENVIRONMENT: join(root, "missing") };
  delete env.DATAAGENT_HOME;
  delete env.TEST_STACK_PORT;
  const command = [join(root, "scripts/start.mjs"), "--api"];
  const missing = spawnSync(process.execPath, command, {
    cwd: root, env,
    encoding: "utf8", timeout: 5000,
  });
  assert.equal(missing.status, 1, missing.stderr);
  assert.match(missing.stderr, /DATAAGENT_HOME is required/);
  assert.equal(existsSync(join(home, "runtime")), false);

  const result = spawnSync(process.execPath, command, {
    cwd: root, env: { ...env, DATAAGENT_HOME: home },
    encoding: "utf8", timeout: 5000,
  });
  assert.equal(result.status, 1, result.stderr);
  assert.match(result.stderr, /Python environment is missing.*Run uv sync/);
  assert.doesNotMatch(result.stdout, /DataGallery endpoints/);
});

test("root scripts expose frontend builds and startup", () => {
  const scripts = JSON.parse(readFileSync(new URL("../package.json", import.meta.url), "utf8")).scripts;
  assert.equal(scripts.build, "npm run build:web && npm run build:tui");
  assert.equal(scripts.postinstall, undefined);
  assert.equal(scripts["prepare:python"], undefined);
  assert.equal(scripts["test:product"], undefined);
  assert.equal(scripts["build:web"], "npm --workspace @datagallery/web run build");
  assert.equal(scripts["build:tui"], "npm --workspace @datagallery/tui run build");
  assert.equal(scripts["test:tui"], "npm --workspace @datagallery/tui run test --");
  assert.match(scripts["test:deploy"], /scripts\/password-only-cutover\.test\.mjs/);
  assert.equal(scripts["start:web"], "node scripts/start.mjs --web");
  assert.equal(scripts.start, "node scripts/start.mjs");
  assert.equal(scripts["start:tui"], "node -- ui/tui/dist/index.js");
  assert.equal(scripts.dev, undefined);
  assert.equal(scripts["dev:api"], undefined);
  assert.equal(scripts["dev:web"], undefined);
});

test("the stack defaults the API to loopback and launches dataagent serve", () => {
  const env = { DATAAGENT_HOME: "/no/such/dataagent-home" };
  const dev = resolveStackRuntimeConfig(env);
  const startApi = pythonControlPlaneLaunch("/repo", env);
  assert.equal(dev.apiHost, "127.0.0.1");
  assert.equal(startApi.env, env);
  assert.deepEqual(startApi.args.slice(-2), ["dataagent", "serve"]);
});

test("--config replaces Home server and is passed to dataagent serve", () => {
  const home = mkdtempSync(join(tmpdir(), "dataagent-listen-"));
  const selected = join(home, "selected.yaml");
  writeFileSync(join(home, "config.yaml"), JSON.stringify({
    server: { host: "10.1.2.3", port: 1 },
  }));
  writeFileSync(selected, JSON.stringify({
    server: { host: "0.0.0.0", port: 8877 },
  }));
  const env = { DATAAGENT_HOME: home };
  try {
    const config = resolveStackRuntimeConfig(env, ["--config", selected]);
    const startApi = pythonControlPlaneLaunch("/repo", env, config.configPath);
    assert.equal(config.apiHost, "0.0.0.0");
    assert.equal(config.apiPort, "8877");
    assert.deepEqual(startApi.args.slice(-4), ["dataagent", "serve", "--config", selected]);
  } finally {
    rmSync(home, { recursive: true, force: true });
  }
  assert.throws(() => resolveStackRuntimeConfig({ DATAAGENT_HOME: "/no/such/test-home" }, ["--config"]), /--config requires a value/);
});

test("start anchors a relative --config to the caller before the stack cwd changes", () => {
  const outside = realpathSync(mkdtempSync(join(tmpdir(), "df-caller-")));
  const repo = realpathSync(mkdtempSync(join(tmpdir(), "df-repo-")));
  const env = { DATAAGENT_HOME: outside };
  const selected = join(outside, "team.yaml");
  writeFileSync(selected, JSON.stringify({ server: { host: "0.0.0.0", port: 8877 } }));
  const previous = process.cwd();
  try {
    process.chdir(outside);
    const config = resolveStackRuntimeConfig(env, ["--api", "--config", "team.yaml"]);
    assert.equal(config.configPath, selected);
    assert.equal(config.apiPort, "8877");
    process.chdir(repo);
    const launch = pythonControlPlaneLaunch(repo, env, config.configPath);
    assert.deepEqual(launch.args.slice(-2), ["--config", selected]);
    assert.equal(readServerListen(env, config.configPath).port, "8877");
    writeFileSync(join(repo, "team.yaml"), JSON.stringify({ server: { host: "127.0.0.1", port: 1 } }));
    assert.equal(readServerListen(env, "team.yaml").port, "1");
    assert.equal(readServerListen(env, config.configPath).port, "8877");
  } finally {
    process.chdir(previous);
    rmSync(outside, { recursive: true, force: true });
    rmSync(repo, { recursive: true, force: true });
  }
});

test("server.host and server.port come from config.yaml", () => {
  const home = mkdtempSync(join(tmpdir(), "dataagent-listen-"));
  writeFileSync(join(home, "config.yaml"), JSON.stringify({
    server: { host: "0.0.0.0", port: 8877 },
  }));
  const env = { DATAAGENT_HOME: home };
  try {
    const dev = resolveStackRuntimeConfig(env);
    const startApi = pythonControlPlaneLaunch("/repo", env);
    assert.equal(dev.apiHost, "0.0.0.0");
    assert.equal(dev.apiPort, "8877");
    assert.equal(webLaunch(dev).env.API_PROXY_TARGET, "http://0.0.0.0:8877");
    writeFileSync(join(home, "config.yaml"), JSON.stringify({
      server: { host: "::", port: 8877 },
    }));
    const ipv6 = resolveStackRuntimeConfig(env);
    assert.equal(webLaunch(ipv6).env.API_PROXY_TARGET, "http://[::]:8877");
    assert.match(formatStackEndpoints(ipv6, { startApi: true, startWeb: false }), /http:\/\/\[::\]:8877/);
    assert.equal(startApi.env, env);
    assert.deepEqual(startApi.args.slice(-2), ["dataagent", "serve"]);
  } finally {
    rmSync(home, { recursive: true, force: true });
  }
});

test("unknown stack arguments fail instead of being dropped", () => {
  for (const args of [["--user", "alice"], ["--config=team.yaml"], ["extra"]]) {
    assert.throws(() => resolveStackRuntimeConfig({ DATAAGENT_HOME: "/no/such/test-home" }, args), /Unknown argument/, args.join(" "));
  }
  assert.doesNotThrow(() => resolveStackRuntimeConfig({ DATAAGENT_HOME: "/no/such/dataagent-home" }, ["--", "--api", "--web-port", "3311"]));
});

test("Web-only infers the same backend Home as API startup", (t) => {
  const root = mkdtempSync(join(tmpdir(), "dataagent-web-home-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const defaultHome = join(root, ".dataagent");
  const configuredHome = join(root, "configured-home");
  mkdirSync(defaultHome);
  mkdirSync(configuredHome);
  writeFileSync(join(defaultHome, ".env"), `DATAAGENT_HOME="${configuredHome}"\n`);
  writeFileSync(join(root, "launch.env"), `DATAAGENT_HOME="${configuredHome}"\n`);
  writeFileSync(join(defaultHome, "config.yaml"), "server:\n  port: 17482\n");
  writeFileSync(join(configuredHome, "config.yaml"), "server:\n  port: 17481\n");
  const env = { ...process.env, HOME: root, USERPROFILE: root };
  delete env.DATAAGENT_HOME;
  delete env.API_PROXY_TARGET;
  const result = spawnSync(process.execPath, ["--input-type=module", "-e", `
    import assert from "node:assert/strict";
    import { mkdirSync } from "node:fs";
    import { resolveStackRuntimeConfig, webLaunch } from ${JSON.stringify(new URL("./stack-runtime-config.mjs", import.meta.url).href)};
    for (const flags of [[], ["--env-file", "launch.env"]]) {
      const api = resolveStackRuntimeConfig(process.env, ["--api", ...flags]);
      const web = resolveStackRuntimeConfig(process.env, ["--web", ...flags]);
      assert.equal(api.apiPort, "17481");
      assert.equal(web.home, api.home);
      assert.equal(webLaunch(web).env.API_PROXY_TARGET, "http://127.0.0.1:17481");
    }
    const remote = resolveStackRuntimeConfig({ ...process.env, API_PROXY_TARGET: "https://remote.example" },
      ["--web", "--env-file", "missing.env"]);
    assert.equal(webLaunch(remote).env.API_PROXY_TARGET, "https://remote.example");
    mkdirSync("./unconfigured-account");
    process.env.HOME = process.env.USERPROFILE = process.cwd() + "/unconfigured-account";
    const standalone = resolveStackRuntimeConfig(process.env, ["--web"]);
    assert.equal(webLaunch(standalone).env.API_PROXY_TARGET, "http://127.0.0.1:8790");
  `], { cwd: root, env, encoding: "utf8", timeout: 5000 });
  assert.equal(result.status, 0, result.stderr);
});

test("API startup forwards the selected Home and explicit env file to Python", (t) => {
  const root = startupFixture(t);
  const fallback = join(root, ".dataagent");
  mkdirSync(fallback);
  const defaultHome = join(root, "from default");
  const fileHome = join(root, "from file");
  const processHome = join(root, "from process");
  const envFile = join(root, "launch.env");
  const emptyFile = join(root, "empty.env");
  writeFileSync(join(fallback, ".env"), `DATAAGENT_HOME="${defaultHome}"\n`);
  writeFileSync(envFile, `DATAAGENT_HOME="${fileHome}"\n`);
  writeFileSync(emptyFile, 'DATAAGENT_HOME="  "\n');
  const env = { ...process.env, HOME: root, USERPROFILE: root, UV_PROJECT_ENVIRONMENT: join(root, ".venv") };
  delete env.DATAAGENT_HOME;
  const python = venvPython(root, env);
  mkdirSync(dirname(python), { recursive: true });
  writeFileSync(python, "");
  writeFileSync(join(root, "launch.mjs"), `
    import childProcess from "node:child_process";
    import { syncBuiltinESMExports } from "node:module";
    childProcess.spawn = (_command, args, { env }) => {
      console.log(JSON.stringify({ args, home: env.DATAAGENT_HOME }));
      process.exit(0);
    };
    syncBuiltinESMExports();
    await import("./scripts/start.mjs");
  `);

  for (const [processValue, args, expectedHome] of [
    [processHome, ["--env-file", "launch.env"], processHome],
    ["  ", ["--env-file", "launch.env"], fileHome],
    ["  ", [], defaultHome],
    ["  ", ["--env-file", "empty.env"], null],
  ]) {
    const result = spawnSync(process.execPath, ["launch.mjs", "--api", ...args], {
      cwd: root, env: { ...env, DATAAGENT_HOME: processValue }, encoding: "utf8", timeout: 5000,
    });
    if (!expectedHome) {
      assert.equal(result.status, 1, result.stderr);
      assert.match(result.stderr, /DATAAGENT_HOME is required/);
      assert.equal(result.stdout, "");
      continue;
    }
    assert.equal(result.status, 0, result.stderr);
    assert.deepEqual(JSON.parse(result.stdout), {
      home: expectedHome,
      args: ["-m", "dataagent", "serve", ...(args.length ? ["--env-file", join(realpathSync(root), "launch.env")] : [])],
    });
  }
});
