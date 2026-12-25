import { once } from "node:events";
import { open } from "node:fs/promises";
import { setTimeout } from "node:timers/promises";
import { logDirectory } from "../../ui/shared/logging.mjs";
import { compareLogFiles, logFiles } from "../../ui/shared/log-files.mjs";

// Follow successive filenames, including files created after the command starts.
export async function followLogs(env, output = process.stdout, signal) {
  async function write(chunk) {
    if (output.write(chunk) === false) await once(output, "drain", { signal });
  }
  const cursors = new Map();
  let initial = true;
  let lastPath;
  while (!signal?.aborted) {
    for (const file of ["backend", "web", "tui"]) {
      const paths = logFiles(logDirectory(file, env), file);
      const previous = cursors.get(file);
      const latest = paths.at(-1);
      // The list is sorted, so an earlier latest file means the old one is gone.
      // A same-second clear can restart rotation at the unnumbered filename.
      if (previous && latest && compareLogFiles(latest, previous.name) < 0) {
        cursors.delete(file);
      }
      for (const name of initial ? paths.slice(-1) : paths) {
        let cursor = cursors.get(file);
        if (cursor && compareLogFiles(name, cursor.name) < 0) continue;
        let handle;
        try {
          handle = await open(name);
          const { dev, ino, size: bytes } = await handle.stat({ bigint: true });
          const size = Number(bytes);
          // Clearing and rewriting within one second can reuse the same path.
          if (!cursor || name !== cursor.name || dev !== cursor.dev || ino !== cursor.ino || size < cursor.offset) {
            cursor = { name, dev, ino, offset: 0 };
          }
          if (initial) {
            // Search backwards for the final 200 lines in bounded-size blocks.
            let lines = 0;
            let end = size;
            while (end && lines <= 200) {
              const start = Math.max(0, end - 65536);
              const buf = Buffer.alloc(end - start);
              await handle.read(buf, 0, buf.length, start);
              for (let i = buf.length - 1; i >= 0; i--) {
                if (buf[i] === 10 && ++lines === 201) { cursor.offset = start + i + 1; break; }
              }
              end = start;
            }
          }
          while (cursor.offset < size) {
            const buf = Buffer.alloc(Math.min(65536, size - cursor.offset));
            const { bytesRead } = await handle.read(buf, 0, buf.length, cursor.offset);
            if (!bytesRead) break;
            if (lastPath !== name) { await write(`==> ${name} <==\n`); lastPath = name; }
            await write(buf.subarray(0, bytesRead));
            cursor.offset += bytesRead;
          }
          cursors.set(file, cursor);
        } catch (error) {
          if (error.name === "AbortError" && signal?.aborted) return;
          if (error.code !== "ENOENT") throw error;
        }
        finally { await handle?.close(); }
      }
    }
    initial = false;
    await setTimeout(200);
  }
}
