"""Native LangChain instrumentation → LangSmith OTEL conversion → local OTLP JSON.

When ``DATAAGENT_OTLP_TRACES_ENDPOINT`` (or config ``otlp_endpoint``) is set, ended
spans are also pushed live via OTLP/HTTP in addition to the completion-time file.
Live OTLP export applies the same secret redaction as the local JSON file.
Models inside ordinary tools are omitted from both sinks; agent and subagent
model calls remain visible, as do tool results, errors and total duration.
"""

import logging
import os
from datetime import UTC
from pathlib import Path

from langchain_core.tracers.langchain import LangChainTracer
from langgraph.errors import GraphInterrupt
from langsmith import Client, RunTree
from langsmith.schemas import LangSmithInfo
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter
from opentelemetry.sdk.trace.sampling import ALWAYS_ON

from dataagent.diagnostics.logging import register_log_secrets
from dataagent.diagnostics.render import is_secret_name, log_event, redact_log_text, safe_error
from dataagent.extensions.execution_log import log_run
from dataagent.extensions.trace_exporter import LocalFileExporter, RedactingSpanExporter

logger = logging.getLogger(__name__)

# LangSmith's Client.create_run() calls `git describe` via subprocess with inherited
# stdin. A closed or piped stdin makes git block on the asyncio main thread, so the
# run never reaches the model. Setting an explicit revision skips that subprocess.
os.environ.setdefault("LANGCHAIN_REVISION_ID", "local")

# This provider does not consult OTEL_EXPORTER_OTLP_*. Live export has one
# process entry: DATAAGENT_OTLP_TRACES_ENDPOINT, overridden by the explicit argument.
_OTLP_ENDPOINT_ENV = "DATAAGENT_OTLP_TRACES_ENDPOINT"
_OTLP_HEADERS_ENV = "DATAAGENT_OTLP_HEADERS"


def resolve_otlp_endpoint(explicit: str | None = None) -> str | None:
    """Return a non-empty OTLP/HTTP traces endpoint, or None to disable live export.

    The value is the full traces URL. A collector base URL is not rewritten.
    """
    for candidate in (explicit, os.environ.get(_OTLP_ENDPOINT_ENV)):
        if candidate and (value := candidate.strip()):
            return value
    return None


def _parse_otlp_headers(raw: str | None = None) -> dict[str, str] | None:
    text = (raw if raw is not None else os.environ.get(_OTLP_HEADERS_ENV) or "").strip()
    if not text:
        return None
    headers: dict[str, str] = {}
    for part in text.split(","):
        if not part.strip():
            continue
        if "=" not in part:
            raise ValueError(f"Invalid {_OTLP_HEADERS_ENV} entry (expected key=value)")
        key, value = part.split("=", 1)
        headers[key.strip()] = value.strip()
    return headers or None


def _build_otlp_exporter(endpoint: str, headers: dict[str, str] | None = None) -> SpanExporter:
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    return OTLPSpanExporter(endpoint=endpoint, headers=headers)


def _message_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
            else:
                parts.append(str(item))
        return "\n".join(parts)
    return "" if content is None else str(content)


def _redacted_hook_result_preview(text: str, secrets: tuple[str, ...], *, limit: int = 4000) -> str:
    """Redact the full hook result, then truncate the preview copy."""
    redacted = redact_log_text(text, secrets)
    if len(redacted) <= limit:
        return redacted
    return redacted[:limit] + "...(truncated)"


