"""Native graph assembly shared by SDK and hosts: `PreparedRuntime` in, one graph out.

The bridge between bootstrap's PreparedRuntime and extension compilation. Combines compiled
extensions with native host policies and a session-scoped filesystem backend.
Named entries mount a plugin-defined or manifest-built Graph as the session root.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from langchain.agents.middleware import (
    AgentMiddleware,
    ModelCallLimitMiddleware,
    TodoListMiddleware,
    ToolCallLimitMiddleware,
    ToolErrorMiddleware,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.tools import BaseTool, ToolException
from langgraph.graph import END, START, MessagesState, StateGraph

from dataagent.assembly.context import AgentContext, context_limits
from dataagent.assembly.prompts import (
    render_agent_prompt,
    render_filesystem_prompt,
    render_subagent_prompt,
)
from dataagent.assembly.session_middleware import session_middleware
from dataagent.bootstrap import PreparedRuntime
from dataagent.bootstrap.discovery import home_skill_directories
from dataagent.bootstrap.manifest_prompt import ManifestResourceError, load_manifest_prompt
from dataagent.bootstrap.paths import SessionPaths, WorkspaceInput
from dataagent.bootstrap.runtime import PluginEntry
from dataagent.config.declarations import PluginSpec, SubAgentSpec
from dataagent.config.settings import Limits, LoopDetectionSettings
from dataagent.core.graph import _RECURSION_LIMIT, DeepAgentState, create_deep_agent
from dataagent.extensions import compile_extensions
from dataagent.extensions.compiler import ROOT_AGENT_NAME
from dataagent.extensions.context_usage import ContextUsageCallback, ContextUsageMiddleware
from dataagent.extensions.filesystem_backend import build_filesystem_backend
from dataagent.extensions.hitl import HITLHistoryState
from dataagent.extensions.loading import PythonLoader
from dataagent.extensions.loop_detection import loop_callbacks, loop_middleware, propagate_loops
from dataagent.extensions.skills import VersionedSkillsMiddleware, compile_skill_sources
from dataagent.extensions.subagents import collect_subagents
from dataagent.extensions.tools import collect_tools
from dataagent.extensions.tracing import LocalLangChainTracer
from dataagent.extensions.usage_reporting import UsageReportingCallback, UsageReportingMiddleware
from dataagent.sandbox.startup import check_session_sandbox
from dataagent.semantic_client import SemanticServiceClient


class _SessionState(DeepAgentState, HITLHistoryState):
    """Keep history in new checkpoints even when a turn omits all HITL plugins."""


@dataclass(frozen=True)
class _ExtensionDeclarations:
    plugins: list[tuple[Path, PluginSpec]]
    subagents: list[tuple[Path, str, SubAgentSpec]]


def _correctable_error(error, request):
    if isinstance(error, ToolException):
        # Only explicitly classified tool-domain errors are safe to return to the model.
        return "Invalid tool input. Check the tool's schema and supply valid values."
    return None


def build_native_middleware(
    limits: Limits,
    *,
    root: bool,
    compiled_hooks: Sequence[AgentMiddleware] = (),
    loop_detection: LoopDetectionSettings | None = None,
) -> list[AgentMiddleware]:
    """Accept compiled adapters, not Python handlers; preserve native execution order."""
    return [
        *([TodoListMiddleware()] if root else []),
        ModelCallLimitMiddleware(run_limit=limits.model_calls_per_agent, exit_behavior="error"),
        # Root tool-call exhaustion keeps the documented failure terminal state
        # (RUN_ERROR/LIMIT_EXCEEDED, session error) so terminal-state clients do
        # not record the task as successful. Subagents end instead: heavy
        # metadata pagination hits the cap mid-task and raising would discard
        # the delivery from inside the child.
        ToolCallLimitMiddleware(
            run_limit=limits.tool_calls_per_agent,
            exit_behavior="error" if root else "end",
        ),
        *(loop_middleware(loop_detection) if loop_detection is not None else []),
        *compiled_hooks,
        ToolErrorMiddleware(on_error=_correctable_error),
        # Root stack only: subagent CUSTOM events are filtered out by the
        # server in attributed mode. Placed at the stack tail (innermost),
        # right where the model's final response usage is read.
        *([UsageReportingMiddleware()] if root else []),
    ]


def _check_extension_inputs(runtime, mcp_tools, entry="build_graph"):
    settings, extensions = runtime.settings, runtime.extensions
    if extensions.mcp_servers and mcp_tools is None:
        raise ValueError(
            f"MCP is configured: await load_mcp_tools(runtime), then pass mcp_tools to {entry}"
        )
    if tuple(binding.spec for binding in extensions.hooks) != settings.dataagent.hooks:
        raise ValueError(
            "Independent Hook bindings do not match settings.dataagent.hooks; "
            "use prepare_runtime() or update both settings and extensions.hooks"
        )


def check_agent_configuration(
    runtime, *, semantic_client, mcp_tools=None, entry: str = "build_graph"
) -> _ExtensionDeclarations | None:
    """Validate declarations and return them for use by the same assembly."""
    # Session isolation is verified once per configuration, before any session exists.
    check_session_sandbox(runtime.settings.dataagent.sandbox, runtime.paths)
    if runtime.settings.semantic is not None and semantic_client is None:
        raise ValueError(
            "Semantic service is configured: use create_agent(), or supply a AgentContext "
            "with a host-owned semantic_client to build_graph() and native graph invocations"
        )
    _check_extension_inputs(runtime, mcp_tools, entry)
    plugin_entry = runtime.plugin_entry
    if plugin_entry is not None and plugin_entry.kind == "manifest":
        return None
    plugins = runtime.selected_plugins()
    subagents: list[tuple[Path, str, SubAgentSpec]] = []
    agent_names = {ROOT_AGENT_NAME}
    for root, spec in plugins:
        collect_subagents(root, spec, subagents, agent_names)
    if runtime.settings.dataagent.entry:
        _require_declared_entry(subagents, runtime.settings.dataagent.entry, plugin_entry)
    return _ExtensionDeclarations(plugins, subagents)


def load_extensions(
    runtime: PreparedRuntime,
    *,
    mcp_tools: Sequence[BaseTool] | None = None,
    semantic_client: SemanticServiceClient | None = None,
    model_resolver: Callable[[str], BaseChatModel] | None = None,
    outputs_dir: Path | None = None,
    context: AgentContext | None = None,
    defer_factories: bool = False,
    declarations: _ExtensionDeclarations | None = None,
) -> dict:
    """Compile Python extensions with already discovered native MCP tools.

    ``semantic_client`` is the host-owned semantic-service client handed to
    compiled-subagent factories; build_graph supplies the context's client.
    ``model_resolver`` maps model aliases to models for compiled subagents;
    build_graph supplies the context's cached resolver.
    ``outputs_dir`` is the session output directory for compiled-subagent
    result files; build_graph supplies the session's ``outputs``.
    """
    settings, extensions = runtime.settings, runtime.extensions
    if declarations is None:
        _check_extension_inputs(runtime, mcp_tools)
        plugins = runtime.selected_plugins()
        subagents = None
    else:
        plugins, subagents = declarations.plugins, declarations.subagents
    a2a_tools = ()
    if settings.a2a.remote_agents:
        from dataagent.extensions.a2a import load_a2a_tools

        a2a_tools = load_a2a_tools(runtime)
    return compile_extensions(
        plugins,
        declared_subagents=subagents,
        skill_sources=extensions.skill_sources,
        hook_entries=tuple((binding.base_dir, binding.spec) for binding in extensions.hooks),
        mcp_tools=mcp_tools or (),
        a2a_tools=a2a_tools,
        plugin_params=runtime.plugin_params(),
        model_resolver=model_resolver
        if model_resolver is not None
        else AgentContext(runtime).get_model,
        semantic_client=semantic_client,
        outputs_dir=outputs_dir,
        context=context,
        run_hook_entries={
            key: [(binding.base_dir, binding.spec) for binding in bindings]
            for key, bindings in extensions.run_hooks.items()
        },
        defer_factories=defer_factories,
    )


def _require_declared_entry(subagents, entry, owner):
    """Reject an unknown or standard entry before plugin factories run."""
    compiled, standard = [], []
    for root, plugin_id, child in subagents:
        if owner is not None and (root, plugin_id) != (owner.root, owner.manifest.id):
            continue
        (compiled if child.kind == "compiled" else standard).append(child.name)
    if entry in compiled:
        return
    if entry in standard:
        raise ValueError(
            f"dataagent.entry {entry!r} is a standard subagent; "
            "only compiled subagents can be entries."
        )
    names = ", ".join(compiled) if compiled else "(none)"
    raise ValueError(
        f"dataagent.entry {entry!r} does not match a compiled subagent. "
        f"Available compiled subagents: {names}."
    )


def build_entry_graph(
    runnable, *, entry, checkpointer, session, context, loop_detection, usage_reporting=False
):
    """Mount one compiled-subagent Runnable as the whole graph.

    A compiled entry owns its own graph, so it never receives
    ``build_native_middleware``; the inherited callback is its only guard and it
    therefore covers text repetition only. ``propagate_loops`` raises that
    detection even when the entry catches it and returns a normal reply.
    ``usage_reporting`` attaches ``UsageReportingCallback`` here so the entry
    emits live ``token_usage`` events like the default root (manifest entries
    get theirs from their own middleware instead).
    """
    if loop_detection.enabled:
        runnable = propagate_loops(runnable, entry)
    graph = StateGraph(MessagesState, context_schema=AgentContext)
    graph.add_node(entry, runnable)
    graph.add_edge(START, entry)
    graph.add_edge(entry, END)
    compiled = graph.compile(checkpointer=checkpointer, name=entry)
    return compiled.with_config(
        recursion_limit=_RECURSION_LIMIT,
        callbacks=[
            LocalLangChainTracer(
                session.traces,
                context.redaction_secrets,
                agent_names=(entry,),
            ),
            *loop_callbacks(loop_detection),
            *([UsageReportingCallback()] if usage_reporting else []),
        ],
    )


def load_manifest_resources(runtime: PreparedRuntime, entry: PluginEntry):
    """Load the owning package's role, Skills and tools without invoking a model or tool."""
    root, spec = entry.root, entry.manifest
    prompt, delivery_dir = load_manifest_prompt(runtime, entry)
    try:
        skills = compile_skill_sources(root, spec.skills, label=spec.id)
    except (OSError, ValueError):
        raise ManifestResourceError("Invalid plugin Skill declarations") from None
    try:
        tools = collect_tools(root, spec, PythonLoader(), {})
    except Exception:
        raise ManifestResourceError("Cannot load the declared plugin tools") from None
    return prompt, skills, tools, delivery_dir


