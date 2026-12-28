"""Local AG-UI endpoint with explicit terminal and recovery semantics."""

import asyncio
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import anyio
from ag_ui.core import (
    CustomEvent,
    EventType,
    MessagesSnapshotEvent,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)
from ag_ui.encoder import EventEncoder
from ag_ui_langgraph.utils import langchain_messages_to_agui
from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import StreamingResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.background import BackgroundTask
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from dataagent import PreparedRuntime, safe_error
from dataagent.host import (
    AGENT_ID_PATTERN,
    ERROR_CODES,
    OPAQUE_ID_PATTERN,
    check_session_sandbox,
    diagnostic_traceback,
    log_context,
    model_context_limits,
    safe_interrupt_fields,
    stop_run_commands,
    summarize_session_title,
)
from dataagent.server.a2a.agent_card import JSONRPC_PATH
from dataagent.server.a2a.request_context import route_path
from dataagent.server.agents import (
    ExtensionReloadError,
    SessionAgents,
    abort_sandbox_run,
    open_session_agents,
)
from dataagent.server.envelopes import ApiError, register_error_handlers, success
from dataagent.server.instances import (
    DEFAULT_AGENT,
    ActiveInstance,
    active_agents,
    get_instances,
    implicit_agent_id,
    instance_lifespan,
    read_agents,
    register_instance_routes,
    require_agent_id,
)
from dataagent.server.outputs import list_outputs, preview_output, serve_output
from dataagent.server.product import ConversationReadyGuard, register_product_routes
from dataagent.server.run_streams import RunStreams
from dataagent.server.sessions import (
    Sessions,
    SessionTurn,
    archived_session_state,
    continuation_configurable,
    home_lock,
    pending_hitl_interrupts,
    pending_interactions,
    public_session,
    saved_session_state,
)
from dataagent.server.traces import register_trace_routes

logger = logging.getLogger("dataagent.api")

_HITL_RESUME_ERROR = {
    "code": "HITL_POLICY_INCOMPATIBLE",
    "message": "The confirmation policy has changed. Start a new conversation to continue.",
}
_HISTORY_CONFIG_NOTICE = (
    "The previous model or extensions are unavailable. History is still readable. "
    "Choose available settings for a new turn."
)
_TASK_CONTEXT_EDIT_NOTICE = (
    "This Agent saves business context across turns. Send a new question to revise the request."
)