def record_hook_short_circuit(
    *,
    name: str,
    entrypoint: str,
    matcher: str,
    tool_call: dict,
    message,
) -> None:
    """Record one confirmed before_tool short-circuit on the current hook span.

    Tracing being disabled or a write failure leaves the hook's return value unchanged.
    """
    try:
        from langsmith.run_helpers import get_current_run_tree

        run = get_current_run_tree()
        if run is None or not str(getattr(run, "name", "") or "").startswith(name):
            return
        client = getattr(run, "ls_client", None)
        preview_fn = getattr(client, "result_preview", None)
        text = _message_text(getattr(message, "content", ""))
        preview = (
            preview_fn(text) if preview_fn is not None else _redacted_hook_result_preview(text, ())
        )
        status = str(getattr(message, "status", "") or "").strip().lower() or "ok"
        run.add_metadata(
            {
                "dataagent.hook.event": "before_tool",
                "dataagent.hook.name": name,
                "dataagent.hook.entrypoint": entrypoint,
                "dataagent.hook.matcher": matcher,
                "dataagent.hook.tool_call_id": str((tool_call or {}).get("id") or ""),
                "dataagent.hook.tool_name": str((tool_call or {}).get("name") or ""),
                "dataagent.hook.short_circuited": True,
                "dataagent.hook.status": status,
                "dataagent.hook.result_preview": preview,
            }
        )
    except Exception:
        return


def record_subagent_error(error: str) -> None:
    """Record one task error on the active span. Callers keep their own reply payload."""
    if not error:
        return
    try:
        from langsmith.run_helpers import get_current_run_tree

        run = get_current_run_tree()
        if run is not None:
            run.add_metadata({"dataagent.subagent.error": str(error)})
    except Exception:
        return


def _is_agent_run(name, extra, agent_names) -> bool:
    """Recognize declared entries and native Agent roots, not their internal nodes."""
    metadata = (extra or {}).get("metadata") or {}
    return name in agent_names or bool(name and name == metadata.get("lc_agent_name"))


class _LocalOTELClient(Client):
    def __init__(self, *args, agent_names=(), result_preview=None, **kwargs):
        self.agent_names = agent_names
        self.result_preview = result_preview
        super().__init__(*args, **kwargs)

    def create_run(self, *args, **kwargs):
        super().create_run(*args, **self._with_identity(kwargs["id"], kwargs))

    def update_run(self, run_id, **kwargs):
        start_time, end_time = kwargs.get("start_time"), kwargs.get("end_time")
        if start_time is not None and end_time is not None:
            # Like the OTLP converter, astimezone interprets naive values as local.
            start_utc = start_time.astimezone(UTC)
            end_utc = end_time.astimezone(UTC)
            kwargs["end_time"] = max(start_utc, end_utc)
        super().update_run(run_id, **self._with_identity(run_id, kwargs))

    def _with_identity(self, run_id, kwargs):
        # Keep native run identities: SDK-generated OTel IDs are not RunTree IDs.
        extra = dict(kwargs.get("extra") or {})
        extra["metadata"] = {
            **(extra.get("metadata") or {}),
            "dataagent_trace_id": str(kwargs["trace_id"]),
            "dataagent_run_id": str(run_id),
            "dataagent_parent_run_id": str(kwargs.get("parent_run_id") or ""),
            "dataagent_dotted_order": kwargs["dotted_order"],
            "dataagent_error": kwargs.get("error") or "",
        }
        result = {**kwargs, "extra": extra}
        if (
            kwargs.get("run_type") == "chain"
            and kwargs.get("parent_run_id")
            and not _is_agent_run(kwargs.get("name"), extra, self.agent_names)
        ):
            # Internal middleware requests contain live model/runtime objects,
            # not just this invocation's messages. Keep their timing, not reprs.
            result.update(inputs={}, outputs={})
        return result


