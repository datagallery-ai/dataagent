"""Agent resources and bounded per-session handles shared by the HTTP hosts."""

import asyncio
import logging
from collections import OrderedDict
from contextlib import AsyncExitStack, asynccontextmanager

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from dataagent import (
    PreparedRuntime,
    SemanticServiceClient,
    create_agent,
    load_mcp_tools,
    safe_error,
)
from dataagent.host import (
    InstanceConfigError,
    check_agent_configuration,
    diagnostic_traceback,
    extension_revision,
    refresh_extensions,
    register_log_secrets,
)


@asynccontextmanager
async def open_session_agents(
    runtime: PreparedRuntime, *, model=None, for_registration: bool = False
):
    """Open one Agent's dependencies, checkpointer and session graph cache."""
    if for_registration:
        register_log_secrets(runtime.redaction_secrets)
    async with AsyncExitStack() as resources:
        try:
            semantic_client = (
                SemanticServiceClient.from_settings(runtime.settings.semantic)
                if runtime.settings.semantic is not None
                else None
            )
            if semantic_client is not None:
                resources.push_async_callback(asyncio.to_thread, semantic_client.close)
            mcp_tools = await load_mcp_tools(runtime)
            if for_registration:
                await asyncio.to_thread(
                    check_agent_configuration,
                    runtime,
                    semantic_client=semantic_client,
                    mcp_tools=mcp_tools,
                )
        except InstanceConfigError:
            raise
        except Exception:
            if not for_registration:
                raise
            # A plugin or transport exception could contain submitted credentials.
            raise InstanceConfigError(
                "Could not prepare the declared instance dependencies or tools"
            ) from None
        if for_registration:
            await asyncio.to_thread(runtime.paths.prepare_state_dir)
        saver = await resources.enter_async_context(
            AsyncSqliteSaver.from_conn_string(str(runtime.paths.checkpoint_db))
        )
        await saver.setup()
        if for_registration:
            # A deleted instance keeps its committed checkpoints in one unchanged file.
            async with saver.conn.execute("PRAGMA journal_mode=DELETE") as cursor:
                await cursor.fetchone()
        agents = SessionAgents(
            runtime,
            checkpointer=saver,
            model=model,
            mcp_tools=mcp_tools,
            semantic_client=semantic_client,
        )
        resources.callback(agents.cache.clear)
        yield agents


class ExtensionReloadError(RuntimeError):
    """Changed extensions failed to load. A server fault, not a client conflict."""


class SessionAgents:
    """Only preparation is serialized; active streams keep their own graph reference."""

    def __init__(
        self, runtime, *, checkpointer, model, mcp_tools, max_cached=32, semantic_client=None
    ):
        self.runtime = runtime
        self.checkpointer = checkpointer
        self.model = model
        self.mcp_tools = mcp_tools
        self.revision = extension_revision(runtime)
        self.max_cached = max_cached
        self.cache = OrderedDict()
        self.lock = asyncio.Lock()
        self.semantic_client = semantic_client

    async def get(self, thread_id: str, *, create: bool):
        """Prepare a session handle while retaining the host's shared semantic client."""
        async with self.lock:
            candidate = self.runtime
            tools = self.mcp_tools
            changed = create and extension_revision(candidate) != self.revision
            try:
                if changed:
                    candidate = refresh_extensions(candidate)
                    register_log_secrets(candidate.redaction_secrets)
                revision = extension_revision(candidate) if changed else self.revision
                opened = await asyncio.to_thread(
                    candidate.paths.open_session, thread_id, create=create
                )
                if opened is None:
                    return None
                session, workspaces = opened
                key = (thread_id, workspaces)
                if not changed and key in self.cache:
                    self.cache.move_to_end(key)
                    return session, self.cache[key], self.runtime
                if (
                    changed
                    and candidate.extensions.mcp_servers != self.runtime.extensions.mcp_servers
                ):
                    tools = await load_mcp_tools(candidate)
                # Keep synchronous file/database reads and plugin factories off
                # the event loop; this session's binding has already been registered.
                agent = await asyncio.to_thread(
                    create_agent,
                    candidate,
                    checkpointer=self.checkpointer,
                    model=self.model,
                    session=session,
                    input_workspaces=workspaces,
                    mcp_tools=tools,
                    extension_revision=revision,
                    semantic_client=self.semantic_client,
                )
                register_log_secrets(agent.context.redaction_secrets)
                if changed and extension_revision(candidate) != revision:
                    raise ExtensionReloadError(
                        "Extensions changed during loading; retry after installation finishes"
                    )
            except Exception as error:
                if not changed:
                    raise
                logging.getLogger("dataagent.api").error(
                    "Extension reload failed",
                    extra={
                        "threadId": thread_id,
                        "stage": "reload",
                        "stack": diagnostic_traceback(error),
                    },
                )
                message = safe_error(
                    error, (*self.runtime.redaction_secrets, *candidate.redaction_secrets)
                )["message"]
                raise ExtensionReloadError(f"Extension reload failed: {message}") from None
            if changed:
                self.cache.clear()
                self.runtime, self.mcp_tools, self.revision = candidate, tools, revision
            self.cache[key] = agent
            while len(self.cache) > self.max_cached:
                self.cache.popitem(last=False)
            return session, agent, candidate