def _build_manifest_entry(
    runtime, entry, *, checkpointer, session, context, workspaces, extension_revision
):
    prompt, skills, tools, delivery_dir = load_manifest_resources(runtime, entry)
    backend = build_filesystem_backend(
        runtime,
        session,
        inherit_env=False,
        workspaces=workspaces,
        skill_sources=[source for source, _label in skills],
        delivery_dir=delivery_dir,
    )
    filesystem_prompt = render_filesystem_prompt(outputs=session.outputs, workspaces=workspaces)
    if delivery_dir is not None and not runtime.paths.sandbox_enabled:
        filesystem_prompt += (
            "\n\nA copy of a finished deliverable may go outside the session output directory "
            "only when the Agent role above explicitly gives a configured absolute path from its "
            "instance parameters as the delivery destination. Keep the original and all working "
            "files in the session output directory. User-provided paths remain subject to the "
            "session output rules."
        )
    middleware = (
        [VersionedSkillsMiddleware(backend=backend, sources=skills, revision=extension_revision)]
        if extension_revision is not None
        else []
    )
    # The manifest entry is the root: mount usage reporting with the same
    # contract as the default root graph (build_native_middleware root=True)
    # so live CUSTOM token_usage events reach the client.
    model = context.get_model()
    middleware.extend([*session_middleware(model, backend), UsageReportingMiddleware()])
    runnable = create_deep_agent(
        name=entry.manifest.id,
        model=model,
        system_prompt=f"{prompt}\n\n{filesystem_prompt}",
        skills=skills,
        tools=tools,
        backend=backend,
        context_schema=AgentContext,
        middleware=middleware,
    )
    return build_entry_graph(
        runnable,
        entry=entry.manifest.id,
        checkpointer=checkpointer,
        session=session,
        context=context,
        loop_detection=runtime.settings.dataagent.loop_detection,
    )


