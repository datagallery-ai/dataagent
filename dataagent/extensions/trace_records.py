import ast
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_SPAN_KIND = "langsmith.span.kind"
_AGENT_NAME = "langsmith.metadata.lc_agent_name"
_SUBAGENT_TYPE = "langsmith.metadata.ls_agent_type"
_ROOT_RUN_ID = "langsmith.metadata.dataagent_root_run_id"
_RUN_STATUS = "langsmith.metadata.dataagent_run_status"
_PROMPT = "gen_ai.prompt"
_COMPLETION = "gen_ai.completion"
_REQUEST_MODEL = "gen_ai.request.model"
_RESPONSE_MODEL = "gen_ai.response.model"
_USAGE_INPUT = "gen_ai.usage.input_tokens"
_USAGE_OUTPUT = "gen_ai.usage.output_tokens"
_USAGE_TOTAL = "gen_ai.usage.total_tokens"
_USAGE_INPUT_DETAILS = "gen_ai.usage.input_token_details"
_USAGE_OUTPUT_DETAILS = "gen_ai.usage.output_token_details"
_USAGE_METADATA_ATTR = "langsmith.metadata.usage_metadata"

_MODEL_NODE = "model"
_TOOLS_NODE = "tools"

_IO_CLIP_CHARS = 8000


@dataclass
class Span:
    """A decoded OTLP span; only the fields this module uses are kept."""

    span_id: str
    parent_id: str | None
    name: str
    start_ns: int
    end_ns: int
    status_code: int
    status_message: str | None
    attrs: dict[str, Any]

    @property
    def kind(self) -> str:
        return str(self.attrs.get(_SPAN_KIND) or "chain")

    @property
    def duration_ms(self) -> int:
        return max(0, round((self.end_ns - self.start_ns) / 1_000_000))

    @property
    def waiting_for_input(self) -> bool:
        return self.attrs.get(_RUN_STATUS) == "waiting_for_input"

    @property
    def failed(self) -> bool:
        return self.status_code == 2 and not self.waiting_for_input

    @property
    def is_subagent(self) -> bool:
        """A span carrying the ``ls_agent_type=subagent`` flag (inherited by the whole subtree)."""
        return self.attrs.get(_SUBAGENT_TYPE) == "subagent"


def _decode_value(container: dict[str, Any]) -> Any:
    """Decode an attribute value from its OTLP typed representation."""
    if "stringValue" in container:
        return container["stringValue"]
    if "intValue" in container:
        return int(container["intValue"])
    if "doubleValue" in container:
        return container["doubleValue"]
    if "boolValue" in container:
        return container["boolValue"]
    if "arrayValue" in container:
        return [_decode_value(item) for item in container["arrayValue"].get("values", [])]
    if "kvlistValue" in container:
        return {
            item["key"]: _decode_value(item.get("value", {}))
            for item in container["kvlistValue"].get("values", [])
        }
    if "bytesValue" in container:
        return container["bytesValue"]
    return None


def _load_spans(path: Path) -> list[Span]:
    data = json.loads(path.read_text(encoding="utf-8"))
    spans: list[Span] = []
    for resource in data.get("resourceSpans", []):
        for scope in resource.get("scopeSpans", []):
            for raw in scope.get("spans", []):
                attrs = {
                    item["key"]: _decode_value(item.get("value", {}))
                    for item in raw.get("attributes", [])
                }
                status = raw.get("status", {})
                spans.append(
                    Span(
                        span_id=str(raw.get("spanId", "")),
                        parent_id=str(raw["parentSpanId"]) if raw.get("parentSpanId") else None,
                        name=str(raw.get("name", "")),
                        start_ns=int(raw.get("startTimeUnixNano") or 0),
                        end_ns=int(raw.get("endTimeUnixNano") or 0),
                        status_code=int(status.get("code") or 0),
                        status_message=status.get("message"),
                        attrs=attrs,
                    )
                )
    return spans


def _iso(ns: int) -> str | None:
    if ns <= 0:
        return None
    moment = datetime.fromtimestamp(ns / 1_000_000_000, tz=UTC)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _status(span: Span) -> str:
    if span.waiting_for_input:
        return "waiting_for_input"
    return "error" if span.failed else "ok"


