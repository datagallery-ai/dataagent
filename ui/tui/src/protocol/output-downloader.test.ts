import assert from "node:assert/strict";
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { it } from "node:test";
import { downloadOutputFile, type OutputDownloadOptions } from "./output-downloader.js";

const ENVELOPE = JSON.stringify({
  success: false,
  error: { code: "RESOURCE_NOT_FOUND", message: "Output file not found" },
});

function chunkStream(...chunks: Uint8Array[]): ReadableStream<Uint8Array> {
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(chunk);
      controller.close();
    },
  });
}

function bodyFetch(body: ReadableStream<Uint8Array> | null, status = 200): typeof fetch {
  return (async () => new Response(body, { status })) as unknown as typeof fetch;
}

/** A filesystem without hard-link support (FAT & friends): link(2) → ENOTSUP. */
function enotsupLink(): NonNullable<OutputDownloadOptions["linkImpl"]> {
  return async () => {
    const error = new Error("hard links unsupported") as NodeJS.ErrnoException;
    error.code = "ENOTSUP";
    throw error;
  };
}

it("streams the download body to the destination and reports byte counts", async () => {
  const dir = mkdtempSync(join(tmpdir(), "output-download-"));
  try {
    const dest = join(dir, "nested", "chart.png");
    const first = new Uint8Array([0x89, 0x50, 0x4e, 0x47]);
    const second = new Uint8Array([0x00, 0xff, 0x0a]);
    const result = await downloadOutputFile({
      fetchImpl: bodyFetch(chunkStream(first, second)),
      baseUrl: "http://127.0.0.1:8790",
      threadId: "t-1",
      path: "chart.png",
      destPath: dest,
      overwrite: false,
    });
    assert.equal(result.savedPath, dest);
    assert.equal(result.bytes, first.length + second.length);
    assert.deepEqual(
      readFileSync(dest),
      Buffer.concat([Buffer.from(first), Buffer.from(second)]),
    );
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

it("refuses an existing destination until overwrite is requested", async () => {
  const dir = mkdtempSync(join(tmpdir(), "output-download-"));
  try {
    const dest = join(dir, "report.md");
    writeFileSync(dest, "old");
    let fetchCalls = 0;
    const fetchImpl: typeof fetch = (async () => {
      fetchCalls += 1;
      return new Response(chunkStream(new Uint8Array([0x6e, 0x65, 0x77])), { status: 200 });
    }) as unknown as typeof fetch;
    await assert.rejects(
      downloadOutputFile({
        fetchImpl, baseUrl: "http://127.0.0.1:8790", threadId: "t",
        path: "report.md", destPath: dest, overwrite: false,
      }),
      (error: unknown) => {
        assert.equal((error as { code?: string }).code, "DESTINATION_EXISTS");
        return true;
      },
    );
    assert.equal(fetchCalls, 0);
    assert.equal(readFileSync(dest, "utf8"), "old");
    const result = await downloadOutputFile({
      fetchImpl, baseUrl: "http://127.0.0.1:8790", threadId: "t",
      path: "report.md", destPath: dest, overwrite: true,
    });
    assert.equal(result.bytes, 3);
    assert.equal(readFileSync(dest, "utf8"), "new");
    // A successful promotion leaves no staging file behind.
    assert.deepEqual(readdirSync(dir), ["report.md"]);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

it("keeps the existing file intact when an overwrite download fails mid-transfer", async () => {
  const dir = mkdtempSync(join(tmpdir(), "output-download-"));
  try {
    const dest = join(dir, "report.md");
    writeFileSync(dest, "precious");
    const fetchImpl: typeof fetch = (async () =>
      new Response(
        new ReadableStream<Uint8Array>({
          start(controller) {
            controller.enqueue(new Uint8Array([0x6e, 0x65, 0x77]));
            // The body fails after the first chunk, mid-transfer.
            setTimeout(() => controller.error(new Error("connection reset")), 5);
          },
        }),
        { status: 200 },
      )) as unknown as typeof fetch;
    await assert.rejects(
      downloadOutputFile({
        fetchImpl, baseUrl: "http://127.0.0.1:8790", threadId: "t",
        path: "report.md", destPath: dest, overwrite: true,
      }),
      (error: unknown) => {
        assert.equal((error as Error).message, "connection reset");
        return true;
      },
    );
    // The original file is untouched and no staging file remains.
    assert.equal(readFileSync(dest, "utf8"), "precious");
    assert.deepEqual(readdirSync(dir), ["report.md"]);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

it("never clobbers a destination created after the pre-flight check", async () => {
  const dir = mkdtempSync(join(tmpdir(), "output-download-"));
  try {
    const dest = join(dir, "raced.bin");
    const fetchImpl: typeof fetch = (async () =>
      new Response(
        new ReadableStream<Uint8Array>({
          start(controller) {
            // Another process creates the destination while we download.
            writeFileSync(dest, "raced-content");
            controller.enqueue(new Uint8Array([0x61, 0x62]));
            controller.close();
          },
        }),
        { status: 200 },
      )) as unknown as typeof fetch;
    await assert.rejects(
      downloadOutputFile({
        fetchImpl, baseUrl: "http://127.0.0.1:8790", threadId: "t",
        path: "raced.bin", destPath: dest, overwrite: false,
      }),
      (error: unknown) => {
        assert.equal((error as { code?: string }).code, "DESTINATION_EXISTS");
        return true;
      },
    );
    // The racing writer's file survives byte for byte; no staging remains.
    assert.equal(readFileSync(dest, "utf8"), "raced-content");
    assert.deepEqual(readdirSync(dir), ["raced.bin"]);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

it("keeps a concurrent destination intact when hard links are unavailable", async () => {
  const dir = mkdtempSync(join(tmpdir(), "output-download-"));
  try {
    const dest = join(dir, "raced.bin");
    const fetchImpl: typeof fetch = (async () =>
      new Response(
        new ReadableStream<Uint8Array>({
          start(controller) {
            // Another process creates the destination while we download.
            writeFileSync(dest, "raced-content");
            controller.enqueue(new Uint8Array([0x61, 0x62]));
            controller.close();
          },
        }),
        { status: 200 },
      )) as unknown as typeof fetch;
    // With link(2) unavailable there is no atomic exclusive create; the
    // downloader must abort instead of renaming over the raced file.
    await assert.rejects(
      downloadOutputFile({
        fetchImpl,
        linkImpl: enotsupLink(),
        baseUrl: "http://127.0.0.1:8790",
        threadId: "t",
        path: "raced.bin",
        destPath: dest,
        overwrite: false,
      }),
      (error: unknown) => {
        assert.equal((error as { code?: string }).code, "DESTINATION_UNSAFE");
        return true;
      },
    );
    // The racing writer's file survives byte for byte; no staging remains.
    assert.equal(readFileSync(dest, "utf8"), "raced-content");
    assert.deepEqual(readdirSync(dir), ["raced.bin"]);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

it("refuses to promote without hard links even when the destination is absent", async () => {
  const dir = mkdtempSync(join(tmpdir(), "output-download-"));
  try {
    const dest = join(dir, "fresh.bin");
    await assert.rejects(
      downloadOutputFile({
        fetchImpl: bodyFetch(chunkStream(new Uint8Array([0x61]))),
        linkImpl: enotsupLink(),
        baseUrl: "http://127.0.0.1:8790",
        threadId: "t",
        path: "fresh.bin",
        destPath: dest,
        overwrite: false,
      }),
      (error: unknown) => {
        assert.equal((error as { code?: string }).code, "DESTINATION_UNSAFE");
        return true;
      },
    );
    // No silent rename fallback: nothing lands until overwrite is confirmed.
    assert.equal(existsSync(dest), false);
    assert.deepEqual(readdirSync(dir), []);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

it("rejects a directory destination before any network traffic", async () => {
  const dir = mkdtempSync(join(tmpdir(), "output-download-"));
  try {
    const target = join(dir, "folder");
    mkdirSync(target);
    await assert.rejects(
      downloadOutputFile({
        fetchImpl: bodyFetch(null), baseUrl: "http://127.0.0.1:8790", threadId: "t",
        path: "x.txt", destPath: target, overwrite: true,
      }),
      (error: unknown) => {
        assert.equal((error as { code?: string }).code, "DESTINATION_NOT_FILE");
        return true;
      },
    );
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

it("maps HTTP errors to the server envelope message", async () => {
  const dir = mkdtempSync(join(tmpdir(), "output-download-"));
  try {
    const fetchImpl: typeof fetch = (async () =>
      new Response(ENVELOPE, {
        status: 404,
        headers: { "content-type": "application/json" },
      })) as unknown as typeof fetch;
    await assert.rejects(
      downloadOutputFile({
        fetchImpl, baseUrl: "http://127.0.0.1:8790", threadId: "gone",
        path: "missing.txt", destPath: join(dir, "missing.txt"), overwrite: false,
      }),
      (error: unknown) => {
        const typed = error as { code?: string; statusCode?: number; message?: string };
        assert.equal(typed.code, "HTTP_ERROR");
        assert.equal(typed.statusCode, 404);
        assert.equal(typed.message, "Output file not found");
        return true;
      },
    );
    assert.equal(existsSync(join(dir, "missing.txt")), false);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

it("aborts a user-cancelled download before any bytes are written", async () => {
  const dir = mkdtempSync(join(tmpdir(), "output-download-"));
  try {
    const dest = join(dir, "big.bin");
    // Rejects on abort, including when the signal aborted before the call —
    // the way a real fetch does.
    const fetchImpl: typeof fetch = ((_url: unknown, init?: RequestInit) => {
      const signal = init?.signal;
      return new Promise<Response>((_resolve, reject) => {
        if (signal?.aborted) {
          reject(signal.reason);
          return;
        }
        signal?.addEventListener("abort", () => reject(signal.reason), { once: true });
      });
    }) as unknown as typeof fetch;
    const controller = new AbortController();
    const pending = downloadOutputFile({
      fetchImpl, baseUrl: "http://127.0.0.1:8790", threadId: "t",
      path: "big.bin", destPath: dest, overwrite: false, signal: controller.signal,
    });
    // Let the request start, then cancel it the way the Esc key does.
    await new Promise((resolve) => setTimeout(resolve, 10));
    controller.abort();
    await assert.rejects(pending, (error: unknown) => {
      assert.equal((error as { code?: string }).code, "DOWNLOAD_ABORTED");
      return true;
    });
    assert.equal(existsSync(dest), false);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

it("keeps the original file when cancel lands after the body is fully read", async () => {
  const dir = mkdtempSync(join(tmpdir(), "output-download-"));
  try {
    const dest = join(dir, "precious.bin");
    writeFileSync(dest, "precious");
    const controller = new AbortController();
    // The body ignores the request signal (not every fetch impl ties it to
    // the stream) and delivers everything; the cancel that lands while the
    // local write wraps up must still win instead of silently succeeding
    // and replacing the destination.
    const body = new ReadableStream<Uint8Array>({
      start(stream) {
        stream.enqueue(new TextEncoder().encode("downloaded"));
        stream.close();
        queueMicrotask(() => controller.abort());
      },
    });
    await assert.rejects(
      downloadOutputFile({
        fetchImpl: bodyFetch(body),
        baseUrl: "http://127.0.0.1:8790",
        threadId: "t",
        path: "big.bin",
        destPath: dest,
        overwrite: true,
        signal: controller.signal,
      }),
      (error: unknown) => {
        assert.equal((error as { code?: string }).code, "DOWNLOAD_ABORTED");
        return true;
      },
    );
    assert.equal(readFileSync(dest, "utf8"), "precious");
    assert.deepEqual(readdirSync(dir), ["precious.bin"]);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

it("aborts a stalled transfer through the pipeline signal, not just fetch", { timeout: 5000 }, async () => {
  const dir = mkdtempSync(join(tmpdir(), "output-download-"));
  try {
    const dest = join(dir, "precious.bin");
    writeFileSync(dest, "precious");
    const controller = new AbortController();
    // Headers and one chunk arrive, then the body stalls forever and —
    // unlike a real fetch — never listens to the request signal: only the
    // pipeline's own signal can tear the transfer down. Without it this
    // test never settles (hence the timeout guard).
    const body = new ReadableStream<Uint8Array>({
      start(stream) {
        stream.enqueue(new TextEncoder().encode("partial"));
      },
    });
    const pending = downloadOutputFile({
      fetchImpl: bodyFetch(body),
      baseUrl: "http://127.0.0.1:8790",
      threadId: "t",
      path: "big.bin",
      destPath: dest,
      overwrite: true,
      signal: controller.signal,
    });
    await new Promise((resolve) => setImmediate(resolve));
    controller.abort();
    await assert.rejects(pending, (error: unknown) => {
      assert.equal((error as { code?: string }).code, "DOWNLOAD_ABORTED");
      return true;
    });
    assert.equal(readFileSync(dest, "utf8"), "precious");
    assert.deepEqual(readdirSync(dir), ["precious.bin"]);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

it("times out a stalled body and removes the partial file", async () => {
  const dir = mkdtempSync(join(tmpdir(), "output-download-"));
  try {
    const dest = join(dir, "partial.bin");
    // Headers arrive immediately, then the body stalls forever; aborting the
    // request signal errors the body stream the way the real fetch does.
    const fetchImpl: typeof fetch = ((_url: unknown, init?: RequestInit) => {
      const body = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(new Uint8Array([0x61]));
          init?.signal?.addEventListener(
            "abort",
            () => controller.error(init.signal?.reason),
            { once: true },
          );
        },
      });
      return Promise.resolve(new Response(body, { status: 200 }));
    }) as unknown as typeof fetch;
    // AbortSignal.timeout does not keep the event loop alive, so hold it open
    // until the deadline fires.
    const keepAlive = setInterval(() => undefined, 20);
    try {
      await assert.rejects(
        downloadOutputFile({
          fetchImpl, baseUrl: "http://127.0.0.1:8790", threadId: "t",
          path: "partial.bin", destPath: dest, overwrite: false, timeoutMs: 50,
        }),
        (error: unknown) => {
          assert.equal((error as { code?: string }).code, "DOWNLOAD_TIMEOUT");
          return true;
        },
      );
    } finally {
      clearInterval(keepAlive);
    }
    assert.equal(existsSync(dest), false);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

it("keeps a private destination owner-only after overwrite", { skip: process.platform === "win32" }, async () => {
  const dir = mkdtempSync(join(tmpdir(), "output-download-"));
  try {
    const dest = join(dir, "private.txt");
    writeFileSync(dest, "old-secret");
    chmodSync(dest, 0o600);
    const result = await downloadOutputFile({
      fetchImpl: bodyFetch(chunkStream(new TextEncoder().encode("new-secret"))),
      baseUrl: "http://127.0.0.1:8790",
      threadId: "t",
      path: "private.txt",
      destPath: dest,
      overwrite: true,
    });
    assert.equal(result.bytes, "new-secret".length);
    // The staging file's 0600 rides the rename: overwrite must never widen
    // the destination beyond what its owner already allowed.
    assert.equal(statSync(dest).mode & 0o777, 0o600);
    assert.deepEqual(readdirSync(dir), ["private.txt"]);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