def _build_compiled_entry(runtime, subagents, *, checkpointer, session, context):
    """Resolve ``dataagent.entry`` and mount it with ``build_entry_graph``."""
    entry = runtime.settings.dataagent.entry
    try:
        runnable = next(
            child["runnable"]
            for child in subagents
            if child.get("name") == entry and "runnable" in child
        )
    except StopIteration:
        raise ValueError(f"dataagent.entry {entry!r} did not produce a compiled runnable") from None
    return build_entry_graph(
        runnable,
        entry=entry,
        checkpointer=checkpointer,
        session=session,
        context=context,
        loop_detection=runtime.settings.dataagent.loop_detection,
        usage_reporting=True,
    )


def build_graph(
    runtime: PreparedRuntime,
    *,
    checkpointer=None,
    model=None,
    session: SessionPaths | None = None,
    input_workspaces: tuple[WorkspaceInput, ...] | None = None,
    mcp_tools: Sequence[BaseTool] | None = None,
    extension_revision: str | None = None,
    context: AgentContext | None = None,
):
    """Return the native graph; raw callers pass context on invocation or use create_agent."""
    explicit_session = session or (context.session if context is not None else None)
    session = explicit_session or runtime.paths.for_session("sdk")
    context = (
        context if context is not None else AgentContext(runtime, model=model, session=session)
    )
    if context.session != session:
        raise ValueError("Agent context and filesystem must refer to the same session")
    settings = runtime.settings
    declarations = check_agent_configuration(
        runtime, semantic_client=context.semantic_client, mcp_tools=mcp_tools
    )
    if explicit_session is not None:
        expected = runtime.paths.for_session(session.root.name)
        if session.root != expected.root:
            raise ValueError("session.root must match this user's Home runtime path")
        if session.traces != expected.traces:
            raise ValueError("session.traces must use the standard Home path")
    # Raw graph callers use the same registration entry as SDK/HTTP. Already-open
    # sessions only validate their saved paths; assembly never writes bindings directly.
    session, workspaces = runtime.paths.open_session(
        session.root.name,
        create=True,
        output_dir=explicit_session.outputs if explicit_session is not None else None,
        input_workspaces=input_workspaces,
    )
    if context.session != session:
        context = context.for_session(session)
    entry = runtime.plugin_entry
    if entry is not None and entry.kind == "manifest":
        return _build_manifest_entry(
            runtime,
            entry,
            checkpointer=checkpointer,
            session=session,
            context=context,
            workspaces=workspaces,
            extension_revision=extension_revision,
        )
    kwargs = load_extensions(
        runtime,
        mcp_tools=mcp_tools,
        semantic_client=context.semantic_client,
        model_resolver=context.get_model,
        context=context,
        outputs_dir=session.outputs,
        declarations=declarations,
    )
    if settings.dataagent.entry:
        return _build_compiled_entry(
            runtime,
            kwargs["subagents"],
            checkpointer=checkpointer,
            session=session,
            context=context,
        )
    # Keep containers for batched metadata reads. Only the sandbox mounts need to
    # expand Home sources. Plugins retain the directories they explicitly declare.
    skills = {
        skill for agent in (kwargs, *kwargs["subagents"]) for skill in agent.get("skills", [])
    }
    home_skills = (
        skills.intersection(runtime.extensions.skill_sources)
        if settings.dataagent.sandbox.enabled
        else set()
    )
    skill_sources = {path for path, _ in skills - home_skills}
    for path, _ in home_skills:
        skill_sources.update(home_skill_directories(runtime.paths.home, path))
    backend = build_filesystem_backend(
        runtime, session, workspaces=workspaces, skill_sources=sorted(skill_sources)
    )
    filesystem_prompt = render_filesystem_prompt(outputs=session.outputs, workspaces=workspaces)
    limits = settings.dataagent.limits
    loop_detection = settings.dataagent.loop_detection
    root_model = context.get_model()
    for child in kwargs["subagents"]:
        if "runnable" in child:
            # Compiled children can catch model errors just like compiled entries.
            if loop_detection.enabled:
                child["runnable"] = propagate_loops(child["runnable"], child["name"])
            continue
        child["system_prompt"] = render_subagent_prompt(
            filesystem_instructions=filesystem_prompt,
            subagent_instructions=child.get("system_prompt"),
        )
        child["middleware"] = [
            *build_native_middleware(
                limits,
                root=False,
                compiled_hooks=child["middleware"],
                loop_detection=loop_detection,
            ),
            *session_middleware(
                child.get("model", root_model),
                backend,
                filesystem_tools=child.pop("filesystem_tools", None),
            ),
        ]
        if extension_revision is not None:
            child["middleware"].append(
                VersionedSkillsMiddleware(
                    backend=backend,
                    sources=child.get("skills", []),
                    revision=extension_revision,
                )
            )
    kwargs.update(
        model=root_model,
        state_schema=_SessionState,
        context_schema=AgentContext,
        backend=backend,
        checkpointer=checkpointer,
        system_prompt=render_agent_prompt(
            filesystem_instructions=filesystem_prompt,
            extension_instructions=kwargs["system_prompt"],
        ),
        middleware=[
            *build_native_middleware(
                limits,
                root=True,
                compiled_hooks=kwargs["middleware"],
                loop_detection=loop_detection,
            ),
            *session_middleware(root_model, backend),
        ],
    )
    if extension_revision is not None:
        kwargs["middleware"].append(
            VersionedSkillsMiddleware(
                backend=backend,
                sources=kwargs["skills"],
                revision=extension_revision,
            )
        )
    kwargs["middleware"].append(ContextUsageMiddleware(context_limits))
    return create_deep_agent(**kwargs).with_config(
        callbacks=[
            LocalLangChainTracer(
                session.traces,
                context.redaction_secrets,
                agent_names=tuple(child["name"] for child in kwargs["subagents"]),
            ),
            ContextUsageCallback(),
            *loop_callbacks(loop_detection),
        ],
    )