def _as_dict(value: Any) -> dict[str, Any]:
    """Token-detail attribute: either a dict or the dict string repr langsmith writes."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = ast.literal_eval(value)
        except (ValueError, SyntaxError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _clip(value: Any, limit: int = _IO_CLIP_CHARS) -> dict[str, Any]:
    """Return small objects as-is; serialize and truncate oversized ones so task records stay bounded."""
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(value)
    if len(text) <= limit:
        return {"content": value, "truncated": False}
    return {"content": text[:limit], "truncated": True}


def _usage_details(attrs: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Two sources of token details, in order of reliability:

    1. ``langsmith.metadata.usage_metadata`` — the JSON string the tracer
       aggregated from messages; reasoning/cache details live here.
    2. ``gen_ai.usage.*_token_details`` — attributes langsmith 0.12.5 writes
       as a dict string repr; only present in some output shapes.
    """
    meta = attrs.get(_USAGE_METADATA_ATTR)
    if isinstance(meta, str) and meta.strip():
        try:
            parsed = json.loads(meta)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            return (
                parsed.get("input_token_details") or {},
                parsed.get("output_token_details") or {},
            )
    return (
        _as_dict(attrs.get(_USAGE_INPUT_DETAILS)),
        _as_dict(attrs.get(_USAGE_OUTPUT_DETAILS)),
    )


def _usage_of(span: Span) -> dict[str, Any] | None:
    """Usage of one model call; all three counts missing means unknown, not zero."""
    attrs = span.attrs
    if not any(key in attrs for key in (_USAGE_INPUT, _USAGE_OUTPUT, _USAGE_TOTAL)):
        return None
    input_details, output_details = _usage_details(attrs)
    return {
        "inputTokens": attrs.get(_USAGE_INPUT),
        "outputTokens": attrs.get(_USAGE_OUTPUT),
        "totalTokens": attrs.get(_USAGE_TOTAL),
        "reasoningTokens": output_details.get("reasoning"),
        "cacheReadTokens": input_details.get("cache_read"),
    }


def _aggregate_usage(spans: list[Span]) -> dict[str, Any] | None:
    """Sum usage across model spans; return None when no span carries usage."""
    per_span = [usage for span in spans if (usage := _usage_of(span)) is not None]
    if not per_span:
        return None

    def total(key: str) -> int | None:
        values = [usage[key] for usage in per_span if usage.get(key) is not None]
        return sum(values) if values else None

    return {
        "inputTokens": total("inputTokens"),
        "outputTokens": total("outputTokens"),
        "totalTokens": total("totalTokens"),
        "reasoningTokens": total("reasoningTokens"),
        "cacheReadTokens": total("cacheReadTokens"),
        "modelCalls": len(spans),
        "modelCallsWithUsage": len(per_span),
    }


class TraceTree:
    """Span-tree view of one trace file: indexing, subtree collection, node lookup."""

    def __init__(self, spans: list[Span]):
        self.spans = spans
        self.by_id = {span.span_id: span for span in spans}
        self.children: dict[str, list[Span]] = {}
        for span in spans:
            if span.parent_id:
                self.children.setdefault(span.parent_id, []).append(span)
        for bucket in self.children.values():
            bucket.sort(key=lambda span: span.start_ns)
        self.root = next((span for span in spans if span.parent_id is None), None)

    def agent_of(self, span: Span) -> str | None:
        """Owning agent: the span's own ``lc_agent_name`` (inherited from the nearest
        override), or the first one found walking up the parent chain."""
        current: Span | None = span
        visited: set[str] = set()
        while current is not None and current.span_id not in visited:
            visited.add(current.span_id)
            found = current.attrs.get(_AGENT_NAME)
            if isinstance(found, str) and found:
                return found
            current = self.by_id.get(current.parent_id) if current.parent_id else None
        return None

    def collect(self, start: Span) -> tuple[list[Span], list[Span]]:
        """Collect spans in the subtree of ``start``; return ``(owned spans, subagent chain roots)``.

        The ``ls_agent_type`` flag is inherited by the whole subagent subtree,
        so a subagent boundary is either the flag turning on (entering a
        subagent from the parent agent — compiled subagents inherit the
        parent's ``lc_agent_name`` via config merge, so the flag flip is the
        only reliable marker there) or the owning agent changing inside an
        already-flagged subtree (nested declared subagents). Walking down from
        ``start``, such a span is a subagent chain root — record it and stop
        descending; the subagent interior is handled recursively by
        ``_subagent_section``.
        """
        owned: list[Span] = []
        subroots: list[Span] = []
        stack = [(child, start) for child in self.children.get(start.span_id, ())]
        while stack:
            span, parent = stack.pop()
            if span.is_subagent and (
                not parent.is_subagent or self.agent_of(span) != self.agent_of(parent)
            ):
                subroots.append(span)
                continue
            owned.append(span)
            stack.extend((child, span) for child in self.children.get(span.span_id, ()))
        owned.sort(key=lambda span: span.start_ns)
        subroots.sort(key=lambda span: span.start_ns)
        return owned, subroots

    def main_agent_spans(self) -> tuple[list[Span], list[Span]]:
        """``collect`` from the root: the main agent's own spans plus subagent roots.

        Entry graphs (manifest/compiled) wrap the real main loop below extra
        chain nodes, so main-loop nodes may sit several levels under the root;
        callers that need the loop must walk these owned spans instead of the
        root's direct children.
        """
        return self.collect(self.root)

    def node_runs(self, node_name: str) -> list[Span]:
        """Runs of the named main-loop node in the main agent's subtree (one execution = one round)."""
        owned, _ = self.main_agent_spans()
        return [span for span in owned if span.name == node_name]

    def direct_children(self, span: Span) -> list[Span]:
        return list(self.children.get(span.span_id, ()))

    def model_name(self) -> str | None:
        """Response model name of the first model span; falls back to the request model name."""
        llms = sorted(
            (span for span in self.spans if span.kind == "llm"),
            key=lambda span: span.start_ns,
        )
        for span in llms:
            name = span.attrs.get(_RESPONSE_MODEL) or span.attrs.get(_REQUEST_MODEL)
            if isinstance(name, str) and name:
                return name
        return None


