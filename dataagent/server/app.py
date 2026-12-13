"""Local AG-UI endpoint with explicit terminal and recovery semantics."""

import asyncio
import logging
import re
import time
from contextlib import AsyncExitStack, asynccontextmanager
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
)
from ag_ui.encoder import EventEncoder
from ag_ui_langgraph.utils import langchain_messages_to_agui
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import StreamingResponse
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from pydantic import ConfigDict, model_validator
from starlette.background import BackgroundTask
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from dataagent import PreparedRuntime, SemanticServiceClient, load_mcp_tools, safe_error
from dataagent.host import (
    ERROR_CODES,
    OPAQUE_ID_PATTERN,
    diagnostic_traceback,
    log_context,
    model_context_limits,
)
from dataagent.server.a2a.agent_card import JSONRPC_PATH
from dataagent.server.a2a.request_context import route_path
from dataagent.server.agents import ExtensionReloadError, SessionAgents
from dataagent.server.envelopes import register_error_handlers, success
from dataagent.server.outputs import list_outputs, preview_output
from dataagent.server.product import ConversationReadyGuard, register_product_routes
from dataagent.server.sessions import (
    Sessions,
    SessionTurn,
    continuation_configurable,
    pending_interactions,
    public_session,
    workspace_lock,
)

logger = logging.getLogger("dataagent.api")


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


class QueryInput(RunAgentInput):
    answers: dict[str, str] | None = None
    model_config = ConfigDict(extra="forbid", populate_by_name=True, hide_input_in_errors=True)

    @model_validator(mode="after")
    def minimal_query(self):
        if any(
            not re.fullmatch(OPAQUE_ID_PATTERN, value) for value in (self.thread_id, self.run_id)
        ):
            raise ValueError("threadId and runId must be safe opaque IDs of at most 128 characters")
        if self.answers is not None:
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
        "model": getattr(model, "model_name", None) or runtime.model_name,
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


@asynccontextmanager
async def conversation_lifespan(app, runtime: PreparedRuntime, *, model=None):
    """Open the session index, checkpointer and agent cache. Close them when the host exits."""
    with workspace_lock(runtime.paths.state_dir):
        async with AsyncExitStack() as resources:
            semantic_client = (
                SemanticServiceClient.from_settings(runtime.settings.semantic)
                if runtime.settings.semantic is not None
                else None
            )
            if semantic_client is not None:
                resources.push_async_callback(asyncio.to_thread, semantic_client.close)
            mcp_tools = await load_mcp_tools(runtime)
            async with (
                Sessions(runtime.paths.sessions_db) as sessions,
                AsyncSqliteSaver.from_conn_string(
                    str(runtime.paths.state_dir / "checkpoints.sqlite")
                ) as saver,
            ):
                await saver.setup()
                app.state.sessions = sessions
                app.state.checkpointer = saver
                app.state.agents = SessionAgents(
                    runtime,
                    checkpointer=saver,
                    model=model,
                    mcp_tools=mcp_tools,
                    semantic_client=semantic_client,
                )
                try:
                    yield
                finally:
                    app.state.agents.cache.clear()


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
    def __init__(self) -> None:
        self.event = asyncio.Event()


_STREAM_END = object()


def _register_run(app, run_id: str) -> _ActiveRun:
    handle = _ActiveRun()
    app.state.active_runs[run_id] = handle
    return handle


def _unregister_run(app, run_id: str, handle: _ActiveRun) -> None:
    runs = getattr(app.state, "active_runs", None)
    if isinstance(runs, dict) and runs.get(run_id) is handle:
        del runs[run_id]


def cancel_active_run(app, run_id: str) -> bool:
    """Stop one live turn. Missing and already finished runs are not success."""
    runs = getattr(app.state, "active_runs", None)
    if not isinstance(runs, dict):
        return False
    handle = runs.get(run_id)
    if handle is None:
        return False
    handle.event.set()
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


async def _iter_until_cancelled(upstream, handle: _ActiveRun):
    iterator = upstream.__aiter__()
    while True:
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


