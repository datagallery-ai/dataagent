import fs from "node:fs";
import path from "node:path";
import { execFileSync } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";

const byteUnits = { B: 1, KB: 1024, MB: 1024 ** 2, GB: 1024 ** 3 };
const retentionPercent = 95n;

export function readSize(env, key, fallback, override, minimumBytes = 1) {
  const raw = String(override ?? env[key] ?? fallback).trim();
  const match = /^(\d+)[ \t]*(B|KB|MB|GB)?$/.exec(raw.toUpperCase());
  const size = match ? Number(match[1]) * byteUnits[match[2] ?? "B"] : NaN;
  const minimum = override == null ? minimumBytes : 1;
  if (!Number.isSafeInteger(size) || size < minimum) {
    const label = minimum % byteUnits.MB === 0 ? minimum / byteUnits.MB + "MB" : minimum + "B";
    throw new Error(key + " must be a positive size in bytes, KB, MB or GB (minimum " + label + ")");
  }
  return size;
}

export function logLimits(file, env, maxBytes, totalMaxBytes) {
  const prefix = `DATAAGENT_${file.toUpperCase()}_LOG_`;
  const maximum = readSize(env, prefix + "MAX_SIZE", 5 * byteUnits.MB, maxBytes, byteUnits.MB);
  const total = readSize(env, prefix + "TOTAL_MAX_SIZE", 20 * byteUnits.MB, totalMaxBytes, 5 * byteUnits.MB);
  if (total < maximum) throw new Error(prefix + "TOTAL_MAX_SIZE must be >= " + prefix + "MAX_SIZE");
  return { maximum, total };
}

function localDateLabel(date) {
  return [date.getFullYear(), date.getMonth() + 1, date.getDate(), date.getHours(),
    date.getMinutes(), date.getSeconds()].map(value => String(value).padStart(2, "0")).join("");
}

function parseLocalLabel(label) {
  const match = /^(\d{14})(?:-(\d{6,}))?$/.exec(label);
  if (match) return { date: match[1], sequence: BigInt(match[2] ?? 0) };
}

function fileKey(name) {
  const label = path.basename(name, ".log").split("_")[1];
  const local = parseLocalLabel(label);
  if (local) return local;
  if (/^\d{13}$/.test(label)) return { epoch: Number(label) };
  const match = /^(\d{4}-\d{2}-\d{2}T\d{2})-(\d{2})-(\d{2}\.\d{3}Z)$/.exec(label);
  if (!match) return;
  const ms = Date.parse(match.slice(1).join(":"));
  if (Number.isFinite(ms) && new Date(ms).toISOString().replaceAll(":", "-") === label) return { epoch: ms };
}

export function compareLogFiles(left, right) {
  const a = fileKey(left), b = fileKey(right);
  if (a.epoch !== b.epoch) {
    if (a.epoch === undefined) return 1;
    if (b.epoch === undefined) return -1;
    return a.epoch - b.epoch;
  }
  if (a.date !== b.date) return a.date < b.date ? -1 : 1;
  if (a.sequence !== b.sequence) return a.sequence < b.sequence ? -1 : 1;
  return left < right ? -1 : Number(left > right);
}

export function logFiles(dir, file) {
  try {
    return fs.readdirSync(dir, { withFileTypes: true })
      .filter(e => e.isFile() && e.name.startsWith(file + "_") && e.name.endsWith(".log")
        && !e.name.slice(file.length + 1).includes("_") && fileKey(e.name))
      .map(e => path.join(dir, e.name)).sort(compareLogFiles);
  } catch (error) {
    if (error.code === "ENOENT") return [];
    throw error;
  }
}

const pause = new Int32Array(new SharedArrayBuffer(4));

function linuxProcessStat(pid) {
  try {
    const stat = fs.readFileSync(`/proc/${pid}/stat`, "utf8");
    // The parenthesized command can itself contain spaces and closing parentheses.
    const end = stat.lastIndexOf(") ");
    if (end < 0) return null;
    const fields = stat.slice(end + 2).split(" ");
    return fields[19] ? { state: fields[0], start: fields[19] } : null;
  } catch { return null; }
}

function writerAlive(pid) {
  if (process.platform === "linux") {
    // Check on every poll: kill(pid, 0) still succeeds for an unreaped zombie.
    const stat = linuxProcessStat(pid);
    if (stat) return stat.state !== "Z";
  }
  try { process.kill(pid, 0); }
  catch (error) { return error.code !== "ESRCH"; }
  return true;
}

