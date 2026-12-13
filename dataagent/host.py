"""Interfaces for hosts that serve DataAgent to other clients (REST, TUI back ends).

SDK users do not need this module: `prepare_runtime` and `create_agent` cover one
process that owns its Agent. Hosts use these names to reload extensions between
turns, choose a listen address, validate client IDs, and render stable public error codes.
"""

from dataagent.bootstrap import extension_revision, refresh_extensions, server_listen
from dataagent.bootstrap.paths import opaque_id
from dataagent.config.declarations import OPAQUE_ID_PATTERN
from dataagent.config.settings import ServerSettings
from dataagent.diagnostics.logging import (
    configure_logging,
    diagnostic_traceback,
    log_context,
    register_log_secrets,
)
from dataagent.diagnostics.render import ERROR_CODES, error_code, log_event, safe_interrupt_fields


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
    "model_context_limits",
    "ServerSettings",
    "opaque_id",
    "log_event",
    "ERROR_CODES",
    "OPAQUE_ID_PATTERN",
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