def _subagent_section(tree: TraceTree, span: Span) -> dict[str, Any]:
    owned, nested = tree.collect(span)
    llms = [item for item in owned if item.kind == "llm"]
    tools = [item for item in owned if item.kind == "tool"]
    tool_rounds = [item for item in owned if item.kind == "chain" and item.name == _TOOLS_NODE]
    return {
        # Prefer the span's own run name: compiled subagents inherit the
        # parent's lc_agent_name, so the attribute names the parent here.
        "name": span.name or span.attrs.get(_AGENT_NAME),
        "status": _status(span),
        "errorMessage": span.status_message if span.failed else None,
        "startedAt": _iso(span.start_ns),
        "endedAt": _iso(span.end_ns),
        "durationMs": span.duration_ms,
        "modelCalls": len(llms),
        "toolCalls": len(tools),
        "toolRounds": len(tool_rounds),
        "usage": _aggregate_usage(llms),
        "subagents": [_subagent_section(tree, item) for item in nested],
    }


def _tool_call_entry(tree: TraceTree, span: Span, *, include_io: bool) -> dict[str, Any]:
    _, subroots = tree.collect(span)
    entry: dict[str, Any] = {
        "name": span.name,
        "status": _status(span),
        "errorMessage": span.status_message if span.failed else None,
        "startedAt": _iso(span.start_ns),
        "endedAt": _iso(span.end_ns),
        "durationMs": span.duration_ms,
    }
    if subroots:
        entry["subagent"] = _subagent_section(tree, subroots[0])
    if include_io:
        entry["input"] = _clip(span.attrs.get(_PROMPT))
        entry["output"] = _clip(span.attrs.get(_COMPLETION))
    return entry


def _model_step_entry(tree: TraceTree, node: Span) -> dict[str, Any]:
    owned, _ = tree.collect(node)
    calls = []
    for span in (item for item in owned if item.kind == "llm"):
        attrs = span.attrs
        calls.append(
            {
                "model": attrs.get(_RESPONSE_MODEL) or attrs.get(_REQUEST_MODEL),
                "status": _status(span),
                "errorMessage": span.status_message if span.failed else None,
                "startedAt": _iso(span.start_ns),
                "endedAt": _iso(span.end_ns),
                "durationMs": span.duration_ms,
                "usage": _usage_of(span),
            }
        )
    return {
        "kind": "model",
        "status": _status(node),
        "errorMessage": node.status_message if node.failed else None,
        "startedAt": _iso(node.start_ns),
        "endedAt": _iso(node.end_ns),
        "durationMs": node.duration_ms,
        "calls": calls,
    }