function processGeneration(pid) {
  try {
    let identity;
    if (process.platform === "linux") {
      const stat = linuxProcessStat(pid);
      if (!stat) return null;
      identity = fs.readFileSync("/proc/sys/kernel/random/boot_id", "utf8").trim() + ":" + stat.start;
    } else if (process.platform === "win32") {
      identity = execFileSync("powershell.exe", ["-NoProfile", "-NonInteractive", "-Command",
        `(Get-Process -Id ${pid}).StartTime.ToFileTimeUtc()`], { encoding: "utf8", windowsHide: true, timeout: 2000 }).trim();
    } else {
      identity = execFileSync("ps", ["-o", "lstart=", "-p", String(pid)], {
        encoding: "utf8", env: { ...process.env, LC_ALL: "C", TZ: "UTC" }, stdio: ["ignore", "pipe", "ignore"], timeout: 2000,
      }).trim();
    }
    return identity ? createHash("sha256").update(identity).digest("hex").slice(0, 15) : null;
  } catch { return null; }
}

function legacyTicketStale(name, pid) {
  try {
    let started;
    if (pid === process.pid) started = Date.now() - process.uptime() * 1000;
    else if (process.platform === "win32") {
      const ticks = execFileSync("powershell.exe", ["-NoProfile", "-NonInteractive", "-Command",
        `(Get-Process -Id ${pid}).StartTime.ToFileTimeUtc()`], { timeout: 2000, windowsHide: true });
      started = Number(ticks) / 10000 - 11644473600000;
    } else {
      const value = execFileSync("ps", ["-o", "lstart=", "-p", String(pid)], {
        encoding: "utf8", env: { ...process.env, LC_ALL: "C", TZ: "UTC" },
        stdio: ["ignore", "pipe", "ignore"], timeout: 2000,
      });
      started = Date.parse(value.trim() + " GMT");
    }
    return fs.statSync(name).mtimeMs < started - 2000;
  } catch { return false; }
}

let ownGeneration;

function withWriterLock(directory, action) {
  // Same ticket protocol as dataagent/diagnostics/log_files.py.
  const dir = path.join(directory, ".writers");
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  if (!fs.lstatSync(dir).isDirectory()) throw new Error("Invalid log writer directory");
  if (ownGeneration === undefined) ownGeneration = processGeneration(process.pid);
  let nonce = randomUUID().replaceAll("-", "");
  if (ownGeneration) nonce = ownGeneration.slice(0, 12) + "8" + ownGeneration.slice(12) + nonce.slice(16);
  const owner = process.pid + "-" + nonce;
  const checked = new Set();
  let marker = path.join(dir, ".writer-0-" + owner);
  fs.writeFileSync(marker, "", { flag: "wx", mode: 0o600 });
  function tickets() {
    const result = [];
    for (const name of fs.readdirSync(dir)) {
      const match = /^\.writer-(\d+)-((\d+)-[a-f0-9]{32})$/.exec(name);
      if (!match || match[2] === owner) continue;
      const pid = Number(match[3]);
      if (!writerAlive(pid)) {
        fs.rmSync(path.join(dir, name), { force: true });
        continue;
      }
      const other = match[2].split("-")[1];
      if (other[12] === "8" && !checked.has(match[2])) {
        const actual = pid === process.pid ? ownGeneration : processGeneration(pid);
        if (actual ? actual !== other.slice(0, 12) + other.slice(13, 16)
          : legacyTicketStale(path.join(dir, name), pid)) {
          fs.rmSync(path.join(dir, name), { force: true });
          continue;
        }
        checked.add(match[2]);
      }
      if (other[12] === "4" && !checked.has(match[2])) {
        if (legacyTicketStale(path.join(dir, name), pid)) {
          fs.rmSync(path.join(dir, name), { force: true });
          continue;
        }
        checked.add(match[2]);
      }
      result.push([Number(match[1]), match[2]]);
    }
    return result;
  }
  try {
    const number = 1 + Math.max(0, ...tickets().map(([n]) => n));
    const ticket = path.join(dir, `.writer-${number}-${owner}`);
    fs.renameSync(marker, ticket);
    marker = ticket;
    const deadline = performance.now() + 5000;
    while (tickets().some(([n, id]) => n < number || (n === number && id < owner))) {
      if (performance.now() >= deadline) throw new Error("Timed out waiting for log writer");
      Atomics.wait(pause, 0, 0, 5);
    }
    return action(dir);
  } finally { fs.rmSync(marker, { force: true }); }
}