class RequestLogging:
    """Bind correlation through the complete ASGI stream without buffering or task wrappers."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http" or route_path(scope) == JSONRPC_PATH:
            return await self.app(scope, receive, send)
        candidate = dict(scope.get("headers", ())).get(b"x-request-id", b"").decode("latin-1")
        request_id = candidate if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", candidate) else str(uuid4())
        token = log_context.set({"requestId": request_id})

        async def correlated_send(message: Message):
            if message["type"] == "http.response.start":
                headers = [
                    (key, value)
                    for key, value in message.get("headers", ())
                    if key.lower() != b"x-request-id"
                ]
                message = {
                    **message,
                    "headers": [*headers, (b"x-request-id", request_id.encode("ascii"))],
                }
                if message["status"] >= 500:
                    logger.error(
                        "HTTP error status=%s method=%s path=%s",
                        message["status"],
                        scope["method"],
                        scope["path"],
                        extra={"stage": "http"},
                    )
            await send(message)

        try:
            await self.app(scope, receive, correlated_send)
        except Exception as error:
            logger.error(
                "HTTP request failed method=%s path=%s",
                scope["method"],
                scope["path"],
                extra={"stage": "http", "stack": diagnostic_traceback(error)},
            )
            raise
        finally:
            log_context.reset(token)


class DisconnectAwareResponse(StreamingResponse):
    """Cancel silent model streams too, including ASGI 2.4+ receive disconnects."""

    async def __call__(self, scope, receive, send):
        producer = asyncio.create_task(self.stream_response(send))
        disconnect = asyncio.create_task(self.listen_for_disconnect(receive))
        try:
            done, _ = await asyncio.wait(
                (producer, disconnect), return_when=asyncio.FIRST_COMPLETED
            )
            if producer in done:
                try:
                    await producer
                except OSError:
                    pass  # The connection is already closed; never send a terminal now.
        finally:
            # One edge cancellation lets LangGraph unwind its model/tool tasks. Await
            # it before closing generators, avoiding concurrent anext()/aclose().
            with anyio.CancelScope(shield=True):
                for task in (producer, disconnect):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(producer, disconnect, return_exceptions=True)
                try:
                    await self.body_iterator.aclose()
                finally:
                    if self.background is not None:
                        await self.background()


class TitleInput(BaseModel):
    question: str = Field(min_length=1, max_length=2000)


class QueryInput(RunAgentInput):
    background: bool = False
    model_alias: str | None = Field(default=None, alias="modelAlias", min_length=1, max_length=128)
    resume_run_id: str | None = Field(
        default=None, alias="resumeRunId", pattern=f"^{OPAQUE_ID_PATTERN}$"
    )
    edit_message_id: str | None = Field(default=None, alias="editMessageId")

    answers: dict[str, str] | None = None
    extension_selection: dict[str, list[str]] | None = Field(
        default=None, alias="extensionSelection"
    )
    model_config = ConfigDict(extra="forbid", populate_by_name=True, hide_input_in_errors=True)

    @model_validator(mode="after")
    def minimal_query(self):
        if any(
            not re.fullmatch(OPAQUE_ID_PATTERN, value) for value in (self.thread_id, self.run_id)
        ):
            raise ValueError("threadId and runId must be safe opaque IDs of at most 128 characters")
        if self.extension_selection is not None:
            for items in self.extension_selection.values():
                if any(not re.fullmatch(AGENT_ID_PATTERN, item) for item in items):
                    raise ValueError("extensionSelection contains an invalid plugin or Skill name")
        if self.answers is not None:
            if self.background and not self.resume_run_id:
                raise ValueError("Background feedback requires the originating resumeRunId")
            if self.edit_message_id:
                raise ValueError("Editing cannot answer an interaction")
            if not self.answers or self.messages:
                raise ValueError("Resume requires answers and no new messages")
            if (
                self.state not in (None, {})
                or self.tools
                or self.context
                or self.forwarded_props
                or self.resume
                or self.parent_run_id
            ):
                raise ValueError("Resume cannot inject client state or replay a run")
            return self
        if len(self.messages) != 1 or self.messages[0].role != "user":
            raise ValueError(
                "Send exactly one new user message; the server owns conversation history"
            )
        message = self.messages[0]
        if not isinstance(message.content, str) or not message.content.strip():
            raise ValueError("A nonempty text message is required")
        if getattr(message, "subagent_run_id", None) is not None:
            raise ValueError("Subagent messages are not accepted as user input")
        if self.state not in (None, {}) or self.tools or self.context or self.forwarded_props:
            raise ValueError(
                "Client state, tools, context and forwardedProps injection is unsupported"
            )
        if self.resume or self.parent_run_id:
            raise ValueError("Interrupt resume, edits and run replay are unsupported")
        return self


def _model_context(runtime, model) -> dict:
    return {
        "model": runtime.public_model_name(),
        "contextWindow": model_context_limits(runtime, model),
    }


def agentkit_health_body(runtime: PreparedRuntime, instance_id: str, model=None) -> dict:
    """Read model and plugin readiness from an in-process runtime. Does not start a process."""
    return {
        "protocol": "dataagent",
        **_model_context(runtime, model),
        "instanceId": instance_id,
        "plugins": runtime.settings.plugins.enabled,
        "home": str(runtime.paths.home),
        "entry": runtime.settings.dataagent.entry,
        "user": runtime.paths.user_id,
        "timeoutSeconds": runtime.settings.server.run_timeout_seconds,
    }


class _SandboxStartupError(ValueError):
    """Isolation is mandatory when requested, even for a degraded REST server."""


@asynccontextmanager
async def conversation_lifespan(app, runtime: PreparedRuntime, *, model=None):
    """Attach the single Agent and its host-owned session index to serve and A2A."""
    try:
        await asyncio.to_thread(check_session_sandbox, runtime)
    except (ValueError, OSError) as error:
        raise _SandboxStartupError(str(error)) from error
    async with (
        open_session_agents(runtime, model=model) as agents,
        Sessions(runtime.paths.sessions_db) as sessions,
    ):
        app.state.sessions = sessions
        app.state.checkpointer = agents.checkpointer
        app.state.agents = agents
        app.state.run_streams = await RunStreams(sessions).open()
        try:
            yield
        finally:
            await app.state.run_streams.close()
            app.state.agents = None
            app.state.sessions = None
            app.state.checkpointer = None


def _turn_text(messages) -> str:
    selected = None
    for message in messages or ():
        if getattr(message, "role", None) == "user":
            selected = message
    if selected is None and messages:
        selected = messages[-1]
    if selected is None:
        return ""
    content = getattr(selected, "content", "")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        if isinstance(item, str):
            parts.append(item)
            continue
        text = item.get("text") if isinstance(item, dict) else getattr(item, "text", None)
        if isinstance(text, str):
            parts.append(text)
    return " ".join(parts)


def _release_turn(
    turn: SessionTurn,
    busy: set[tuple[str, str]],
    key: tuple[str, str],
    *,
    unregister=None,
):
    async def release():
        # Also runs if sending response headers fails before the body starts.
        try:
            await turn.release()
        finally:
            busy.discard(key)
            if unregister is not None:
                unregister()

    return release


class _RunCancelled(Exception):
    """The caller asked this run to stop before it reaches a success terminal."""


class _ActiveRun:
    def __init__(self, agent_id: str, instance: ActiveInstance | None, thread_id: str) -> None:
        self.thread_id = thread_id
        self.agent_id = agent_id
        self.instance = instance
        self.event = asyncio.Event()
        self.finished = False


_STREAM_END = object()


async def _register_run(
    app: FastAPI, run_id: str, agent_id: str | None, thread_id: str
) -> tuple[SessionAgents, _ActiveRun]:
    instance = await get_instances(app).acquire_run(agent_id) if agent_id is not None else None
    agents = instance.agents if instance is not None else active_agents(app)
    if agents is None:
        raise HTTPException(503, "Conversation engine is not ready.")
    runs = app.state.active_runs
    if run_id in runs:
        if instance is not None:
            instance.release_run()
        raise HTTPException(409, "A run with this runId is already active")
    handle = _ActiveRun(agent_id or DEFAULT_AGENT, instance, thread_id)
    runs[run_id] = handle
    return agents, handle


def _unregister_run(app, run_id: str, handle: _ActiveRun) -> None:
    runs = getattr(app.state, "active_runs", None)
    if isinstance(runs, dict) and runs.get(run_id) is handle:
        del runs[run_id]
        if handle.instance is not None:
            handle.instance.release_run()


def cancel_active_run(app, run_id: str, agent_id: str | None = None) -> bool:
    """Stop one live turn. Missing and already finished runs are not success."""
    runs = getattr(app.state, "active_runs", None)
    if not isinstance(runs, dict):
        return False
    handle = runs.get(run_id)
    if handle is None or handle.finished or (agent_id is not None and handle.agent_id != agent_id):
        return False
    handle.event.set()
    # Sandboxed commands of this run end now; later tool calls of the same run start none.
    stop_run_commands(run_id, handle.thread_id)
    return True


async def _pull(iterator):
    try:
        return await iterator.__anext__()
    except StopAsyncIteration:
        return _STREAM_END


async def _pull_or_cancel(iterator, handle: _ActiveRun):
    if handle.event.is_set():
        raise _RunCancelled
    pull = asyncio.create_task(_pull(iterator))
    stop = asyncio.create_task(handle.event.wait())
    try:
        await asyncio.wait((pull, stop), return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError:
        with anyio.CancelScope(shield=True):
            pull.cancel()
            stop.cancel()
            await asyncio.gather(pull, stop, return_exceptions=True)
        raise
    if handle.event.is_set():
        if not pull.done():
            pull.cancel()
        await asyncio.gather(pull, return_exceptions=True)
        if not stop.done():
            stop.cancel()
        await asyncio.gather(stop, return_exceptions=True)
        raise _RunCancelled
    if not stop.done():
        stop.cancel()
    await asyncio.gather(stop, return_exceptions=True)
    return pull.result()


async def _iter_until_cancelled(upstream, handle: _ActiveRun, deadline: float):
    iterator = upstream.__aiter__()
    while True:
        # Expire execution at the next pull, outside the caller's SSE/SQLite writes.
        # One deadline covers the entire run, including time between pulls.
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError
        async with asyncio.timeout_at(deadline):
            event = await _pull_or_cancel(iterator, handle)
        if event is _STREAM_END:
            return
        if handle.event.is_set():
            raise _RunCancelled
        yield event


class _StreamProtocolError(RuntimeError):
    """The upstream adapter broke the one-terminal-event stream contract."""

    error_code = "INCOMPLETE_STREAM"


def _public_run_error(event, secrets: tuple[str, ...]) -> RunErrorEvent:
    """Return a terminal error without credentials or the upstream raw payload."""
    message = safe_error(
        RuntimeError(str(getattr(event, "message", "") or "RUN_ERROR")),
        secrets,
    )["message"]
    upstream = str(getattr(event, "code", "") or "")
    code = upstream if upstream in ERROR_CODES else "INTERNAL_ERROR"
    return RunErrorEvent(message=message, code=code)


def _a2a_owns_interruption(state) -> bool:
    """A2A answers must go through the Task and its pause ID."""
    return bool(state.interrupts and (state.metadata or {}).get("dataagent_a2a_task_id"))


def _has_incompatible_hitl(state, context, *, status: str) -> bool:
    pending = [item.value for item in pending_hitl_interrupts(state)]
    if not pending:
        # Removing the middleware can hide its pending interrupt from the graph.
        return status == "waiting_for_input" and not context.hitl_enabled
    # Plugins may also call interrupt() directly without using the middleware.
    for item in pending:
        if isinstance(item.get("policy_id"), str) and not context.can_resume_hitl_plan(item):
            return True
        if item.get("at") == "model_request" and not context.hitl_enabled:
            return True
    return False


def _session_hitl_history(snapshot, row, secrets=()):
    """Include completed siblings at a saved pause, never writes from an active run."""
    if row["status"] != "waiting_for_input" or not row.get("last_checkpoint_id"):
        return _public_hitl_history(snapshot.values, secrets)

    # Explicit checkpoint reads leave successful parallel writes on the tasks
    # until the whole step completes. Only project history, not partial tool output.
    history = dict(snapshot.values.get("hitl_history") or {})
    for task in snapshot.tasks:
        if task.error is not None or not isinstance(task.result, dict):
            continue
        records = task.result.get("hitl_history")
        if not isinstance(records, dict):
            continue
        # LangGraph groups multiple policies' writes to one channel under $writes.
        writes = records.get("$writes")
        if isinstance(writes, list):
            for update in writes:
                history.update(update)
        else:
            history.update(records)
    return _public_hitl_history({**snapshot.values, "hitl_history": history}, secrets)


def _tool_history_key(record):
    # Different policies can ask about the same tool invocation.
    return record["tool_call_id"], record["at"], record.get("policy", {}).get("id")


def _legacy_tool_message_id(identity, record, parents, claimed):
    """Resolve an old record without guessing between reused call IDs."""
    candidates = []
    key = _tool_history_key(record)
    for parent, result in parents.items():
        if (parent, key) in claimed:
            continue
        # With repeated IDs, an unanswered question has no result yet.
        if result is None and len(parents) > 1:
            continue
        if result is not None and record["at"] == "model_request":
            if result.name and result.name != "request_human_feedback":
                continue
            if isinstance(result.artifact, dict) and "hitl_interaction_id" in result.artifact:
                if result.artifact["hitl_interaction_id"] == identity:
                    return parent
                continue
        candidates.append(parent)
    return candidates[0] if len(candidates) == 1 else None


def _legacy_hitl_anchors(state, history):
    """Infer missing message IDs for display without modifying the checkpoint."""
    missing = {key: record for key, record in history.items() if not record.get("message_id")}
    if not missing:
        return {}
    calls = {}
    claimed = {
        (record["message_id"], _tool_history_key(record))
        for record in history.values()
        if record.get("message_id") and record.get("tool_call_id")
    }
    anchors = {}
    previous = last_ai = None

    def remember_feedback(message_id):
        # Records saved without an anchor may have feedback deferred past
        # several tool results, or still pending at the end of a turn.
        key = str(message_id).removeprefix("hitl_feedback_")
        stage = history.get(key, {}).get("at")
        anchors[key] = last_ai if stage == "after_model" else previous

    for message in state.get("messages", []):
        if isinstance(message, AIMessage):
            last_ai = message.id
            for call in message.tool_calls:
                calls.setdefault(call["id"], {})[message.id] = None
        elif isinstance(message, ToolMessage):
            parents = calls.get(message.tool_call_id, {})
            if last_ai in parents:
                parents[last_ai] = message
        if isinstance(message, HumanMessage) and message.additional_kwargs.get("hitl_feedback"):
            remember_feedback(message.id)
            continue
        previous = message.id
    for message_id in state.get("hitl_feedback") or {}:
        remember_feedback(message_id)
    for identity, record in missing.items():
        if call_id := record.get("tool_call_id"):
            anchors[identity] = _legacy_tool_message_id(
                identity, record, calls.get(call_id, {}), claimed
            )
    return anchors


def _public_hitl_history(state, secrets=()):
    """Only completed human exchanges, never handler context or model guidance."""
    history = state.get("hitl_history") or {}
    anchors = _legacy_hitl_anchors(state, history)
    items = []
    for identity, record in history.items():
        if record.get("source") != "external" or not record.get("question"):
            continue
        call_id = record.get("tool_call_id")
        message_id = record.get("message_id") or anchors.get(identity)
        if not message_id:
            continue
        # Reapply current rules to older records and preserve the original
        # masking for archived agents. Never rewrite IDs used to link messages.
        fields = record.get("redacted_fields", record)
        public = safe_interrupt_fields(
            {
                "question": fields["question"],
                "options": fields.get("options") or [],
                "answer": fields["answer"],
            },
            secrets,
        )
        items.append(
            {
                "id": identity,
                "messageId": message_id,
                **({"toolCallId": call_id} if call_id else {}),
                "at": record["at"],
                **public,
            }
        )
    return items


def _public_messages(state):
    """Project checkpoint messages for both AG-UI snapshots and session reloads."""
    history = state.get("hitl_history", {})
    visible = []
    for message in state.get("messages", []):
        identity = str(message.id or "")
        if isinstance(message, HumanMessage) and (
            message.additional_kwargs.get("hitl_feedback") is True
            or (
                identity.startswith("hitl_feedback_")
                and (
                    identity.removeprefix("hitl_feedback_") in history
                    or message.text.startswith("HITL 交互：")
                )
            )
        ):
            continue
        # Older checkpoints copied the full feedback into public status messages.
        if (
            isinstance(message, AIMessage)
            and identity.startswith("hitl_feedback_")
            and identity.endswith("_rejected")
        ):
            message = message.model_copy(update={"content": "本次执行已被拒绝。"})
        elif (
            isinstance(message, ToolMessage)
            and identity == f"hitl_skipped_{message.tool_call_id}"
            and message.content
            not in ("本次工具调用已被拒绝。", "本次工具调用已取消，请重新规划。")
        ):
            message = message.model_copy(update={"content": "本次工具调用已跳过。"})
        visible.append(message)
    return langchain_messages_to_agui(visible)


def _uses_persistent_task_context(runtime, selection=None):
    enabled = selection.get("plugins") if selection else None
    if enabled is None:
        enabled = runtime.settings.plugins.enabled
    if "de-agent" not in enabled:
        return False
    # The built-in manifest enables both options by default. A graph checkpoint
    # does not own DataTaskIR's current.json or its conversation-side effects.
    options = runtime.settings.plugins.config.get("de-agent", {}).get("data_task_ir", {})
    return not isinstance(options, dict) or (
        options.get("enabled", True) is True and options.get("multi_turn", True) is True
    )


async def _editable_turn(sessions, user_id, thread_id, messages):
    message_id, origin = await sessions.latest_turn_origin(user_id, thread_id)
    if origin and any(m.role == "user" and m.id == message_id for m in messages):
        return message_id, origin
    return None, None


async def load_session_checkpoint(agents, row, thread_id: str, *, refresh: bool):
    """Return the session row and the messages the next turn continues from.

    A saved checkpoint is that continuation. Without one, the latest graph state
    on this same thread is. Web and TUI both use this read, including while a
    turn is still running.
    """
    try:
        selection = json.loads(row["selection"]) if row.get("selection") else None
        options = {}
        if selection is not None:
            options["selection"] = selection
        if row.get("model_alias") is not None:
            options["model_alias"] = row["model_alias"]
        opened = await agents.get(thread_id, create=False, refresh=refresh, **options)
    except (ExtensionReloadError, ValueError, OSError, ImportError):
        saved = await saved_session_state(agents.checkpointer, thread_id, row)
        row.update(
            modelContext={},
            hitlHistory=_public_hitl_history(saved, agents.runtime.redaction_secrets),
            pendingInteractions=[],
            configurationNotice=_HISTORY_CONFIG_NOTICE,
        )
        if row["status"] in {"waiting", "waiting_for_input"}:
            row.update(status="interrupted", resumeError=_HITL_RESUME_ERROR)
        return row, _public_messages(saved)
    if opened is None:
        raise HTTPException(409, "Session binding is missing. Start a new conversation.")
    _, agent, run_runtime = opened
    state = await agent.graph.aget_state(
        {
            "configurable": continuation_configurable(thread_id, row),
        }
    )
    messages = _public_messages(state.values)
    row["contextUsage"] = state.values.get("_context_usage")
    row["hitlHistory"] = _session_hitl_history(state, row, agent.context.redaction_secrets)
    row["modelContext"] = _model_context(run_runtime, agents.model)
    row["canEdit"] = not _uses_persistent_task_context(run_runtime, selection) and not (
        state.metadata or {}
    ).get("dataagent_a2a_task_id")
    if _a2a_owns_interruption(state):
        row["pendingInteractions"] = []
    elif not run_runtime.settings.dataagent.entry and _has_incompatible_hitl(
        state, agent.context, status=row["status"]
    ):
        row.update(status="interrupted", pendingInteractions=[], resumeError=_HITL_RESUME_ERROR)
    else:
        row["pendingInteractions"] = pending_interactions(state)
    return row, messages


def session_detail(row: dict, messages: list, agents: SessionAgents | None) -> dict:
    """Session document both clients load. Messages are the AG-UI continuation."""
    deleted = agents is None
    context = (
        {}
        if agents is None
        else {
            **(
                row["modelContext"]
                if "modelContext" in row
                else _model_context(agents.runtime, agents.model)
            ),
            "contextUsage": row.get("contextUsage"),
        }
    )
    resume_error = row.get("resumeError")
    notice = None
    if deleted:
        notice = "实例已删除，会话仅供查看"
    elif resume_error:
        notice = resume_error["message"]
    elif row.get("configurationNotice"):
        notice = row["configurationNotice"]
    elif row["status"] in {"waiting", "waiting_for_input"}:
        notice = "This run is waiting for human input."
    elif row["status"] == "interrupted" and row.get("last_error_code") == "CANCELLED":
        notice = (
            "This run was interrupted. Partial results were kept; continue on this conversation."
        )
    elif row["status"] in {"interrupted", "error"}:
        notice = (
            "Previous run did not complete. Restored the saved checkpoint."
            if row["last_checkpoint_id"]
            else "No checkpoint was saved. Continue this conversation."
        )
    detail = {
        **public_session(row),
        **context,
        "messages": [message.model_dump(by_alias=True) for message in messages],
        "hitlHistory": row.get("hitlHistory", []),
        "pendingInteractions": [] if deleted else row.get("pendingInteractions", []),
        "agentDeleted": deleted,
        "lastRunId": row["last_run_id"],
        "notice": notice,
    }
    if resume_error:
        detail["resumeError"] = resume_error
    return detail


async def _acquire_run(
    agents,
    sessions,
    busy,
    user_id: str,
    thread_id: str,
    *,
    rejected_status: int,
    selection: dict | None = None,
    model_alias: str | None = None,
    resume: bool = False,
):
    """Reserve one session, then open or create its agent. Release the reservation on failure."""
    if (user_id, thread_id) in busy:
        raise HTTPException(409, "A run is already active for this session")
    busy.add((user_id, thread_id))
    try:
        await _reject_foreign_session(sessions, user_id, thread_id)
        if (
            not resume
            and agents.runtime.compiled_entry is not None
            and (model_alias is not None or selection is not None)
        ):
            raise ValueError(
                "The compiled Agent entry does not support changing the session model, plugins or Skills"
            )
        if resume:
            # The paused turn owns its selections. Read them under the same
            # reservation that protects the checkpoint and the subsequent run.
            choice = await sessions.choice(user_id, thread_id)
            model_alias = choice.get("model_alias")
            selection = json.loads(choice["selection"]) if choice.get("selection") else None
        options = {}
        if selection is not None:
            options["selection"] = selection
        if model_alias is not None:
            options["model_alias"] = model_alias
        opened = await agents.get(thread_id, create=True, **options)
    except ExtensionReloadError as error:
        busy.discard((user_id, thread_id))
        raise HTTPException(500, str(error)) from None
    except ValueError as error:
        busy.discard((user_id, thread_id))
        raise HTTPException(rejected_status, str(error)) from None
    except BaseException:
        busy.discard((user_id, thread_id))
        raise
    if opened is None:
        busy.discard((user_id, thread_id))
        raise HTTPException(409, "Session binding is missing. Start a new conversation.")
    return opened


async def _reject_foreign_session(sessions: Sessions, user_id: str, thread_id: str) -> None:
    owner = await sessions.owner(thread_id)
    if owner is not None and owner != user_id:
        raise HTTPException(
            409,
            f"Session {thread_id} does not belong to user {user_id}. "
            "Choose one of this user's sessions or start a new one.",
        )


async def _settle(turn: SessionTurn, graph) -> None:
    """Record a checkpoint during cleanup. The turn's own error stays in dataagent.api."""
    try:
        await turn.settle(graph)
    except Exception as error:
        logger.warning(
            "checkpoint was not recorded for thread=%s",
            turn.thread_id,
            extra={
                "threadId": turn.thread_id,
                "stage": "settle",
                "stack": diagnostic_traceback(error),
            },
        )


