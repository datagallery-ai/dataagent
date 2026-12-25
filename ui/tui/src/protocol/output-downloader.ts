/** Download a session output file over HTTP and stream it to a local path. */

import { randomUUID } from "node:crypto";
import { createWriteStream } from "node:fs";
import { link, mkdir, rename, rm, stat, unlink } from "node:fs/promises";
import path from "node:path";
import { Readable, Transform } from "node:stream";
import { pipeline } from "node:stream/promises";
import { AguiClientError } from "./agui-client.js";

export interface DownloadedOutput {
  savedPath: string;
  bytes: number;
}

export interface OutputDownloadOptions {
  fetchImpl: typeof fetch;
  baseUrl: string;
  threadId: string;
  path: string;
  destPath: string;
  overwrite: boolean;
  /** Cancels the transfer (headers and body), e.g. the user pressing Esc. */
  signal?: AbortSignal | undefined;
  /** Hard ceiling for one download; test seam, defaults to DOWNLOAD_TIMEOUT_MS. */
  timeoutMs?: number | undefined;
  /** Test seam for the exclusive promotion step, defaults to fs link. */
  linkImpl?: typeof link | undefined;
}

/** A stalled transfer must not wedge the outputs view; Esc still cancels sooner. */
const DOWNLOAD_TIMEOUT_MS = 300_000;

function mapAbortError(error: unknown): unknown {
  if (!(error instanceof Error)) return error;
  if (error.name === "TimeoutError") {
    return new AguiClientError("下载超时，已中止", "DOWNLOAD_TIMEOUT");
  }
  if (error.name === "AbortError") {
    return new AguiClientError("下载已取消", "DOWNLOAD_ABORTED");
  }
  return error;
}

/**
 * Map the merged signal's own state: the pipeline rejects with a generic
 * AbortError that drops the reason, so timeout and user cancel are told
 * apart from the signal, not from whatever error object reaches the catch.
 */
function abortErrorFor(signal: AbortSignal): AguiClientError {
  if (signal.reason instanceof Error && signal.reason.name === "TimeoutError") {
    return new AguiClientError("下载超时，已中止", "DOWNLOAD_TIMEOUT");
  }
  return new AguiClientError("下载已取消", "DOWNLOAD_ABORTED");
}

/**
 * Staging path next to the destination. Same directory so the final promotion
 * is a same-filesystem rename (atomic); the pid + random suffix keeps
 * concurrent downloads in this process from colliding.
 */
function stagingPathFor(destination: string): string {
  return `${destination}.${process.pid}-${randomUUID().slice(0, 12)}.part`;
}

/** Download an outputs file. Relative destPath resolves against the process cwd. */
export async function downloadOutputFile(
  options: OutputDownloadOptions,
): Promise<DownloadedOutput> {
  if (options.signal?.aborted) {
    throw new AguiClientError("下载已取消", "DOWNLOAD_ABORTED");
  }
  const destination = path.resolve(options.destPath);
  const existing = await stat(destination).catch(() => undefined);
  if (existing && !existing.isFile()) {
    throw new AguiClientError(`目标路径不是文件：${destination}`, "DESTINATION_NOT_FILE");
  }
  if (existing && !options.overwrite) {
    throw new AguiClientError(`目标文件已存在：${destination}`, "DESTINATION_EXISTS");
  }
  const url =
    `${options.baseUrl}/api/v1/sessions/${encodeURIComponent(options.threadId)}` +
    `/outputs/download?path=${encodeURIComponent(options.path)}`;
  const timeoutSignal = AbortSignal.timeout(options.timeoutMs ?? DOWNLOAD_TIMEOUT_MS);
  const signal = options.signal ? AbortSignal.any([options.signal, timeoutSignal]) : timeoutSignal;
  let response: Response;
  try {
    response = await options.fetchImpl(url, { signal });
  } catch (error) {
    throw mapAbortError(error);
  }
  if (!response.ok) {
    const body = await response.json().catch(() => ({})) as {
      error?: { message?: string };
    };
    throw new AguiClientError(
      body.error?.message ?? `下载失败 (${response.status})`,
      "HTTP_ERROR",
      response.status,
    );
  }
  if (!response.body) {
    throw new AguiClientError("下载响应没有内容", "EMPTY_BODY");
  }
  // Never write the destination directly: a truncating open followed by a
  // failed transfer would destroy the user's existing file. Bytes land in a
  // staging file and are promoted atomically only after the transfer succeeds,
  // so a cancelled or failed download leaves the destination untouched.
  const staging = stagingPathFor(destination);
  await mkdir(path.dirname(destination), { recursive: true });
  let bytes = 0;
  const counter = new Transform({
    transform(chunk: Buffer, _encoding: string, callback) {
      bytes += chunk.length;
      callback(null, chunk);
    },
  });
  try {
    // The merged signal rides the pipeline too, not just fetch: a body that
    // ignores the request signal (custom fetch impls) or a cancel landing
    // after the headers still tears the transfer down here, instead of
    // streaming on to a completed staging file and replacing the destination.
    await pipeline(
      Readable.fromWeb(response.body as import("node:stream/web").ReadableStream),
      counter,
      // Owner-only staging: an overwrite must never widen the destination's
      // permissions (umask 022 would otherwise land a 0644 file on a 0600
      // target and expose it to other local users mid-download already).
      createWriteStream(staging, { flags: "wx", mode: 0o600 }),
      { signal },
    );
  } catch (error) {
    // A cancelled or failed transfer only removes its own staging file.
    await rm(staging, { force: true }).catch(() => undefined);
    if (signal.aborted) throw abortErrorFor(signal);
    throw mapAbortError(error);
  }
  try {
    if (signal.aborted) {
      // Cancel or timeout won the race to the promotion step (body fully in
      // staging, Esc pressed before the rename): the user aborted, so the
      // destination is never replaced; only the staging file is cleaned.
      throw abortErrorFor(signal);
    }
    if (options.overwrite) {
      // Same-directory rename replaces the target atomically.
      await rename(staging, destination);
    } else {
      try {
        // link refuses an existing target atomically, so a destination created
        // after the pre-flight check by another process is never clobbered.
        await (options.linkImpl ?? link)(staging, destination);
      } catch (error) {
        if ((error as NodeJS.ErrnoException).code === "EEXIST") {
          throw new AguiClientError(`目标文件已存在：${destination}`, "DESTINATION_EXISTS");
        }
        // Any other link failure means exclusive creation cannot be guaranteed
        // (e.g. a filesystem without hard links). rename would silently replace
        // whatever appeared at the destination since the pre-flight check, so
        // abort instead; replacing the destination stays gated on the user
        // confirming overwrite (the rename branch above).
        const code = (error as NodeJS.ErrnoException).code ?? "UNKNOWN";
        throw new AguiClientError(
          `无法安全写入目标（link ${code}）：${destination}`,
          "DESTINATION_UNSAFE",
        );
      }
      await unlink(staging).catch(() => undefined);
    }
  } catch (error) {
    await rm(staging, { force: true }).catch(() => undefined);
    if (error instanceof AguiClientError) throw error;
    throw mapAbortError(error);
  }
  return { savedPath: destination, bytes };
}