async def load_session_checkpoint(app, user_id: str, thread_id: str):
    """Return the session row and the messages the next turn continues from.

    A saved checkpoint is that continuation. Without one, the latest graph state
    on this same thread is. Web and TUI both use this read, including while a
    turn is still running.
    """
    row = await app.state.sessions.get(user_id, thread_id)
    if row is None:
        raise HTTPException(404, "Session not found")
    try:
        opened = await app.state.agents.get(thread_id, create=False)
    except ValueError as error:
        raise HTTPException(409, str(error)) from None
    if opened is None:
        raise HTTPException(409, "Session binding is missing. Start a new conversation.")
    _, agent, _ = opened
    state = await agent.graph.aget_state(
        {
            "configurable": continuation_configurable(thread_id, row),
        }
    )
    messages = [
        message.model_dump(by_alias=True)
        for message in langchain_messages_to_agui(state.values.get("messages", []))
    ]
    row["contextUsage"] = state.values.get("_context_usage")
    row["pendingInteractions"] = (
        [] if _a2a_owns_interruption(state) else pending_interactions(state)
    )
    return row, messages


def session_detail(row: dict, messages: list, agents: SessionAgents) -> dict:
    """Session document both clients load. Messages are the AG-UI continuation."""
    incomplete = row["status"] in {"interrupted", "error"}
    return {
        **public_session(row),
        **_model_context(agents.runtime, agents.model),
        "messages": messages,
        "pendingInteractions": row.get("pendingInteractions", []),
        "contextUsage": row.get("contextUsage"),
        "notice": (
            "This run is waiting for human input."
            if row["status"] == "waiting"
            else None
            if not incomplete
            else "Previous run did not complete. Restored the saved checkpoint."
            if row["last_checkpoint_id"]
            else "No checkpoint was saved. Continue this conversation."
        ),
    }


async def _acquire_run(app, sessions, busy, user_id: str, thread_id: str, *, rejected_status: int):
    """Reserve one session, then open or create its agent. Release the reservation on failure."""
    if (user_id, thread_id) in busy:
        raise HTTPException(409, "A run is already active for this session")
    busy.add((user_id, thread_id))
    try:
        await _reject_foreign_session(sessions, user_id, thread_id)
        opened = await app.state.agents.get(thread_id, create=True)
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