async def _persist_partial_text(graph, thread_id: str, partial_text: dict[str, list[str]]) -> None:
    """Keep streamed-but-uncommitted text visible after a cancel or a disconnect.

    Dedupe is by streaming message id. The AG-UI stream id is the raw LangChain
    message id, so a message whose superstep already committed is recognized by
    id and skipped — even when the client consumed only a prefix of it (a slow
    consumer lags behind the committed content). Persisted messages keep the
    stream id: the next run recognizes them as history instead of mistaking a
    repeat of their text for this run's committed output, and clients dedupe
    them against what they already streamed.
    """
    # Keep the raw delta join — the id dedupe below compares identities, so
    # trimming would only corrupt the persisted text. Strip only decides
    # whether a stream said anything at all.
    buffered = [
        (message_id, text)
        for message_id, deltas in partial_text.items()
        if (text := "".join(deltas)).strip()
    ]
    if not buffered:
        return
    try:
        state = await graph.aget_state({"configurable": {"thread_id": thread_id}})
        committed = {
            message.id
            for message in (state.values or {}).get("messages", [])
            if isinstance(message, AIMessage) and message.id
        }
        messages = [
            AIMessage(
                content=text,
                id=message_id or str(uuid4()),
                additional_kwargs={"dataagent_interrupted_partial": True},
            )
            for message_id, text in buffered
            if message_id not in committed
        ]
        if not messages:
            return
        await graph.aupdate_state(
            {"configurable": {"thread_id": thread_id}}, {"messages": messages}
        )
    except Exception as error:
        logger.warning(
            "partial stream text was not persisted for thread=%s",
            thread_id,
            extra={
                "threadId": thread_id,
                "stage": "settle",
                "stack": diagnostic_traceback(error),
            },
        )


