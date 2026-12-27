import { MessageSchema, type Message } from "@ag-ui/core";
import { z } from "zod";
import type { SessionListItem } from "../config/index.js";
import type { DisplayMessage } from "../state/tui-state.js";
import type { LiveToolCallRecord } from "../state/live-run-state.js";
import { toolResultPayloadLooksFailed } from "../state/tool-result.js";
import type { DataArtifact } from "../state/data-task-state.js";
import { AguiClientError } from "./agui-client.js";
import { contextUsageSchema, contextWindowSchema, type ContextWindow } from "./context-usage.js";
import { downloadOutputFile } from "./output-downloader.js";

const summary = z.object({
  threadId: z.string(), title: z.string(), createdAt: z.string(), updatedAt: z.string(),
  status: z.enum(["running", "completed", "error", "interrupted", "waiting_for_input"]), hasCheckpoint: z.boolean(),
});
export const interaction = z.object({
  type: z.literal("human_feedback"), interruptId: z.string(), message: z.string(),
  options: z.array(z.string()).optional(), validationError: z.string().optional(),
});
export type PendingInteraction = z.infer<typeof interaction>;
const session = summary.extend({
  model: z.string().optional(),
  contextWindow: contextWindowSchema.nullish(),
  contextUsage: contextUsageSchema.nullish(),
  pendingInteractions: z.array(interaction).default([]),
  messages: z.array(z.unknown().transform((value) => MessageSchema.parse(value))),
  notice: z.string().nullable(),
});
export type SessionDetail = z.infer<typeof session>;

const traceUsage = z.object({
  inputTokens: z.number().nullable(),
  outputTokens: z.number().nullable(),
  totalTokens: z.number().nullable(),
  reasoningTokens: z.number().nullable(),
  cacheReadTokens: z.number().nullable(),
  modelCalls: z.number().nullable().optional(),
  modelCallsWithUsage: z.number().nullable().optional(),
});
const traceTotals = z.object({
  modelCalls: z.number(),
  modelRounds: z.number(),
  toolCalls: z.number(),
  toolRounds: z.number(),
  subagentRuns: z.number(),
});
export const traceSummary = z.object({
  runId: z.string(),
  nativeRunId: z.string(),
  threadId: z.string(),
  status: z.enum(["completed", "error", "waiting_for_input"]),
  errorMessage: z.string().nullable().optional(),
  startedAt: z.string().nullable().optional(),
  endedAt: z.string().nullable().optional(),
  durationMs: z.number(),
  model: z.string().nullable().optional(),
  usage: traceUsage.nullable(),
  totals: traceTotals,
});
export type TraceRunSummary = z.infer<typeof traceSummary>;
const traceStepStatus = z.enum(["ok", "error", "waiting_for_input"]);
const traceIo = z.object({ content: z.unknown(), truncated: z.boolean() });
const traceSubagent: z.ZodType<TraceSubagent> = z.lazy(() =>
  z.object({
    name: z.string(),
    status: traceStepStatus,
    errorMessage: z.string().nullable().optional(),
    startedAt: z.string().nullable().optional(),
    endedAt: z.string().nullable().optional(),
    durationMs: z.number(),
    modelCalls: z.number(),
    toolCalls: z.number(),
    toolRounds: z.number(),
    usage: traceUsage.nullable(),
    subagents: z.array(z.lazy(() => traceSubagent)),
  }),
);
export type TraceSubagent = {
  name: string;
  status: z.infer<typeof traceStepStatus>;
  errorMessage?: string | null | undefined;
  startedAt?: string | null | undefined;
  endedAt?: string | null | undefined;
  durationMs: number;
  modelCalls: number;
  toolCalls: number;
  toolRounds: number;
  usage: z.infer<typeof traceUsage> | null;
  subagents: TraceSubagent[];
};
export const traceDetail = traceSummary.extend({
  steps: z.array(
    z.object({
      kind: z.enum(["model", "tools"]),
      status: traceStepStatus,
      errorMessage: z.string().nullable().optional(),
      startedAt: z.string().nullable().optional(),
      endedAt: z.string().nullable().optional(),
      durationMs: z.number(),
      calls: z.array(
        z.object({
          name: z.string().optional(),
          model: z.string().nullable().optional(),
          status: traceStepStatus,
          errorMessage: z.string().nullable().optional(),
          startedAt: z.string().nullable().optional(),
          endedAt: z.string().nullable().optional(),
          durationMs: z.number(),
          usage: traceUsage.nullable().optional(),
          subagent: traceSubagent.nullable().optional(),
          input: traceIo.optional(),
          output: traceIo.optional(),
        }),
      ),
    }),
  ),
});
export type TraceRunDetail = z.infer<typeof traceDetail>;

export class SessionClient {
  constructor(private baseUrl: string, private fetchImpl: typeof fetch) {}

  private async read(path: string): Promise<unknown> {
    const response = await this.fetchImpl(this.baseUrl + path, { signal: AbortSignal.timeout(10_000) });
    const body = await response.json() as { data?: unknown; error?: { message?: string } };
    if (!response.ok) throw new AguiClientError(
      body.error?.message ?? `Session request failed (${response.status})`,
      "HTTP_ERROR", response.status,
    );
    return body.data;
  }

