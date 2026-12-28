"""Agent resources and bounded per-session handles shared by the HTTP hosts."""

import asyncio
import hashlib
import json
import logging
from collections import OrderedDict
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace

import anyio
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
    select_session_model,
    select_session_plugins,
    skill_sources_for_selection,
    stop_run_commands,
)


async def abort_sandbox_run(runtime: PreparedRuntime, run_id: str, thread_id: str) -> None:
    """A cancelled coroutine does not stop a command running on a worker thread."""
    if runtime.settings.dataagent.sandbox.enabled:
        with anyio.CancelScope(shield=True):
            await anyio.to_thread.run_sync(lambda: stop_run_commands(run_id, thread_id, wait=True))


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


def _selected_skill_sources(runtime, wanted: set[str]) -> tuple[tuple[str, str], ...]:
    """Resolve selected Skill names to their containing single-skill source directories."""
    return skill_sources_for_selection(runtime, wanted)


def _apply_extension_selection(runtime, selection: dict, revision: str):
    """Scope one session's enabled plugins and loose Skills without changing the host."""
    plugins = selection.get("plugins")
    skills = selection.get("skills")
    if plugins is None and skills is None:
        return runtime
    sources = (
        _selected_skill_sources(runtime, set(skills))
        if skills is not None
        else runtime.extensions.skill_sources
    )
    candidate = runtime
    if plugins is not None:
        # The entry is the Agent itself. Only its optional extensions can be deselected.
        if runtime.plugin_entry is not None:
            plugins = [runtime.plugin_entry.manifest.id, *plugins]
        candidate = select_session_plugins(runtime, plugins)
    if candidate is runtime and tuple(sources) == runtime.extensions.skill_sources:
        return runtime
    return replace(
        candidate,
        extensions=replace(candidate.extensions, skill_sources=sources),
        refresh_registered=lambda: runtime,
    )


def _selection_key(selection: dict | None) -> tuple:
    """Normalize a session's extension selection for graph cache isolation."""
    if selection is None:
        return (None, None)
    plugins = selection.get("plugins")
    skills = selection.get("skills")
    return (
        None if plugins is None else tuple(dict.fromkeys(plugins)),
        None if skills is None else tuple(dict.fromkeys(skills)),
    )


def _selection_revision(host_revision: str, selection_key: tuple) -> str:
    """Fingerprint host extensions plus one session selection for Skill metadata."""
    if selection_key == (None, None):
        return host_revision
    payload = json.dumps(selection_key, ensure_ascii=False)
    return hashlib.sha256(f"{host_revision}\0{payload}".encode()).hexdigest()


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

    def _reload_error(self, thread_id: str, error: Exception, candidate) -> ExtensionReloadError:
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
        return ExtensionReloadError(f"Extension reload failed: {message}")

    async def get(
        self,
        thread_id: str,
        *,
        create: bool,
        selection: dict | None = None,
        refresh: bool = False,
        model_alias: str | None = None,
    ):
        """Prepare a session handle while retaining the host's shared semantic client."""
        async with self.lock:
            selection_key = _selection_key(selection)
            host_revision = extension_revision(self.runtime)
            host_changed = (create or refresh) and host_revision != self.revision
            baseline = self.runtime
            tools = self.mcp_tools
            if host_changed:
                try:
                    baseline = refresh_extensions(self.runtime)
                    register_log_secrets(baseline.redaction_secrets)
                    host_revision = extension_revision(baseline)
                except Exception as error:
                    raise self._reload_error(thread_id, error, self.runtime) from None
            # A session selection never changes the host baseline and its errors
            # are client validation failures, not extension reload failures.
            candidate = (
                await asyncio.to_thread(
                    _apply_extension_selection, baseline, selection, host_revision
                )
                if selection is not None
                else baseline
            )
            candidate = select_session_model(candidate, model_alias)
            selected_revision = host_revision
            if candidate.plugins != baseline.plugins:
                register_log_secrets(candidate.redaction_secrets)
                selected_revision = await asyncio.to_thread(extension_revision, candidate)
            revision = _selection_revision(selected_revision, selection_key)
            opened_session = None
            try:
                opened = await asyncio.to_thread(
                    candidate.paths.open_session, thread_id, create=create
                )
                if opened is None:
                    return None
                session, workspaces = opened
                opened_session = (session, workspaces)
                key = (thread_id, workspaces, selection_key, model_alias, revision)
                if not host_changed and key in self.cache:
                    self.cache.move_to_end(key)
                    return session, self.cache[key], candidate
                if (
                    host_changed
                    and baseline.extensions.mcp_servers != self.runtime.extensions.mcp_servers
                ):
                    tools = await load_mcp_tools(baseline)
                session_tools = tools
                if candidate.extensions.mcp_servers != baseline.extensions.mcp_servers:
                    session_tools = await load_mcp_tools(candidate)
                # Keep synchronous file/database reads and plugin factories off
                # the event loop; this session's binding has already been registered.
                agent = await asyncio.to_thread(
                    create_agent,
                    candidate,
                    checkpointer=self.checkpointer,
                    model=self.model,
                    session=session,
                    input_workspaces=workspaces,
                    mcp_tools=session_tools,
                    extension_revision=revision,
                    semantic_client=self.semantic_client,
                )
                register_log_secrets(agent.context.redaction_secrets)
                if host_changed and extension_revision(baseline) != host_revision:
                    raise ExtensionReloadError(
                        "Extensions changed during loading; retry after installation finishes"
                    )
            except Exception as error:
                if not host_changed:
                    raise
                if candidate is not baseline and opened_session is not None:
                    # Separate a broken host baseline from a client-side selection
                    # error: only the former is an extension reload failure.
                    session, workspaces = opened_session
                    try:
                        await asyncio.to_thread(
                            create_agent,
                            baseline,
                            checkpointer=self.checkpointer,
                            model=self.model,
                            session=session,
                            input_workspaces=workspaces,
                            mcp_tools=tools,
                            extension_revision=host_revision,
                            semantic_client=self.semantic_client,
                        )
                    except Exception as host_error:
                        raise self._reload_error(thread_id, host_error, baseline) from None
                    raise
                raise self._reload_error(thread_id, error, candidate) from None
            if host_changed:
                self.cache.clear()
                self.runtime, self.mcp_tools, self.revision = baseline, tools, host_revision
            self.cache[key] = agent
            while len(self.cache) > self.max_cached:
                self.cache.popitem(last=False)
            return session, agent, candidate