def _tools_step_entry(tree: TraceTree, node: Span, *, include_io: bool) -> dict[str, Any]:
    owned, _ = tree.collect(node)
    calls = [
        _tool_call_entry(tree, span, include_io=include_io) for span in owned if span.kind == "tool"
    ]
    return {
        "kind": "tools",
        "status": _status(node),
        "errorMessage": node.status_message if node.failed else None,
        "startedAt": _iso(node.start_ns),
        "endedAt": _iso(node.end_ns),
        "durationMs": node.duration_ms,
        "calls": calls,
    }


def _steps(tree: TraceTree, *, include_io: bool) -> list[dict[str, Any]]:
    """Main-loop timeline: the main agent's ``model``/``tools`` node runs, sorted by start time.

    Entry graphs wrap the real main loop below extra chain nodes, so the
    timeline walks the main agent's whole subtree (``collect``) instead of the
    root's direct children; subagent subtrees stay excluded.
    """
    owned, _ = tree.main_agent_spans()
    steps: list[dict[str, Any]] = []
    for node in owned:  # owned is already sorted by start time
        if node.name == _MODEL_NODE:
            steps.append(_model_step_entry(tree, node))
        elif node.name == _TOOLS_NODE:
            steps.append(_tools_step_entry(tree, node, include_io=include_io))
    return steps


def _run_totals(tree: TraceTree) -> dict[str, int]:
    owned, subroots = tree.main_agent_spans()
    return {
        # modelCalls/toolCalls cover the whole tree (subagents included); the
        # two rounds count the main loop only.
        "modelCalls": len([span for span in tree.spans if span.kind == "llm"]),
        "modelRounds": len([span for span in owned if span.name == _MODEL_NODE]),
        "toolCalls": len([span for span in tree.spans if span.kind == "tool"]),
        "toolRounds": len([span for span in owned if span.name == _TOOLS_NODE]),
        "subagentRuns": len(subroots),
    }


def run_record(
    path: Path, thread_id: str, *, with_steps: bool = False, include_io: bool = False
) -> dict[str, Any] | None:
    """Convert one trace file into a run record; return None on file-parse or
    record-assembly failure or when there is no root — a single bad file is
    skipped instead of taking down the session's other runs."""
    try:
        tree = TraceTree(_load_spans(path))
        root = tree.root
        if root is None:
            return None
        # Assembly is defensive against arbitrary on-disk data: timestamp
        # overflow (ValueError/OverflowError), string-shaped token counts
        # (TypeError) etc. degrade to skipping the file with a warning.
        # LangGraph handles a pause at the root. The interrupt bubbles up
        # through the root's child span even though the root itself ends normally.
        status = _status(root)
        if status == "ok":
            status = (
                "waiting_for_input"
                if any(span.waiting_for_input for span in tree.direct_children(root))
                else "completed"
            )
        record: dict[str, Any] = {
            "runId": root.attrs.get(_ROOT_RUN_ID) or path.stem,
            "nativeRunId": path.stem,
            "threadId": thread_id,
            "status": status,
            "errorMessage": root.status_message if root.failed else None,
            "startedAt": _iso(root.start_ns),
            "endedAt": _iso(root.end_ns),
            "durationMs": root.duration_ms,
            "model": tree.model_name(),
            "usage": _aggregate_usage([span for span in tree.spans if span.kind == "llm"]),
            "totals": _run_totals(tree),
        }
        if with_steps:
            record["steps"] = _steps(tree, include_io=include_io)
        return record
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OverflowError,
    ) as error:
        logger.warning("TRACE_RECORD_ERROR file=%s message=%s", path.name, error)
        return None


def _iter_trace_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(directory.glob("*.json"))


def list_run_records(directory: Path, thread_id: str, limit: int) -> list[dict[str, Any]]:
    """Summaries of every root execution in a session, newest first, truncated to ``limit``."""
    records = []
    for path in _iter_trace_files(directory):
        record = run_record(path, thread_id)
        if record is not None:
            records.append(record)
    records.sort(key=lambda item: (item["startedAt"] or "", item["nativeRunId"]), reverse=True)
    return records[:limit]


def find_run_record(
    directory: Path, thread_id: str, run_id: str, *, include_io: bool = False
) -> dict[str, Any] | None:
    """Find one trace by AG-UI runId (or native run ID) and expand its timeline steps."""
    for path in _iter_trace_files(directory):
        record = run_record(path, thread_id, with_steps=True, include_io=include_io)
        if record is None:
            continue
        if run_id in (record["runId"], record["nativeRunId"]):
            return record
    return None
