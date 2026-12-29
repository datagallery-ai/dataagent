import { constants } from "node:fs";
import { copyFile, link, mkdir, readFile, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import { randomUUID } from "node:crypto";
import { effectiveEnvironment } from "../../ui/shared/config-env.mjs";

export function deploymentToolEnvironment(home, processEnv, envFile) {
  const env = { ...processEnv };
  let hasShellRegistry = false;
  for (const name of Object.keys(env)) {
    if (name.toLowerCase() !== "npm_config_registry") continue;
    if (env[name]) hasShellRegistry = true;
    else delete env[name];
  }
  for (const [name, value] of Object.entries(effectiveEnvironment(processEnv, home, envFile))) {
    // npm treats different spellings of the registry key as the same option.
    if (hasShellRegistry && name.toLowerCase() === "npm_config_registry") continue;
    // The runtime and uv must agree on the virtual environment selected by the shell.
    if ((name.startsWith("UV_") && name !== "UV_PROJECT_ENVIRONMENT") || /^npm_config_/i.test(name)) {
      env[name] = value;
    }
  }
  return env;
}

const SENSITIVE_KEY_PATTERN = /KEY|SECRET|TOKEN|PASSWORD|COOKIE|AUTHORIZATION/i;
const SENSITIVE_JSON_KEY_PATTERN = /^(?:api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|client[_-]?secret|secret|token|password|authorization|auth)$/i;

function maskSecret(value = "") {
  return "*".repeat(Math.min(8, Math.max(4, String(value).length || 4)));
}

export async function readHomeEnvText(home) {
  try {
    return await readFile(path.join(home, ".env"), "utf8");
  } catch (error) {
    if (error.code === "ENOENT") return "";
    throw error;
  }
}

export async function prepareDeploymentEnvFile(home) {
  const envPath = path.join(home, ".env");
  await mkdir(home, { recursive: true, mode: 0o700 });
  try {
    await readFile(envPath);
    return;
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
  }

  const template = await readFile(new URL("../../dataagent/bootstrap/templates/env.example", import.meta.url));
  const tempPath = `${envPath}.${randomUUID()}.tmp`;
  try {
    await writeFile(tempPath, template, { flag: "wx", mode: 0o600 });
    try {
      await link(tempPath, envPath);
    } catch (error) {
      if (!["EPERM", "ENOTSUP", "EOPNOTSUPP"].includes(error.code)) throw error;
      await copyFile(tempPath, envPath, constants.COPYFILE_EXCL);
    }
  } catch (error) {
    // A concurrent launcher can create .env first.
    if (error.code !== "EEXIST") throw error;
  } finally {
    await rm(tempPath, { force: true });
  }
}

export function redactSensitiveText(text) {
  let result = String(text ?? "");

  result = result.replace(/^([A-Za-z_][A-Za-z0-9_]*)=(.*)$/gm, (full, key, value) => {
    if (!SENSITIVE_KEY_PATTERN.test(key)) return full;
    return `${key}=${maskSecret(value)}`;
  });

  result = result.replace(
    /("([A-Za-z_][A-Za-z0-9_]*)"\s*:\s*")([^"]*)(")/g,
    (full, prefix, key, value, suffix) => {
      if (!SENSITIVE_KEY_PATTERN.test(key) && !SENSITIVE_JSON_KEY_PATTERN.test(key)) return full;
      return `${prefix}${maskSecret(value)}${suffix}`;
    }
  );

  result = result.replace(
    /(Authorization:\s*Bearer\s+)(\S+)/gi,
    (_, prefix) => `${prefix}${maskSecret("bearer-token")}`
  );

  result = result.replace(
    /([a-z][a-z0-9+.-]*:\/\/)([^/\s:@]+):([^/\s@]+)@/gi,
    (_, protocol) => `${protocol}****:****@`
  );
  result = result.replace(
    /\b((?:sk|rk|pk|tok)-[A-Za-z0-9_-]{8,}|(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}|xox[baprs]-[A-Za-z0-9-]{10,})\b/g,
    (value) => maskSecret(value)
  );

  return result;
}
