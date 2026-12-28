"""Selected declarations to native Deep Agents kwargs, without host policy."""

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.tools import BaseTool

from dataagent.config.declarations import HookSpec, PluginSpec, SubAgentSpec
from dataagent.extensions.hitl import collect_hitl, compile_hitl
from dataagent.extensions.hooks import compile_hooks
from dataagent.extensions.loading import PythonLoader, load_plugin_prompt
from dataagent.extensions.plugin_state import compile_plugin_state
from dataagent.extensions.skills import collect_loose_skills, compile_skill_sources
from dataagent.extensions.subagents import (
    TaskInputMiddleware,
    collect_subagents,
    materialize_subagents,
)
from dataagent.extensions.tools import collect_tools
from dataagent.semantic_client import SemanticServiceClient

ROOT_AGENT_NAME = "dataagent"


def compile_extensions(
    selected_plugins: list[tuple[Path, PluginSpec]],
    *,
    declared_subagents: list[tuple[Path, str, SubAgentSpec]] | None = None,
    skill_sources: Sequence[tuple[str, str]] = (),
    hook_entries: Sequence[tuple[Path, HookSpec]] = (),
    mcp_tools: Sequence[BaseTool] = (),
    a2a_tools: Sequence[BaseTool] = (),
    plugin_params: dict[str, dict[str, Any]] | None = None,
    model_resolver: Callable[[str], BaseChatModel] | None = None,
    semantic_client: SemanticServiceClient | None = None,
    outputs_dir: Path | None = None,
    context=None,
    run_hook_entries=None,
    defer_factories=False,
) -> dict[str, Any]:
    """Combine plugins and standalone resources without adding host execution policy.

    ``plugin_params`` (prepared plugin manifest parameters), ``model_resolver``,
    ``semantic_client`` (the host-owned semantic-service client) and ``outputs_dir``
    (the session output directory) reach compiled-subagent graph factories;
    standard declarations ignore them.
    """
    loader = PythonLoader()
    tool_registry: dict[str, BaseTool] = {}
    for tool in mcp_tools:
        if tool.name in tool_registry:
            raise ValueError(f"Duplicate MCP tool: {tool.name}")
        tool_registry[tool.name] = tool
    for tool in a2a_tools:
        if tool.name in tool_registry:
            raise ValueError(f"Duplicate A2A tool: {tool.name}")
        tool_registry[tool.name] = tool
    root_tools = list(tool_registry.values())
    skill_names: dict[str, Path] = {}
    compiled_skill_sources: list[tuple[str, str]] = []
    all_hook_entries: list[tuple[Path, HookSpec]] = []
    child_specs = [] if declared_subagents is None else declared_subagents
    agent_names = {ROOT_AGENT_NAME}
    plugin_ids: set[str] = set()
    prompts = []
    hitl_sources = []
    for root, spec in selected_plugins:
        if spec.id in plugin_ids:
            raise ValueError(f"Duplicate plugin ID: {spec.id}")
        plugin_ids.add(spec.id)
        prompt = load_plugin_prompt(root, spec)
        if prompt is not None:
            prompts.append(prompt)
        compiled_skill_sources.extend(
            compile_skill_sources(root, spec.skills, skill_names, label=spec.id)
        )
        root_tools.extend(collect_tools(root, spec, loader, tool_registry))
        all_hook_entries.extend((root, entry) for entry in spec.hooks)
        collect_hitl(root, spec, loader, hitl_sources, prompts)
        if declared_subagents is None:
            collect_subagents(root, spec, child_specs, agent_names)
    compiled_skill_sources.extend(collect_loose_skills(skill_sources, skill_names))
    compiled_skill_sources = list(dict.fromkeys(compiled_skill_sources))
    all_hook_entries.extend(hook_entries)

    plugin_state = compile_plugin_state(selected_plugins, loader)
    validate_update = plugin_state.validate_update if plugin_state else None
    compiled_hooks = compile_hooks(
        all_hook_entries, loader, agent_name=ROOT_AGENT_NAME, validate_update=validate_update
    )
    compiled_hooks.extend(
        compile_hitl(hitl_sources, tool_names=tool_registry, validate_update=validate_update)
    )
    targets = {child.name for _, _, child in child_specs if child.kind == "compiled"}
    if targets and any(
        hook.event == "before_tool" and hook.matcher in (None, "task")
        for _, hook in all_hook_entries
    ):
        compiled_hooks.append(TaskInputMiddleware(targets))
    if plugin_state is not None:
        compiled_hooks.insert(0, plugin_state)
    with_workflow = {plugin_id for _, plugin_id, child in child_specs if child.kind == "compiled"}
    for plugin_id in sorted(set(run_hook_entries or {}) & plugin_ids - with_workflow):
        raise ValueError(
            f"{plugin_id}/.plugin.yaml params.run_hooks needs a compiled SubAgent in that plugin; "
            "use dataagent.hooks or the plugin's hooks for Agent Hooks"
        )
    children = materialize_subagents(
        child_specs,
        tool_registry=tool_registry,
        loader=loader,
        skill_sources=compiled_skill_sources,
        plugin_params=plugin_params
        if plugin_params is not None
        else {spec.id: spec.params for _, spec in selected_plugins},
        model_resolver=model_resolver,
        semantic_client=semantic_client,
        context=context,
        run_hook_entries=run_hook_entries,
        outputs_dir=outputs_dir,
        defer_factories=defer_factories,
    )
    return {
        "name": ROOT_AGENT_NAME,
        "system_prompt": "\n\n".join(prompts),
        "tools": root_tools,
        "skills": compiled_skill_sources,
        "subagents": children,
        "middleware": compiled_hooks,  # Deep Agents' native parameter, not another extension kind.
    }
