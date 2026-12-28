"""Prepared startup results shared by Agent assembly and hosts; no live execution state.

PreparedRuntime groups effective settings, filesystem paths, extension locations and a startup
report. Each has one purpose; model display and host policy values derive from settings.
"""

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal

from dataagent.bootstrap.config_files import ENV_REFERENCE, ConfigSource
from dataagent.bootstrap.discovery import ExtensionLocations
from dataagent.bootstrap.paths import RuntimePaths
from dataagent.config.declarations import PluginSpec
from dataagent.config.settings import Settings
from dataagent.diagnostics.render import is_secret_name


@dataclass(frozen=True)
class PluginEntry:
    """The entry selected for one instance with an explicit plugin owner."""

    root: Path
    manifest: PluginSpec = field(repr=False)
    kind: Literal["compiled", "manifest"]


@dataclass(frozen=True)
class PreparedRuntime:
    """The output of `prepare_runtime`, not LangGraph PreparedRuntime or checkpointed Agent state.

    settings: what to configure; paths: where runtime data lives; extensions: where
    to load declarations; report: which configuration and plugin sources participated;
    model_environment: startup values referenced by lazily used models (no live clients).
    a2a_auth_token: DATAAGENT_A2A_AUTH_TOKEN from the effective environment, or None.
    """

    settings: Settings
    paths: RuntimePaths
    report: "StartupReport"
    extensions: ExtensionLocations = field(default_factory=ExtensionLocations)
    model_environment: Mapping[str, str] = field(default_factory=dict, repr=False, compare=False)
    model_name_sources: Mapping[str, str] = field(default_factory=dict, repr=False, compare=False)
    a2a_auth_token: str | None = field(default=None, repr=False, compare=False)
    plugins: tuple[tuple[Path, PluginSpec], ...] = field(default=(), repr=False)

    def selected_plugins(self) -> list[tuple[Path, PluginSpec]]:
        """Copy the prepared declarations without rereading any files."""
        return [(root, spec.model_copy(deep=True)) for root, spec in self.plugins]

    def plugin_params(self) -> dict[str, dict]:
        return {spec.id: spec.params for _, spec in self.selected_plugins()}

    plugin_entry: PluginEntry | None = None
    refresh_registered: Callable[[], "PreparedRuntime"] | None = field(
        default=None, repr=False, compare=False
    )

    @property
    def model_name(self) -> str:
        return self.settings.models[self.settings.dataagent.model].name

    @property
    def compiled_entry(self) -> str | None:
        if self.plugin_entry is not None and self.plugin_entry.kind == "manifest":
            return None
        return self.settings.dataagent.entry

    @property
    def session_model_selectable(self) -> bool:
        return self.compiled_entry is None

    @property
    def model_display_alias(self) -> str:
        """The root configuration cannot describe models chosen inside a compiled workflow."""
        return self.settings.dataagent.model

    def public_model_name(self) -> str:
        alias = self.model_display_alias
        source = self.model_name_sources.get(alias, self.settings.models[alias].name)
        try:
            return public_model_label(source, self.model_environment)
        except ValueError:
            return alias

    @property
    def redaction_secrets(self) -> tuple[str, ...]:
        # Include secondary keys without requiring unused models to be configured.
        # Model names/URLs are diagnostic data, not automatically treated as secrets.
        secrets = [
            ENV_REFERENCE.sub(
                lambda match: self.model_environment.get(match[1], match[0]),
                model.api_key.get_secret_value(),
            )
            for model in self.settings.models.values()
        ]
        semantic = self.settings.semantic
        if semantic is not None:
            if semantic.password is not None:
                secrets.append(semantic.password.get_secret_value())
        for connection in self.extensions.mcp_servers.values():
            for section in ("env", "headers"):
                secrets.extend(
                    value
                    for name, value in connection.get(section, {}).items()
                    if is_secret_name(name)
                )
            args = connection.get("args", ())
            for index, argument in enumerate(args):
                name, separator, value = argument.partition("=")
                if name.startswith("-") and is_secret_name(name):
                    if separator:
                        secrets.append(value)
                    elif index + 1 < len(args):
                        secrets.append(args[index + 1])
        for agent in self.settings.a2a.remote_agents:
            if agent.auth_token is not None:
                secrets.append(agent.auth_token.get_secret_value())
        if self.a2a_auth_token:
            secrets.append(self.a2a_auth_token)

        def plugin_secrets(value):
            if isinstance(value, Mapping):
                for key, item in value.items():
                    if is_secret_name(key) and isinstance(item, str):
                        secrets.append(item)
                    else:
                        plugin_secrets(item)
            elif isinstance(value, (list, tuple)):
                for item in value:
                    plugin_secrets(item)

        for _, plugin in self.plugins:
            plugin_secrets(plugin.model_dump())
        return tuple(dict.fromkeys(value for value in secrets if value))


@dataclass(frozen=True)
class StartupReport:
    """Configuration participation and enabled plugins' candidate origins; no config values."""

    configs: tuple[ConfigSource, ...]
    plugin_origins: tuple[tuple[str, tuple[str, ...]], ...]
    env_file: Path | None = None


def select_session_model(runtime, alias):
    if alias is None:
        return runtime
    if alias not in runtime.settings.models:
        raise ValueError("Selected model alias is not declared by this Agent")
    if not runtime.session_model_selectable:
        if alias == runtime.model_display_alias:
            return runtime
        raise ValueError("The compiled Agent entry does not support changing the session model")
    if alias == runtime.settings.dataagent.model:
        return runtime
    settings = runtime.settings.model_copy(
        update={"dataagent": runtime.settings.dataagent.model_copy(update={"model": alias})}
    )
    return replace(runtime, settings=settings, refresh_registered=lambda: runtime)


def public_model_label(source: str, environment: Mapping[str, str]) -> str:
    """Only the host chooses which model-name variables may appear in API responses."""
    allowed = {"LLM_MODEL"} | {
        name.strip()
        for name in os.environ.get("DATAAGENT_PUBLIC_MODEL_ENV", "").split(",")
        if name.strip()
    }

    def resolve(match):
        key = match[1]
        if key not in allowed or not environment.get(key):
            raise ValueError("Model name environment source is unavailable for display")
        return environment[key]

    return ENV_REFERENCE.sub(resolve, source)
