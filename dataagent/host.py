"""Interfaces for hosts that serve DataAgent to other clients (REST, TUI back ends).

SDK users do not need this module: `prepare_runtime` and `create_agent` cover one
process that owns its Agent. Hosts use these names to reload extensions between
turns, choose a listen address, validate client IDs, and render stable public error codes.
"""

from pathlib import Path

from dataagent.bootstrap import extension_revision, refresh_extensions, server_listen
from dataagent.bootstrap.instance_config import (
    InstanceConfigError,
    parse_instance_config,
)
from dataagent.bootstrap.paths import (
    home_path,
    instance_checkpoint_path,
    multi_agent_state_dir,
    opaque_id,
)
from dataagent.config.declarations import NAME_PATTERN as AGENT_ID_PATTERN
from dataagent.config.declarations import OPAQUE_ID_PATTERN
from dataagent.config.settings import ServerSettings
from dataagent.diagnostics.logging import (
    configure_logging,
    diagnostic_traceback,
    log_context,
    register_log_secrets,
)
from dataagent.diagnostics.render import ERROR_CODES, error_code, log_event, safe_interrupt_fields


def host_home() -> Path:
    return home_path(Path.cwd())


def check_agent_configuration(runtime, *, semantic_client, mcp_tools=None):
    """Validate runtime instance dependencies before opening session graphs."""
    from dataagent.assembly.context import build_model
    from dataagent.assembly.graph import (
        ManifestResourceError,
        load_extensions,
        load_manifest_resources,
    )
    from dataagent.assembly.graph import (
        check_agent_configuration as check,
    )

    declarations = check(runtime, semantic_client=semantic_client, mcp_tools=mcp_tools)
    entry = runtime.plugin_entry
    if entry is not None and entry.kind == "manifest":
        try:
            load_manifest_resources(runtime, entry)
        except ManifestResourceError as error:
            raise InstanceConfigError(str(error)) from None
        return
    load_extensions(
        runtime,
        mcp_tools=mcp_tools,
        semantic_client=semantic_client,
        model_resolver=lambda name: build_model(runtime, name),
        defer_factories=True,
        declarations=declarations,
    )


async def checkpoint_messages(saver, configurable):
    """Restore root messages using the same reducer as the native messages channel."""
    from langgraph.channels.delta import DeltaChannel

    from dataagent.core.middleware.context._messages_reducer import _messages_delta_reducer

    saved = await saver.aget_tuple({"configurable": configurable})
    if saved is None:
        return []
    values = saved.checkpoint["channel_values"]
    channel = DeltaChannel(_messages_delta_reducer, typ=list)
    if "messages" in values:
        # Compiled/manifest wrappers store a full list; native roots may store a snapshot.
        return channel.from_checkpoint(values["messages"]).get()
    histories = await saver.aget_delta_channel_history(config=saved.config, channels=("messages",))
    history = histories["messages"]
    channel = channel.from_checkpoint(history.get("seed", []))
    channel.replay_writes(history["writes"])
    return channel.get()


def model_context_limits(runtime, model=None) -> dict | None:
    """Describe the standard root graph without opening a session or an HTTP client."""
    if runtime.settings.dataagent.entry:
        return None
    from types import SimpleNamespace

    from langchain_openai.chat_models.base import _get_default_model_profile

    from dataagent.assembly.context import context_limits

    settings = runtime.settings.models[runtime.settings.dataagent.model]
    configured = model is None and settings.max_input_tokens is not None
    if model is None:
        profile = _get_default_model_profile(settings.name)
        if configured:
            profile["max_input_tokens"] = settings.max_input_tokens
        model = SimpleNamespace(profile=profile)
    limits = context_limits(model)
    if limits["maxInputTokens"]:
        limits["limitSource"] = "config" if configured else "profile"
    return limits


__all__ = [
    "InstanceConfigError",
    "parse_instance_config",
    "host_home",
    "multi_agent_state_dir",
    "instance_checkpoint_path",
    "checkpoint_messages",
    "check_agent_configuration",
    "model_context_limits",
    "ServerSettings",
    "opaque_id",
    "log_event",
    "ERROR_CODES",
    "OPAQUE_ID_PATTERN",
    "AGENT_ID_PATTERN",
    "error_code",
    "extension_revision",
    "refresh_extensions",
    "server_listen",
    "configure_logging",
    "diagnostic_traceback",
    "log_context",
    "register_log_secrets",
    "safe_interrupt_fields",
]
