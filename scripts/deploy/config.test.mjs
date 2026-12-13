import assert from "node:assert/strict";
import fs, { mkdtemp, readdir, readFile, rm, stat, writeFile } from "node:fs/promises";
import { syncBuiltinESMExports } from "node:module";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { deploymentToolEnvironment, prepareDeploymentEnvFile, redactSensitiveText } from "./config.mjs";

test("the shell npm registry takes precedence regardless of case", async t => {
  const home = await mkdtemp(path.join(os.tmpdir(), "datagallery-registry-"));
  t.after(() => rm(home, { recursive: true, force: true }));
  const homeRegistry = "https://home.example/npm/";
  const shellRegistry = "https://shell.example/npm/";
  for (const [fileKey, shellKey] of [
    ["npm_config_registry", "NPM_CONFIG_REGISTRY"],
    ["NPM_CONFIG_REGISTRY", "npm_config_registry"],
  ]) {
    await writeFile(path.join(home, ".env"), `${fileKey}=${homeRegistry}\n`);
    for (const shellValue of [shellRegistry, ""]) {
      const env = deploymentToolEnvironment(home, { [shellKey]: shellValue });
      const registries = Object.entries(env).filter(([name]) => name.toLowerCase() === "npm_config_registry");
      assert.deepEqual(registries, shellValue ? [[shellKey, shellRegistry]] : [[fileKey, homeRegistry]]);
    }
  }
});

test("first deploy creates the private backend env template in Home", async t => {
  const root = await mkdtemp(path.join(os.tmpdir(), "datagallery-config-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const home = path.join(root, "home");
  await prepareDeploymentEnvFile(home);
  const file = path.join(home, ".env");
  const template = new URL("../../dataagent/bootstrap/templates/env.example", import.meta.url);
  assert.equal(await readFile(file, "utf8"), await readFile(template, "utf8"));
  if (process.platform !== "win32") assert.equal((await stat(file)).mode & 0o777, 0o600);
  await assert.rejects(stat(path.join(root, ".env")), { code: "ENOENT" });
});

test("initializers on a filesystem without hard links keep the first .env", async t => {
  const home = await mkdtemp(path.join(os.tmpdir(), "datagallery-config-"));
  t.after(() => rm(home, { recursive: true, force: true }));
  const file = path.join(home, ".env");
  let concurrentWrite = false;
  const link = t.mock.method(fs, "link", async () => {
    if (concurrentWrite) await writeFile(file, "user settings", { flag: "wx", mode: 0o600 });
    throw Object.assign(new Error("hard links unsupported"), { code: "ENOTSUP" });
  });
  syncBuiltinESMExports();
  t.after(() => { link.mock.restore(); syncBuiltinESMExports(); });
  await prepareDeploymentEnvFile(home);
  const template = new URL("../../dataagent/bootstrap/templates/env.example", import.meta.url);
  assert.equal(await readFile(file, "utf8"), await readFile(template, "utf8"));
  assert.deepEqual(await readdir(home), [".env"]);
  if (process.platform !== "win32") assert.equal((await stat(file)).mode & 0o777, 0o600);

  await rm(file);
  concurrentWrite = true;
  await prepareDeploymentEnvFile(home);
  assert.equal(await readFile(file, "utf8"), "user settings");
  assert.deepEqual(await readdir(home), [".env"]);
});

for (const content of ["", "# user settings", "LLM_API_KEY=fixture-key"]) {
  test(`redeploy preserves a Home file of ${content.length} bytes without copying it`, async t => {
    const home = await mkdtemp(path.join(os.tmpdir(), "datagallery-config-"));
    t.after(() => rm(home, { recursive: true, force: true }));
    const file = path.join(home, ".env");
    await writeFile(file, content);
    await prepareDeploymentEnvFile(home);
    assert.equal(await readFile(file, "utf8"), content);
    assert.deepEqual(await readdir(home), [".env"]);
  });
}

test("redactSensitiveText masks secret-like keys", () => {
  const redacted = redactSensitiveText("LLM_API_KEY=super-secret\nNOTE=3000\n");
  assert.match(redacted, /LLM_API_KEY=\*+/);
  assert.match(redacted, /NOTE=3000/);
  assert.doesNotMatch(redacted, /super-secret/);
});

test("redactSensitiveText masks JSON keys, bearer tokens, URL userinfo, and token prefixes", () => {
  const redacted = redactSensitiveText(
    [
      '{"apiKey":"json-secret-value","api_key":"also-secret"}',
      "Authorization: Bearer fixture-deploy-secret-at-least-32-chars",
      "https://user:fixture-deploy-secret-at-least-32-chars@example.com/path",
      "postgres://dbuser:dbpass@localhost:5432/app",
      "token sk-abcdefghijklmnop",
      "NOTE=3000"
    ].join("\n")
  );
  assert.doesNotMatch(redacted, /json-secret-value|also-secret|fixture-deploy-secret-at-least-32-chars|sk-abcdefghijklmnop|user:fixture|dbuser:dbpass/);
  assert.match(redacted, /Authorization: Bearer \*+/i);
  assert.match(redacted, /https:\/\/\*\*\*\*:\*\*\*\*@example\.com\/path/);
  assert.match(redacted, /postgres:\/\/\*\*\*\*:\*\*\*\*@localhost:5432\/app/);
  assert.match(redacted, /NOTE=3000/);
});