  async listSessions(options = { limit: 50 }): Promise<{ sessions: SessionListItem[] }> {
    const value = z.object({ sessions: z.array(summary) }).parse(await this.read(`/api/v1/sessions?limit=${options.limit}`));
    return { sessions: value.sessions.map((entry) => ({ ...entry, id: entry.threadId })) };
  }

  async getSession(id: string): Promise<SessionDetail> {
    return session.parse(await this.read(`/api/v1/sessions/${encodeURIComponent(id)}`));
  }

  async cancelRun(runId: string): Promise<void> {
    const response = await this.fetchImpl(
      `${this.baseUrl}/api/v1/runs/${encodeURIComponent(runId)}/cancel`,
      { method: "POST", signal: AbortSignal.timeout(10_000) },
    );
    if (response.status === 204 || response.status === 404) return;
    const body = await response.json().catch(() => ({})) as {
      error?: { message?: string };
    };
    const message = body.error?.message ?? `Cancel failed (${response.status})`;
    throw new AguiClientError(message, "HTTP_ERROR", response.status);
  }

  async listOutputs(threadId: string): Promise<DataArtifact[]> {
    let body: unknown;
    try {
      body = await this.read(`/api/v1/sessions/${encodeURIComponent(threadId)}/outputs`);
    } catch (error) {
      // A conversation that has not run yet has no session and no outputs.
      if (error instanceof AguiClientError && error.statusCode === 404) return [];
      throw error;
    }
    const value = z.object({ files: z.array(z.object({
      path: z.string(), size: z.number().nonnegative(), modifiedAt: z.string(),
    })) }).parse(body);
    return value.files.map((file) => ({
      id: file.path, title: file.path, kind: "file", type: "file",
      summary: `Session outputs: ${file.path}`, previewAvailable: true,
      recordedAtMs: Date.parse(file.modifiedAt),
      detail: { type: "file", path: file.path, size: file.size, mtime: file.modifiedAt },
    }));
  }

  async getOutputPreview(threadId: string, path: string): Promise<unknown> {
    const preview = await this.read(
      `/api/v1/sessions/${encodeURIComponent(threadId)}/outputs/preview?path=${encodeURIComponent(path)}`,
    ) as { content?: unknown; truncated?: unknown };
    if (preview.truncated !== true || typeof preview.content !== "string") return preview;
    return {
      ...preview,
      content: `${preview.content}\n\n[Preview truncated at 64 KiB; press d in /outputs to download the full file.]`,
    };
  }

  /** Saved per-run execution records derived from the backend's trace files. */
  async listRunTraces(threadId: string): Promise<TraceRunSummary[]> {
    let body: unknown;
    try {
      body = await this.read(`/api/v1/sessions/${encodeURIComponent(threadId)}/traces`);
    } catch (error) {
      // A conversation that has not run yet has no session and no trace records.
      if (error instanceof AguiClientError && error.statusCode === 404) return [];
      throw error;
    }
    const value = z.object({ runs: z.array(traceSummary) }).parse(body);
    return value.runs;
  }

  async getRunTrace(threadId: string, runId: string): Promise<TraceRunDetail> {
    return traceDetail.parse(
      await this.read(
        `/api/v1/sessions/${encodeURIComponent(threadId)}/traces/${encodeURIComponent(runId)}`,
      ),
    );
  }

  /** Stream a session output file to a local path (works with a remote server). */
  downloadOutput(
    threadId: string,
    path: string,
    destPath: string,
    options: { overwrite: boolean; signal?: AbortSignal | undefined } = { overwrite: false },
  ): Promise<{ savedPath: string; bytes: number }> {
    return downloadOutputFile({
      fetchImpl: this.fetchImpl,
      baseUrl: this.baseUrl,
      threadId,
      path,
      destPath,
      overwrite: options.overwrite,
      signal: options.signal,
    });
  }
}

/** Translate native AG-UI history directly into the existing Ink presentation model. */
export function restoreMessages(input: Message[]) {
  const messages: DisplayMessage[] = [];
  const tools = new Map<string, LiveToolCallRecord>();
  const timestamp = Date.now();
  let assistant: DisplayMessage | undefined;
  for (const message of input) {
    if (message.role === "user") {
      messages.push({ id: message.id, role: "user", timestamp, elements: [{
        type: "text", content: typeof message.content === "string" ? message.content : "[Non-text message]", timestamp,
      }] });
      assistant = undefined;
    } else if (message.role === "assistant") {
      if (!assistant) {
        assistant = { id: message.id, role: "assistant", timestamp, elements: [] };
        messages.push(assistant);
      }
      if (typeof message.content === "string" && message.content) {
        assistant.elements.push({ type: "text", content: message.content, timestamp });
      }
      for (const call of message.toolCalls ?? []) {
        const record: LiveToolCallRecord = {
          id: call.id, name: call.function.name, status: "pending", args: call.function.arguments,
        };
        tools.set(call.id, record);
        assistant.elements.push({ type: "tool_call", toolCallId: call.id, timestamp, toolCall: record });
      }
    } else if (message.role === "tool") {
      const record = tools.get(message.toolCallId);
      if (record) {
        record.status = message.error || toolResultPayloadLooksFailed(message.content) ? "failed" : "success";
        record.result = message.content;
      }
    }
  }
  return { messages, toolCalls: [...tools.values()], artifacts: [] };
}

export interface TuiContext {
  sessions: SessionClient;
  model: string;
  home: string;
  contextWindow?: ContextWindow | undefined;
  mounts?: string | undefined;
}