export function clearLogFiles(dir, file) {
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  withWriterLock(dir, writers => {
    fs.rmSync(path.join(writers, file + ".active"), { force: true });
    for (const name of logFiles(dir, file)) fs.unlinkSync(name);
  });
}

function nextFile(dir, file, previous) {
  let label = localDateLabel(new Date());
  if (previous?.date && label <= previous.date) {
    label = previous.date + "-" + String(previous.sequence + 1n).padStart(6, "0");
  }
  return path.join(dir, `${file}_${label}.log`);
}

// Shared with Python: directory mtime in ns, bytes excluding the active file,
// and its local date label. Ordinary appends change only the active file size.
function cachedActive(dir, file, cache, length, maximum, total) {
  const info = fs.lstatSync(cache, { throwIfNoEntry: false });
  if (!info?.isFile() || info.size > 128) return null;
  const match = /^(\d+) (\d+) (\d{14}(?:-\d{6,})?)\n$/.exec(fs.readFileSync(cache, "utf8"));
  if (!match || match[1] !== String(fs.statSync(dir, { bigint: true }).mtimeNs)) return null;
  const name = path.join(dir, file + "_" + match[3] + ".log");
  const active = fs.lstatSync(name, { throwIfNoEntry: false });
  if (!active?.isFile()) return null;
  const used = Number(match[2]) + active.size;
  if (used + length > total) return null;
  if (active.size + length <= maximum) return { dest: name };
  const dest = nextFile(dir, file, parseLocalLabel(match[3]));
  return fs.existsSync(dest) ? null : { dest, history: used };
}

function selectActive(dir, file, length, maximum, total) {
  const files = logFiles(dir, file).map(name => ({ name, size: fs.statSync(name).size }));
  const latest = files.at(-1);
  let dest = latest?.name;
  let size = latest?.size ?? 0;
  const previous = latest && fileKey(latest.name);
  if (!previous?.date || size + length > maximum) {
    dest = nextFile(dir, file, previous);
    size = 0;
  }
  let history = files.reduce((sum, f) => sum + f.size, 0) - size;
  if (history + size + length <= total) return { dest, history };
  const target = Number(BigInt(total) * retentionPercent / 100n);
  for (const old of files) {
    if (history + size + length <= target || old.name === dest) break;
    fs.unlinkSync(old.name);
    history -= old.size;
  }
  return { dest, history };
}

export function boundedLogLine(line, maximum) {
  let data = Buffer.from(line);
  if (data.length > maximum) {
    const marker = Buffer.from(" [truncated]\n").subarray(-maximum);
    let end = maximum - marker.length;
    while (end > 0 && (data[end] & 0xc0) === 0x80) end--;
    data = Buffer.concat([data.subarray(0, end), marker]);
  }
  return data;
}

export function appendLog(dir, file, line, { maximum, total }) {
  const data = boundedLogLine(line, maximum);
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  fs.chmodSync(dir, 0o700);
  withWriterLock(dir, writers => {
    const cache = path.join(writers, file + ".active");
    const cached = cachedActive(dir, file, cache, data.length, maximum, total);
    if (!cached || cached.history !== undefined) {
      // An interrupted rotation must leave the next writer without a stale cache.
      fs.rmSync(cache, { force: true });
    }
    const { dest, history } = cached ?? selectActive(dir, file, data.length, maximum, total);
    const flags = fs.constants.O_APPEND | fs.constants.O_CREAT | fs.constants.O_WRONLY | (fs.constants.O_NOFOLLOW ?? 0);
    const fd = fs.openSync(dest, flags, 0o600);
    try {
      fs.fchmodSync(fd, 0o600);
      fs.writeFileSync(fd, data);
    } finally { fs.closeSync(fd); }
    if (history !== undefined) {
      const label = path.basename(dest, ".log").slice(file.length + 1);
      const mtime = fs.statSync(dir, { bigint: true }).mtimeNs;
      fs.writeFileSync(cache, `${mtime} ${history} ${label}\n`, { flag: "wx", mode: 0o600 });
    }
  });
}