def register_conversation_routes(
    app: FastAPI,
    runtime: PreparedRuntime,
    *,
    instance_id: str | None = None,
):
    """Register AG-UI routes on an existing app. The host owns process startup and lifespan."""
    if instance_id is not None:
        app.state.conversation_instance_id = instance_id
    busy: set[tuple[str, str]] = set()
    app.state.conversation_busy = busy
    app.state.active_runs = {}

    def local_user_id() -> str:
        return runtime.paths.user_id

    @app.get("/api/v1/sessions")
    async def list_sessions(limit: int = Query(default=50, ge=1, le=100)):
        user_id = local_user_id()
        return success(
            {
                "sessions": [
                    public_session(row) for row in await app.state.sessions.list(user_id, limit)
                ]
            }
        )

    async def outputs_root(thread_id: str):
        user_id = local_user_id()
        try:
            session = runtime.paths.for_session(thread_id)
        except ValueError:
            raise HTTPException(400, "Invalid session id") from None
        if await app.state.sessions.get(user_id, thread_id) is None:
            raise HTTPException(404, "Session not found")
        return session.outputs

    @app.get("/api/v1/sessions/{thread_id}/outputs")
    async def get_outputs(thread_id: str):
        root = await outputs_root(thread_id)
        try:
            return success({"files": await asyncio.to_thread(list_outputs, root)})
        except OSError:
            raise HTTPException(500, "Unable to list session outputs") from None

    @app.get("/api/v1/sessions/{thread_id}/outputs/preview")
    async def get_output_preview(thread_id: str, path: str = Query(min_length=1)):
        root = await outputs_root(thread_id)
        try:
            return success(await asyncio.to_thread(preview_output, root, path))
        except OSError:
            raise HTTPException(500, "Unable to read output preview") from None

    @app.get("/api/v1/sessions/{thread_id}")
    async def get_session(thread_id: str):
        user_id = local_user_id()
        row, messages = await load_session_checkpoint(app, user_id, thread_id)
        return success(session_detail(row, messages, app.state.agents))

    @app.post("/api/v1/runs")
    async def stream(body: QueryInput):
        user_id = local_user_id()
        thread_id = body.thread_id
        sessions = app.state.sessions
        # Cancel addresses runs by runId alone, so an active runId must stay unique.
        if body.run_id in app.state.active_runs:
            raise HTTPException(409, "A run with this runId is already active")
        # Reserve the runId before the first await so concurrent duplicates also get 409.
        handle = _register_run(app, body.run_id)
        try:
            opened = await _acquire_run(
                app,
                sessions,
                busy,
                user_id,
                thread_id,
                rejected_status=409,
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
        # AG-UI otherwise supplies recursion_limit=25, overriding Deep Agents' bound
        # limit. Forward only this default: bound callbacks already propagate natively.
        if graph.config and "recursion_limit" in graph.config:
            config["recursion_limit"] = graph.config["recursion_limit"]
        turn = SessionTurn(sessions, user_id, thread_id)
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
                pending = pending_interactions(state)
                if body.answers is not None:
                    if not set(body.answers).issubset({item["interruptId"] for item in pending}):
                        raise HTTPException(409, "Interaction is no longer pending")
                elif pending:
                    raise HTTPException(
                        409, "Answer the pending interaction before sending a new message"
                    )
                if body.answers is None and any(
                    message.id == body.messages[0].id
                    for message in state.values.get("messages", [])
                ):
                    raise HTTPException(409, "Message replay or editing is not supported")
            if body.answers is not None and not row:
                raise HTTPException(409, "Session has no pending interaction")
            await turn.start(
                body.run_id,
                "Human feedback" if body.answers is not None else _turn_text(body.messages),
            )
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
            {**log_context.get(), "threadId": thread_id, "runId": body.run_id, "stage": "run"}
        )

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
            try:
                yield encoder.encode(RunStartedEvent(thread_id=thread_id, run_id=body.run_id))
                async with asyncio.timeout(run_runtime.settings.server.run_timeout_seconds):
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
                    async for event in _iter_until_cancelled(upstream, handle):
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
                            event.message = safe_error(RuntimeError(event.message), secrets)[
                                "message"
                            ]
                            if event.code:
                                event.code = safe_error(RuntimeError(event.code), secrets)[
                                    "message"
                                ]
                        yield encoder.encode(event)
                    if terminal is None:
                        raise _StreamProtocolError(
                            "INCOMPLETE_STREAM: upstream ended without a terminal event"
                        )
                    if terminal.type == EventType.RUN_ERROR:
                        turn.status = "error"
                        public = _public_run_error(terminal, secrets)
                        logger.error(
                            "RUN_ERROR run=%s thread=%s stage=agent_stream code=%s message=%s",
                            body.run_id,
                            thread_id,
                            public.code,
                            public.message,
                            extra={"code": public.code, "stage": "agent_stream"},
                        )
                        yield encoder.encode(public)
                        return
                    latest = await turn.settle(graph, complete=True)
                    pending = pending_interactions(latest)
                    yield encoder.encode(CustomEvent(name="human_feedback", value=pending))
                    yield encoder.encode(
                        MessagesSnapshotEvent(
                            messages=langchain_messages_to_agui(latest.values.get("messages", [])),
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
                # The session stays "interrupted"; tell the client this was a requested stop.
                yield encoder.encode(RunErrorEvent(code="CANCELLED", message="Run was cancelled."))
            except (asyncio.CancelledError, GeneratorExit):
                raise
            except Exception as error:
                turn.status = "error"
                details = safe_error(error, secrets)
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
                yield encoder.encode(RunErrorEvent(**details))
            finally:
                _unregister_run(app, body.run_id, handle)
                with anyio.CancelScope(shield=True):
                    if upstream is not None:
                        await upstream.aclose()
                    if turn.status in {"interrupted", "error"}:
                        await _settle(turn, graph)

        return DisconnectAwareResponse(
            events(),
            background=BackgroundTask(release_session),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )


def create_app(runtime: PreparedRuntime | None, *, instance_id: str | None = None, model=None):
    """Create the product backend. Web and TUI share this process."""
    from dataagent.server.a2a.server import register_a2a_routes

    identity = instance_id or str(uuid4())

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.conversation_runtime = runtime
        app.state.conversation_instance_id = identity
        if runtime is None:
            yield
            return
        started = False
        try:
            async with conversation_lifespan(app, runtime, model=model):
                started = True
                yield
        except Exception as exc:
            if started:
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
        user_id=runtime.paths.user_id if runtime else "default",
        secrets=runtime.redaction_secrets if runtime else (),
    )
    app.add_middleware(RequestLogging)

    register_error_handlers(app)
    register_product_routes(app)
    if runtime is not None:
        register_conversation_routes(app, runtime, instance_id=identity)
    register_a2a_routes(app, runtime)
    return app
