"""Load named plugin tools and resolve declarative SubAgent tool references."""

import re
from pathlib import Path

from langchain_core.tools import BaseTool, tool

from dataagent.config.declarations import NAME_PATTERN, PluginSpec
from dataagent.extensions.loading import PythonLoader

NATIVE_TOOL_NAMES = frozenset(
    {
        "ls",
        "read_file",
        "write_file",
        "edit_file",
        "delete",
        "glob",
        "grep",
        "task",
        "write_todos",
    }
)


def collect_tools(
    root: Path,
    spec: PluginSpec,
    loader: PythonLoader,
    tool_registry: dict[str, BaseTool],
) -> list[BaseTool]:
    """Populate the tool registry and return only tools exposed at the root."""
    root_tools = []
    for local_id, entry in spec.tools.items():
        if not re.fullmatch(NAME_PATTERN, local_id):
            raise ValueError(f"Invalid local tool ID: {local_id}")
        canonical = f"{spec.id}__{local_id}"
        if canonical in tool_registry:
            raise ValueError(f"Duplicate tool: {canonical}")
        loaded = loader.load(root, entry.entrypoint)
        instance = loaded if isinstance(loaded, BaseTool) else tool(loaded)
        registered = instance.model_copy(update={"name": canonical})
        tool_registry[canonical] = registered
        if entry.scope != "subagents":
            root_tools.append(registered)
    return root_tools


def is_directly_invocable(tool: BaseTool) -> bool:
    """Whether a tool can be invoked with model arguments alone.

    Tools whose schema includes injected arguments (for example ``ToolRuntime``)
    need the session graph execution flow and cannot be called directly by the
    REST invoke endpoint.
    """
    schema = getattr(tool, "args_schema", None)
    fields = getattr(schema, "model_fields", None)
    if not isinstance(fields, dict):
        return True
    call_schema = getattr(tool, "tool_call_schema", None)
    call_fields = getattr(call_schema, "model_fields", None)
    if not isinstance(call_fields, dict):
        return not fields
    return all(name in call_fields for name in fields)


def resolve_tool_refs(
    names: list[str],
    plugin_id: str,
    tool_registry: dict[str, BaseTool],
    *,
    agent_name: str,
) -> list[str]:
    ids = [name if "__" in name else f"{plugin_id}__{name}" for name in names]
    if len(set(ids)) != len(ids) or any(name not in tool_registry for name in ids):
        raise ValueError(f"Invalid tool references for SubAgent {agent_name}")
    return ids