class LocalLangChainTracer(LangChainTracer):
    """Reuse native callbacks and SDK conversion, with request-scoped file commits.

    Optional live OTLP/HTTP export: pass ``otlp_endpoint`` or set
    ``DATAAGENT_OTLP_TRACES_ENDPOINT``. Ended spans are pushed immediately via
    ``SimpleSpanProcessor``; the local JSON file is still written on root finish.
    """

    def __init__(
        self,
        directory: Path | None = None,
        secrets: tuple[str, ...] = (),
        agent_names: tuple[str, ...] = (),
        *,
        otlp_endpoint: str | None = None,
        otlp_headers: dict[str, str] | str | None = None,
        **kwargs,
    ):
        if kwargs.get("client") is None:
            self.exporter = LocalFileExporter(directory, secrets)
            self.provider = TracerProvider(
                resource=Resource({"service.name": "dataagent"}),
                sampler=ALWAYS_ON,
                shutdown_on_exit=False,
            )
            self.provider.add_span_processor(SimpleSpanProcessor(self.exporter))
            endpoint = resolve_otlp_endpoint(otlp_endpoint)
            self.otlp_exporter: SpanExporter | None = None
            if endpoint is not None:
                if isinstance(otlp_headers, str):
                    headers = _parse_otlp_headers(otlp_headers)
                elif otlp_headers is not None:
                    headers = dict(otlp_headers)
                else:
                    headers = _parse_otlp_headers()
                register_log_secrets(
                    value for name, value in (headers or {}).items() if is_secret_name(name)
                )
                try:
                    remote = _build_otlp_exporter(endpoint, headers)
                    self.otlp_exporter = RedactingSpanExporter(remote, secrets)
                    self.provider.add_span_processor(SimpleSpanProcessor(self.otlp_exporter))
                    logger.info("OTLP live export enabled endpoint=%s", endpoint)
                except Exception as error:
                    logger.warning(
                        "OTLP_EXPORTER_INIT_ERROR endpoint=%s message=%s",
                        endpoint,
                        safe_error(error, secrets)["message"],
                    )
                    self.otlp_exporter = None
            kwargs["client"] = _LocalOTELClient(
                agent_names=agent_names,
                result_preview=lambda text: _redacted_hook_result_preview(text, secrets),
                api_url="http://localhost",
                tracing_mode="otel",
                otel_tracer_provider=self.provider,
                tracing_sampling_rate=1,
                # Preserve SDK operation order even for large concurrent traces.
                info=LangSmithInfo(
                    batch_ingest_config={
                        "size_limit": 100,
                        "scale_up_nthreads_limit": 0,
                        "scale_up_qsize_trigger": 1000,
                        "scale_down_nempty_trigger": 4,
                    }
                ),
            )
        else:
            self.otlp_exporter = None
        super().__init__(**kwargs)
        self.directory = directory
        self.secrets = secrets
        self.agent_names = agent_names
        if not hasattr(self, "otlp_exporter"):
            self.otlp_exporter = None

    def copy_with_metadata_defaults(self, *, metadata=None, tags=None):
        clone = super().copy_with_metadata_defaults(metadata=metadata, tags=tags)
        clone.directory = self.directory
        clone.secrets = self.secrets
        clone.agent_names = self.agent_names
        clone.exporter = self.exporter
        clone.provider = self.provider
        clone.otlp_exporter = self.otlp_exporter
        return clone

    def on_llm_new_token(self, token, **kwargs) -> None:
        """Full model messages are exported; per-token events are not retained."""

    def _start_trace(self, run: RunTree) -> None:
        super()._start_trace(run)
        log_run(run, self.run_map, self.secrets, starting=True)
        if run.run_type != "llm":
            return
        parent = self.run_map.get(str(run.parent_run_id))
        while parent is not None:
            # Native Agent metadata also covers automatic and nested subagents.
            if parent.run_type == "chain" and _is_agent_run(
                parent.name, parent.extra, self.agent_names
            ):
                return
            if parent.run_type == "tool":
                # langchain-core 1.6.1 checks this before both POST and PATCH. Keep
                # native bookkeeping, but never export this model to either sink.
                run.extra["__disabled"] = True
                return
            parent = self.run_map.get(str(parent.parent_run_id))

    def _mark_human_feedback(self, error, run_id) -> None:
        if not isinstance(error, GraphInterrupt) or not error.args:
            return
        interrupts = error.args[0]
        if not interrupts or not all(
            isinstance(item.value, dict)
            and item.value.get("type") == "human_feedback"
            and isinstance(item.value.get("message"), str)
            for item in interrupts
        ):
            return
        if (run := self.run_map.get(str(run_id))) is not None:
            run.add_metadata({"dataagent_run_status": "waiting_for_input"})

    def on_chain_error(self, error, *, run_id, **kwargs):
        self._mark_human_feedback(error, run_id)
        return super().on_chain_error(error, run_id=run_id, **kwargs)

    def on_tool_error(self, error, *, run_id, **kwargs):
        self._mark_human_feedback(error, run_id)
        return super().on_tool_error(error, run_id=run_id, **kwargs)

    def _end_trace(self, run: RunTree) -> None:
        log_run(run, self.run_map, self.secrets, starting=False)
        super()._end_trace(run)

    def _persist_run(self, run: RunTree) -> None:
        # agenerate() can skip on_llm_error when its gather is cancelled. Close
        # existing model runs before the root PATCH; file commit still happens
        # in _update_run_single, after all patches have been flushed.
        if not run.error or run.end_time is None:
            return
        pending = list(run.child_runs)
        while pending:
            child = pending.pop()
            pending.extend(child.child_runs)
            if child.run_type != "llm" or child.end_time is not None:
                continue
            try:
                child.end(
                    end_time=run.end_time,
                    error="Model wait interrupted locally when parent execution ended; "
                    "provider outcome unknown.",
                )
                log_run(child, self.run_map, self.secrets, starting=False)
                # Tool-internal models still need a local DEBUG end event.
                if not child.extra.get("__disabled"):
                    super()._update_run_single(child)
            except Exception as error:
                logger.warning(
                    "TRACE_SAVE_ERROR run=%s model_run=%s message=%s",
                    run.id,
                    child.id,
                    safe_error(error, self.secrets)["message"],
                )

    def _move_workflow_error_to_public_subagent(self, run: RunTree) -> None:
        """Move a workflow error summary onto this tracer's still-running public parent."""
        name = str(run.name or "")
        suffix = ".workflow"
        if not name.endswith(suffix) or run.parent_run_id is None:
            return
        metadata = (run.extra or {}).get("metadata")
        if not isinstance(metadata, dict):
            return
        error = metadata.get("dataagent.subagent.error")
        if not error:
            return
        parent = self.run_map.get(str(run.parent_run_id))
        if parent is None or str(parent.name or "") != name[: -len(suffix)]:
            return
        parent.add_metadata({"dataagent.subagent.error": str(error)})
        if (parent.extra or {}).get("metadata") is metadata:
            parent.extra["metadata"] = dict(metadata)
        metadata.pop("dataagent.subagent.error", None)

    def _update_run_single(self, run: RunTree) -> None:
        self._move_workflow_error_to_public_subagent(run)
        super()._update_run_single(run)
        if run.parent_run_id is not None:
            return
        metadata = (run.extra or {}).get("metadata") or {}
        correlation = {
            "request_id": metadata.get("dataagent_request_id"),
            "task_id": metadata.get("dataagent_a2a_task_id"),
            "message_id": metadata.get("dataagent_a2a_message_id"),
            "context_id": metadata.get("thread_id"),
            "root_run_id": metadata.get("dataagent_root_run_id"),
            "native_run_id": str(run.id),
            "trace_id": str(run.trace_id),
        }
        try:
            if run.extra.get("__disabled"):
                return
            self.client.flush()
            self.provider.force_flush()
            self.exporter.finish(str(run.trace_id), str(run.id))
            if correlation["task_id"]:
                log_event(
                    logger,
                    "a2a.trace.saved",
                    secrets=self.secrets,
                    **correlation,
                    trace_file=str(self.directory / f"{run.id}.json"),
                )
        except Exception as error:
            logger.warning(
                "TRACE_SAVE_ERROR run=%s message=%s",
                run.id,
                safe_error(error, self.secrets)["message"],
            )
            if correlation["task_id"]:
                log_event(
                    logger,
                    "a2a.trace.failed",
                    secrets=self.secrets,
                    level=logging.WARNING,
                    **correlation,
                    **safe_error(error, self.secrets),
                )
        finally:
            pending = [run]
            while pending:
                completed = pending.pop()
                self.order_map.pop(completed.id, None)
                self.run_map.pop(str(completed.id), None)
                # SDK 0.12.5 keeps ended spans when POST/PATCH were merged by its
                # worker. Release this root's entries after the queue has drained.
                self.client.otel_exporter._span_info.pop(completed.id)
                pending.extend(completed.child_runs)