def register_conversation_routes(
    app: FastAPI,
    user_id: str,
    *,
    instance_id: str | None = None,
    multi_agent: bool = False,
):
    """Register AG-UI routes on an existing app. The host owns process startup and lifespan."""
    if instance_id is not None:
        app.state.conversation_instance_id = instance_id
    busy: set[tuple[str, str]] = set()
    app.state.conversation_busy = busy
    app.state.active_runs = {}

    agent_header = Depends(require_agent_id if multi_agent else implicit_agent_id)

    async def session_row(thread_id, requested):
        if requested is not None:
            get_instances(app)
        row = await app.state.sessions.get(user_id, thread_id)
        if row is None or (requested is not None and row["agent_id"] != requested):
            raise HTTPException(404, "Session not found")
        return row

    title_slots = asyncio.Semaphore(4)

    @app.post("/api/v1/session-title")
    async def session_title(body: TitleInput, agent_id: str | None = agent_header):
        try:
            async with asyncio.timeout(12), title_slots, read_agents(app, agent_id) as agents:
                if agents is None:
                    raise HTTPException(409, "Agent is archived")
                title = await summarize_session_title(
                    agents.runtime, body.question, model=agents.model
                )
                if not title:
                    raise ValueError("Empty title")
                return success({"title": title})
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, "Title unavailable; retain the question excerpt") from None

    @app.get("/api/v1/sessions")
    async def list_sessions(
        limit: int = Query(default=50, ge=1, le=100),
        agent_id: str | None = agent_header,
    ):
        if agent_id is not None:
            await get_instances(app).record(agent_id, include_deleted=True)
        rows = await app.state.sessions.list(user_id, limit, agent_id=agent_id)
        return success({"sessions": [public_session(row) for row in rows]})

    @asynccontextmanager
    async def outputs_root(thread_id: str, requested):
        if not re.fullmatch(OPAQUE_ID_PATTERN, thread_id):
            raise HTTPException(400, "Invalid session id")
        if requested is not None:
            await session_row(thread_id, requested)
            async with read_agents(app, requested):
                output = await app.state.sessions.bound_output(user_id, thread_id, requested)
                if output is None:
                    raise HTTPException(409, "Session binding is missing")
                if not output.is_absolute() or output.resolve() != output:
                    raise HTTPException(409, "Session output path has changed")
                yield output
            return
        try:
            outputs = active_agents(app).runtime.paths.for_session(thread_id).outputs
        except ValueError:
            raise HTTPException(400, "Invalid session id") from None
        await session_row(thread_id, requested)
        yield outputs

    @app.get("/api/v1/sessions/{thread_id}/outputs")
    async def get_outputs(thread_id: str, agent_id: str | None = agent_header):
        async with outputs_root(thread_id, agent_id) as root:
            try:
                return success({"files": await asyncio.to_thread(list_outputs, root)})
            except OSError:
                raise HTTPException(500, "Unable to list session outputs") from None

    @app.get("/api/v1/sessions/{thread_id}/outputs/preview")
    async def get_output_preview(
        thread_id: str,
        path: str = Query(min_length=1),
        agent_id: str | None = agent_header,
    ):
        async with outputs_root(thread_id, agent_id) as root:
            try:
                return success(await asyncio.to_thread(preview_output, root, path))
            except OSError:
                raise HTTPException(500, "Unable to read output preview") from None

    @app.get("/api/v1/sessions/{thread_id}/outputs/download")
    async def get_output_download(
        thread_id: str,
        path: str = Query(min_length=1),
        agent_id: str | None = agent_header,
    ):
        async with outputs_root(thread_id, agent_id) as root:
            return serve_output(root, path, inline=False)

    @app.get("/api/v1/sessions/{thread_id}/outputs/content")
    async def get_output_content(
        thread_id: str,
        path: str = Query(min_length=1),
        agent_id: str | None = agent_header,
    ):
        async with outputs_root(thread_id, agent_id) as root:
            return serve_output(root, path, inline=True)

    @app.get("/api/v1/sessions/{thread_id}/outputs/content/{file_path:path}")
    async def get_output_content_by_path(
        thread_id: str,
        file_path: str,
        agent_id: str | None = agent_header,
    ):
        # Path-suffix twin of /outputs/content for iframe documents: relative
        # subresources (chart.png, ./style.css, ../a.js) resolve against the
        # document URL and land back on this route under the same session.
        # The session boundary (thread_id in the path) and the safety checks
        # (no "..", per-component symlink refusal, hidden internal dirs) stay
        # identical — output_file refuses anything that escapes the root.
        async with outputs_root(thread_id, agent_id) as root:
            return serve_output(root, file_path, inline=True)

    @app.get("/api/v1/sessions/{thread_id}")
    async def get_session(thread_id: str, agent_id: str | None = agent_header):
        row = await session_row(thread_id, agent_id)
        row.update(await app.state.sessions.choice(user_id, thread_id))
        async with read_agents(app, agent_id) as agents:
            if agents is None:
                archived = await archived_session_state(
                    get_instances(app).home, agent_id, thread_id, row
                )
                messages = _public_messages(archived)
                row["hitlHistory"] = _public_hitl_history(archived)
            else:
                refresh = (
                    row["status"] in {"waiting", "waiting_for_input", "interrupted", "error"}
                    and (user_id, thread_id) not in busy
                )
                row, messages = await load_session_checkpoint(
                    agents, row, thread_id, refresh=refresh
                )
            current = await app.state.sessions.get(user_id, thread_id)
            if current and current["last_run_id"] != row["last_run_id"]:
                raise HTTPException(409, "Session advanced while reading; reload its snapshot")
            detail = session_detail(row, messages, agents)
            detail["editableMessageId"] = None
            if (
                row.get("canEdit")
                and row["status"] not in {"running", "waiting", "waiting_for_input"}
                and (user_id, thread_id) not in busy
                and not detail.get("pendingInteractions")
                and not detail.get("resumeError")
            ):
                detail["editableMessageId"], _ = await _editable_turn(
                    app.state.sessions, user_id, thread_id, messages
                )
            return success(detail)

    @app.get("/api/v1/runs/{run_id}/events")
    async def replay(run_id: str, after: int = Query(0, ge=0), agent_id: str | None = agent_header):
        return await app.state.run_streams.response(run_id, user_id, agent_id, after)

    @app.get("/api/v1/runs/{run_id}")
    async def run_status(run_id: str, agent_id: str | None = agent_header):
        row = await app.state.run_streams.row(run_id, user_id, agent_id)
        if row is None:
            raise HTTPException(404, "Run not found")
        return success({"runId": run_id, "threadId": row["thread"], "status": row["status"]})

    register_trace_routes(app, user_id, agent_header=agent_header)

    @app.post("/api/v1/runs")
    async def stream(body: QueryInput, agent_id: str | None = agent_header):
        streams = app.state.run_streams

        async def admit():
            async with streams.admission(body.run_id):
                existing = await streams.row(body.run_id, user_id, agent_id)
                if existing:
                    if not body.background or existing["digest"] != streams.digest(body):
                        raise HTTPException(409, "Run ID already used with different input")
                    return await streams.response(body.run_id, user_id, agent_id)
                if body.background and await streams.sessions.was_submitted(body.run_id):
                    raise HTTPException(409, "Run ID already used by a foreground run")
                return await start_stream(body, agent_id)

        if not body.background:
            return await admit()

        # Admission owns the commit-to-producer handoff. A disconnected request
        # cannot leave a durable running row without its corresponding task.
        with anyio.CancelScope(shield=True):
            acceptance = asyncio.create_task(admit())
            try:
                return await asyncio.shield(acceptance)
            except asyncio.CancelledError:
                await asyncio.gather(acceptance, return_exceptions=True)
                raise

    async def start_stream(body, agent_id):
        thread_id = body.thread_id
        agents, handle = await _register_run(app, body.run_id, agent_id, thread_id)
        sessions = app.state.sessions
        try:
            if body.edit_message_id is not None and await sessions.get(user_id, thread_id) is None:
                raise HTTPException(409, "Session has no editable message")
            if agent_id is not None:
                row = await sessions.get(user_id, thread_id)
                # A failed first graph build can bind the thread before it is indexed.
                owner = row["agent_id"] if row else await sessions.binding_agent(user_id, thread_id)
                if owner is not None and agent_id != owner:
                    raise HTTPException(409, "Session belongs to another agent instance")
                if body.answers is not None and row is None:
                    raise HTTPException(409, "Session has no pending interaction")
            opened = await _acquire_run(
                agents,
                sessions,
                busy,
                user_id,
                thread_id,
                rejected_status=409,
                selection=body.extension_selection,
                model_alias=body.model_alias,
                resume=body.answers is not None,
            )
        except BaseException:
            _unregister_run(app, body.run_id, handle)
            raise
        _session, agent, run_runtime = opened
        graph = agent.graph
        secrets = agent.context.redaction_secrets
        config = {
            "configurable": {"thread_id": thread_id},
            "metadata": {
                "dataagent_root_run_id": body.run_id,
                "dataagent_context_usage": not run_runtime.settings.dataagent.entry,
            },
        }
        if agent_id is not None:
            config["metadata"]["dataagent_agent_id"] = agent_id
        # AG-UI otherwise supplies recursion_limit=25, overriding Deep Agents' bound
        # limit. Forward only this default: bound callbacks already propagate natively.
        if graph.config and "recursion_limit" in graph.config:
            config["recursion_limit"] = graph.config["recursion_limit"]
        turn = SessionTurn(
            sessions, user_id, thread_id, agent_id=handle.agent_id, defer_finish=body.background
        )
        try:
            row = await sessions.get(user_id, thread_id)
            if row:
                if row["last_run_id"] == body.run_id:
                    raise HTTPException(409, "Run replay is not supported; use a new runId")
                # Replay of the same message stays rejected. The checkpoint itself
                # comes from continuation_configurable.
                config["configurable"] = continuation_configurable(thread_id, row)
                state = await graph.aget_state({"configurable": config["configurable"]})
                if _a2a_owns_interruption(state):
                    raise HTTPException(409, "Answer the pending interaction through A2A")
                if not run_runtime.settings.dataagent.entry and _has_incompatible_hitl(
                    state, agent.context, status=row["status"]
                ):
                    raise ApiError(409, **_HITL_RESUME_ERROR)
                if body.answers is None:
                    message_id = body.messages[0].id
                    if (
                        any(
                            message.id == message_id for message in state.values.get("messages", [])
                        )
                        or await sessions.was_replaced(user_id, thread_id, message_id)
                        or (
                            body.edit_message_id is not None
                            and await sessions.turn_origin(user_id, thread_id, message_id)
                        )
                    ):
                        raise HTTPException(409, "Use a new message ID")
                if body.edit_message_id is not None:
                    if pending_interactions(state) or row["status"] == "waiting_for_input":
                        raise HTTPException(409, "Answer the pending interaction before editing")
                    saved_choice = await sessions.choice(user_id, thread_id)
                    old_selection = (
                        json.loads(saved_choice["selection"])
                        if saved_choice.get("selection")
                        else None
                    )
                    if _uses_persistent_task_context(run_runtime) or _uses_persistent_task_context(
                        agents.runtime, old_selection
                    ):
                        raise HTTPException(409, _TASK_CONTEXT_EDIT_NOTICE)
                    latest, origin = await _editable_turn(
                        sessions, user_id, thread_id, _public_messages(state.values)
                    )
                    if latest != body.edit_message_id or (state.metadata or {}).get(
                        "dataagent_a2a_task_id"
                    ):
                        raise HTTPException(409, "Only the latest user message can be edited")
                    config["configurable"]["checkpoint_id"] = origin
                    state = await graph.aget_state({"configurable": config["configurable"]})
                pending = pending_interactions(state)
                if body.answers is not None:
                    if body.resume_run_id is not None and row["last_run_id"] != body.resume_run_id:
                        raise HTTPException(409, "Interaction belongs to a different run")
                    if not set(body.answers).issubset({item["interruptId"] for item in pending}):
                        raise HTTPException(409, "Interaction is no longer pending")
                    if config["configurable"].get("checkpoint_id"):
                        head = await graph.aget_state({"configurable": {"thread_id": thread_id}})
                        if (
                            head.config["configurable"].get("checkpoint_id")
                            != config["configurable"]["checkpoint_id"]
                        ):
                            raise HTTPException(409, "The paused checkpoint is no longer current")
                        # An explicit checkpoint runs in replay mode and can rebuild the
                        # prompts. Resume the verified head with its saved task writes.
                        config["configurable"].pop("checkpoint_id")
                elif pending:
                    raise HTTPException(
                        409, "Answer the pending interaction before sending a new message"
                    )
            if body.edit_message_id is not None and not row:
                raise HTTPException(409, "Session has no editable message")
            if body.answers is not None and not row:
                raise HTTPException(409, "Session has no pending interaction")
            origin_id = config["configurable"].get("checkpoint_id")
            if body.answers is None and origin_id is None:
                # An explicit empty origin makes the first question editable too.
                origin = await graph.aupdate_state(
                    {"configurable": config["configurable"]}, {"messages": []}, as_node="__start__"
                )
                origin_id = origin["configurable"]["checkpoint_id"]
                config["configurable"]["checkpoint_id"] = origin_id
            async with sessions.transaction():
                await turn.start(
                    body.run_id,
                    "Human feedback" if body.answers is not None else _turn_text(body.messages),
                )
                if body.answers is None:
                    if body.edit_message_id is not None:
                        await sessions.mark_replaced(user_id, thread_id, body.edit_message_id)
                    await sessions.save_turn_origin(
                        user_id, thread_id, body.run_id, body.messages[0].id, origin_id
                    )
                    await sessions.save_choice(
                        user_id,
                        thread_id,
                        body.model_alias,
                        json.dumps(body.extension_selection)
                        if body.extension_selection is not None
                        else None,
                    )
                if body.background:
                    await app.state.run_streams.register(body, user_id, agent_id)
        except HTTPException:
            busy.discard((user_id, thread_id))
            _unregister_run(app, body.run_id, handle)
            raise
        except ValueError as error:
            busy.discard((user_id, thread_id))
            _unregister_run(app, body.run_id, handle)
            raise HTTPException(409, str(error)) from None
        except BaseException:
            busy.discard((user_id, thread_id))
            _unregister_run(app, body.run_id, handle)
            raise

        release_session = _release_turn(
            turn,
            busy,
            (user_id, thread_id),
            unregister=lambda: _unregister_run(app, body.run_id, handle),
        )

        # The stream task inherits this context; RequestLogging resets it in this request task.
        log_context.set(
            {
                **log_context.get(),
                **({"agentId": agent_id} if agent_id is not None else {}),
                "threadId": thread_id,
                "runId": body.run_id,
                "stage": "run",
            }
        )

        async def abort_commands():
            # Reap before publishing the terminal event, even for a slow SSE reader.
            await abort_sandbox_run(run_runtime, body.run_id, thread_id)

        async def events():
            encoder = EventEncoder()
            started = time.monotonic()
            adapter = agent.as_agui(
                name="dataagent",
                emit_raw_events=False,
                subagent_visibility="attributed",
            )
            adapter.config = config
            upstream = None
            partial_text: dict[str, list[str]] = {}
            open_text_ids: set[str] = set()
            # Terminal events are emitted only after the partial text and the
            # checkpoint are durable: clients close the stream (or cancel this
            # task) once they see a terminal, and work queued after the
            # terminal yield is not guaranteed to run. The terminal thus also
            # guarantees "state is settled" for the checkpoint pull the
            # clients do on CANCELLED. Set only after both awaits succeed — a
            # cancel landing mid-settle retries in the finally below.
            settled = False
            try:
                yield encoder.encode(RunStartedEvent(thread_id=thread_id, run_id=body.run_id))
                deadline = (
                    asyncio.get_running_loop().time()
                    + run_runtime.settings.server.run_timeout_seconds
                )
                if body.answers is not None:
                    from ag_ui.core import ResumeEntry

                    body_input = body.model_copy(
                        update={
                            "resume": [
                                ResumeEntry(interrupt_id=key, status="resolved", payload=answer)
                                for key, answer in body.answers.items()
                            ]
                        }
                    )
                else:
                    body_input = body
                upstream = adapter.run(body_input)
                terminal = None
                async for event in _iter_until_cancelled(upstream, handle, deadline):
                    if event is None:
                        continue
                    if event.type in (EventType.RUN_FINISHED, EventType.RUN_ERROR):
                        if terminal is not None:
                            raise _StreamProtocolError(
                                "Upstream emitted more than one terminal event"
                            )
                        terminal = event
                        continue
                    if terminal is not None:
                        raise _StreamProtocolError(
                            "Upstream emitted events after its terminal event"
                        )
                    # Emit one authoritative final snapshot below. An adapter configured
                    # with an older recovery checkpoint may otherwise snapshot that old state.
                    if event.type in (
                        EventType.RUN_STARTED,
                        EventType.MESSAGES_SNAPSHOT,
                        EventType.STATE_SNAPSHOT,
                    ):
                        continue
                    # Keep AG-UI's native lifecycle/step identities. Child text,
                    # tools and state stay out of the parent conversation stream.
                    if getattr(event, "subagent_run_id", None) and event.type not in (
                        EventType.SUBAGENT_STARTED,
                        EventType.SUBAGENT_FINISHED,
                        EventType.SUBAGENT_ERROR,
                        EventType.STEP_STARTED,
                        EventType.STEP_FINISHED,
                    ):
                        continue
                    if event.type == EventType.SUBAGENT_ERROR:
                        event.message = safe_error(RuntimeError(event.message), secrets)["message"]
                        if event.code:
                            event.code = safe_error(RuntimeError(event.code), secrets)["message"]
                    if isinstance(event, TextMessageStartEvent):
                        open_text_ids.add(event.message_id)
                        partial_text[event.message_id] = []
                    elif isinstance(event, TextMessageContentEvent):
                        if event.message_id in open_text_ids:
                            partial_text[event.message_id].append(event.delta)
                    elif isinstance(event, TextMessageEndEvent):
                        open_text_ids.discard(event.message_id)
                    yield encoder.encode(event)
                if terminal is None:
                    raise _StreamProtocolError(
                        "INCOMPLETE_STREAM: upstream ended without a terminal event"
                    )
                if terminal.type == EventType.RUN_ERROR:
                    turn.status = "error"
                    await abort_commands()
                    public = _public_run_error(terminal, secrets)
                    turn.error_code = public.code
                    logger.error(
                        "RUN_ERROR run=%s thread=%s stage=agent_stream code=%s message=%s",
                        body.run_id,
                        thread_id,
                        public.code,
                        public.message,
                        extra={"code": public.code, "stage": "agent_stream"},
                    )
                    await _persist_partial_text(graph, thread_id, partial_text)
                    await _settle(turn, graph)
                    settled = True
                    yield encoder.encode(public)
                    return
                latest = await turn.settle(graph, complete=True)
                settled = True
                handle.finished = True
                pending = pending_interactions(latest)
                yield encoder.encode(CustomEvent(name="human_feedback", value=pending))
                yield encoder.encode(
                    CustomEvent(
                        name="hitl_history", value=_public_hitl_history(latest.values, secrets)
                    )
                )
                yield encoder.encode(
                    MessagesSnapshotEvent(
                        messages=_public_messages(latest.values),
                    )
                )
                yield encoder.encode(
                    RunFinishedEvent(
                        thread_id=thread_id,
                        run_id=body.run_id,
                        metadata={
                            "durationMs": round((time.monotonic() - started) * 1000),
                            "status": turn.status,
                        },
                    )
                )
            except _RunCancelled:
                # The session stays "interrupted"; tell the client this was a
                # requested stop — after the interrupt results are durable, so
                # a client reading this terminal can pull the final checkpoint
                # immediately (and one that closes the stream here still gets
                # the persist, which used to be cancelled alongside this task).
                turn.error_code = "CANCELLED"
                await abort_commands()
                await _persist_partial_text(graph, thread_id, partial_text)
                await _settle(turn, graph)
                settled = True
                yield encoder.encode(RunErrorEvent(code="CANCELLED", message="Run was cancelled."))
            except (asyncio.CancelledError, GeneratorExit):
                await abort_commands()
                raise
            except Exception as error:
                turn.status = "error"
                await abort_commands()
                details = safe_error(error, secrets)
                turn.error_code = details["code"]
                logger.error(
                    "RUN_ERROR run=%s thread=%s stage=agent_stream code=%s error=%s message=%s",
                    body.run_id,
                    thread_id,
                    details["code"],
                    type(error).__name__,
                    details["message"],
                    extra={
                        "code": details["code"],
                        "stage": "agent_stream",
                        "stack": diagnostic_traceback(error, secrets),
                    },
                )
                await _persist_partial_text(graph, thread_id, partial_text)
                await _settle(turn, graph)
                settled = True
                yield encoder.encode(RunErrorEvent(**details))
            finally:
                handle.finished = True
                with anyio.CancelScope(shield=True):
                    if upstream is not None:
                        await upstream.aclose()
                    # Unsettled interruptions (disconnect before any terminal)
                    # persist here; the idempotent id dedupe makes a retry after
                    # a mid-settle cancel safe.
                    if not settled and turn.status in {"interrupted", "error"}:
                        # A client that closes the stream right after the 204
                        # cancels this task before the _RunCancelled branch
                        # could label the turn: the cancel event stays set, so
                        # recover the requested-stop marker here. A plain
                        # disconnect leaves the event unset and unlabeled.
                        if turn.status == "interrupted" and handle.event.is_set():
                            turn.error_code = turn.error_code or "CANCELLED"
                        await _persist_partial_text(graph, thread_id, partial_text)
                        await _settle(turn, graph)

        if body.background:
            try:
                await app.state.run_streams.start(
                    body, user_id, agent_id, events(), release_session, registered=True, turn=turn
                )
            except BaseException:
                await release_session()
                raise
            return await app.state.run_streams.response(body.run_id, user_id, agent_id)
        return DisconnectAwareResponse(
            events(),
            background=BackgroundTask(release_session),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )


def create_app(
    runtime: PreparedRuntime | None,
    *,
    instance_id: str | None = None,
    model=None,
    home_locked: bool = False,
):
    """Create the product backend. Web and TUI share this process."""
    from dataagent.server.a2a.server import register_a2a_routes
    from dataagent.server.extensions import register_extension_routes

    identity = instance_id or str(uuid4())
    user_id = runtime.paths.user_id if runtime is not None else "default"

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.conversation_runtime = runtime
        app.state.conversation_instance_id = identity
        if runtime is None:
            yield
            return
        with home_lock(runtime.paths.home, already_locked=home_locked):
            started = False
            try:
                async with conversation_lifespan(app, runtime, model=model):
                    started = True
                    yield
            except Exception as exc:
                if started or isinstance(exc, _SandboxStartupError):
                    raise
                logger.warning(
                    "Conversation engine failed during startup: %s",
                    exc,
                    extra={"stage": "start", "stack": diagnostic_traceback(exc)},
                )
                app.state.agents = None
                app.state.sessions = None
                app.state.checkpointer = None
                yield

    app = FastAPI(title="DataAgent API", version="0.3.0", lifespan=lifespan)
    app.state.conversation_runtime = runtime
    app.state.conversation_instance_id = identity
    app.add_middleware(ConversationReadyGuard)
    if runtime is not None and runtime.a2a_auth_token:
        from dataagent.server.a2a.server import BearerGuard

        app.add_middleware(
            BearerGuard,
            token=runtime.a2a_auth_token,
            paths=frozenset({JSONRPC_PATH}),
        )
    from dataagent.server.a2a.request_context import A2AAuditMiddleware

    app.add_middleware(
        A2AAuditMiddleware,
        instance_id=identity,
        user_id=user_id,
        secrets=runtime.redaction_secrets if runtime else (),
    )
    app.add_middleware(RequestLogging)

    register_error_handlers(app)
    register_product_routes(app)
    register_extension_routes(app)
    if runtime is not None:
        register_conversation_routes(app, user_id, instance_id=identity)
    register_a2a_routes(app, runtime)
    return app


def create_runtime_app(
    *,
    host_home: Path,
    user_id: str = "default",
    env_file: Path | None = None,
    instance_id: str | None = None,
    model=None,
    home_locked: bool = False,
) -> FastAPI:
    """Create the REST host for independently registered agent instances."""
    from dataagent.server.extensions import register_extension_routes

    identity = instance_id or str(uuid4())
    host_home = host_home.resolve()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with instance_lifespan(
            app, host_home, user_id, env_file, model, home_locked=home_locked
        ):
            app.state.run_streams = await RunStreams(app.state.sessions).open()
            try:
                yield
            finally:
                await app.state.run_streams.close()

    app = FastAPI(title="DataAgent Runtime API", version="0.3.0", lifespan=lifespan)
    app.state.local_user_id = user_id
    app.add_middleware(RequestLogging)
    register_error_handlers(app)
    register_product_routes(app, multi_agent=True)
    register_extension_routes(app, multi_agent=True)
    register_instance_routes(app)
    from dataagent.server.authoring import router as authoring_router

    app.include_router(authoring_router)
    register_conversation_routes(app, user_id, instance_id=identity, multi_agent=True)
    return app
