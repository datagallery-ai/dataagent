"""Prepare a runtime instance from its submitted YAML configuration."""

import hashlib
import json
import re
from dataclasses import dataclass, field, replace
from pathlib import Path

from dataagent.bootstrap.config_files import ConfigurationFieldError, layer_from_mapping
from dataagent.bootstrap.environment import load_env, selected_env_path
from dataagent.bootstrap.manifest_prompt import ManifestResourceError, load_manifest_prompt
from dataagent.bootstrap.runtime import PluginEntry, PreparedRuntime
from dataagent.bootstrap.startup import SandboxPolicyError, _prepare_layers
from dataagent.config.declarations import NAME_PATTERN, OPAQUE_ID_PATTERN
from dataagent.config.plugins import contained_path, load_declared_subagents, resolve_plugins
from dataagent.config.strict_yaml import parse_yaml

# Only preinstalled plugin roots inside immutable build packages launched by
# the Runtime or the Runtime Home plugins directory may be referenced from a
# submitted instance configuration.
_BUILD_PLUGIN_PATH = re.compile(
    rf"\$env\{{DG_RUNTIME_ROOT\}}/builds/{OPAQUE_ID_PATTERN}/plugins/{NAME_PATTERN}"
)
_HOME_PLUGIN_PATH = re.compile(rf"\$env\{{DATAAGENT_HOME\}}/plugins/{NAME_PATTERN}")


def _preinstalled_plugin_path(item) -> bool:
    return isinstance(item, str) and (
        _BUILD_PLUGIN_PATH.fullmatch(item) is not None
        or _HOME_PLUGIN_PATH.fullmatch(item) is not None
    )


class InstanceConfigError(ValueError):
    """Safe to return in a registration response; contains no submitted values."""


@dataclass(frozen=True)
class InstanceConfig:
    agent_id: str | None
    digest: str | None
    raw: dict = field(repr=False)

    def prepare(
        self, agent_id: str, *, host_home: Path, user_id: str, env_file: Path | None = None
    ) -> PreparedRuntime:
        return _prepare_registered(
            _registration_values(self.raw),
            agent_id,
            host_home,
            user_id,
            env_file,
            named=self.agent_id is not None,
        )


def parse_instance_config(text: str) -> InstanceConfig:
    try:
        document = parse_yaml(text, "registration")
    except ValueError as error:
        # strict_yaml emits fixed categories and line/column, never source snippets.
        raise InstanceConfigError(str(error)) from None
    if "agentId" not in document:
        canonical = json.dumps(document, sort_keys=True, separators=(",", ":"))
        return InstanceConfig(None, hashlib.sha256(canonical.encode()).hexdigest(), document)
    agent_id = document.pop("agentId")
    if not isinstance(agent_id, str) or not re.fullmatch(NAME_PATTERN, agent_id):
        raise InstanceConfigError("agentId must match " + NAME_PATTERN)
    # Retain the previous named-registration identity, before environment expansion.
    canonical = json.dumps({**document, "agentId": agent_id}, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    return InstanceConfig(agent_id, digest, document)


def _registration_values(raw):
    agent = raw.get("dataagent")
    hooks = agent.get("hooks") if isinstance(agent, dict) else None
    if isinstance(hooks, dict):
        hooks = any(hooks.values())
    if hooks:
        raise InstanceConfigError("dataagent.hooks must be provided by a preinstalled plugin")
    # The former examples explicitly supplied these placeholders. Drop only
    # those values, leaving stored submissions and named-registration digests intact.
    placeholders = {"system_prompt_file": None, "skills": [], "tools": {}}
    if isinstance(agent, dict) and placeholders.keys() & agent.keys():
        if any(agent.get(name, empty) != empty for name, empty in placeholders.items()):
            raise InstanceConfigError(
                "Root Agent resources must be provided by a preinstalled plugin"
            )
        raw = {
            **raw,
            "dataagent": {name: value for name, value in agent.items() if name not in placeholders},
        }
    plugins = raw.get("plugins")
    if isinstance(plugins, dict):
        paths = plugins.get("paths")
        if paths:
            if not isinstance(paths, (list, tuple)) or any(
                not _preinstalled_plugin_path(item) for item in paths
            ):
                raise InstanceConfigError(
                    "plugins.paths must reference preinstalled plugins in the Runtime Home or a build package"
                )
        params = plugins.get("config")
        if isinstance(params, dict) and any(
            isinstance(value, dict) and "run_hooks" in value for value in params.values()
        ):
            raise InstanceConfigError(
                "plugins.config run_hooks must be supplied by a preinstalled plugin"
            )
    return raw


def _select_package_entry(selected, owner: str) -> PluginEntry:
    for root, manifest in selected:
        if manifest.id != owner:
            continue
        try:
            matches = [
                child for child in load_declared_subagents(root, manifest) if child.name == owner
            ]
        except (OSError, ValueError):
            raise InstanceConfigError("Invalid Agent declarations in the selected plugin") from None
        if matches:
            if len(matches) != 1 or matches[0].kind != "compiled":
                raise InstanceConfigError(
                    "The selected plugin must declare one same-name compiled entry"
                )
            return PluginEntry(root, manifest, "compiled")
        if manifest.system_prompt_file is not None:
            return PluginEntry(root, manifest, "manifest")
        break
    raise InstanceConfigError(
        "The selected plugin must declare its own same-name compiled entry or system_prompt_file"
    )


def _prepare_registered(raw, agent_id, home, user_id, env_file, *, named):
    home = home.resolve()
    source = home / "registration.yaml"
    dotenv = selected_env_path(home, env_file)

    def prepare():
        try:
            environment = load_env(() if env_file is not None else (dotenv,), env_file)
            layer = layer_from_mapping(
                "cli",
                source,
                raw,
                env=environment.values,
                home=home,
                dotenv=dotenv,
                relative_output_root=True,
            )
            agent = layer.data.get("dataagent", {})
            owner = agent.get("entry")
            if named and owner is None:
                raise InstanceConfigError(
                    "dataagent.entry must name a preinstalled compiled subagent"
                )
            if (
                not named
                and owner is not None
                and owner not in layer.data.get("plugins", {}).get("enabled", ())
            ):
                raise InstanceConfigError("dataagent.entry must name an explicitly enabled plugin")
            runtime, selected = _prepare_layers(
                home, user_id, None, (layer,), environment, dotenv, env_file, None, registered=True
            )
            if not named and owner is not None:
                entry = _select_package_entry(selected, owner)
                runtime = replace(runtime, plugin_entry=entry)
                if entry.kind == "manifest":
                    # This graph exposes the selected manifest's tools only.
                    runtime = replace(
                        runtime, extensions=replace(runtime.extensions, mcp_servers={})
                    )
            return replace(runtime, paths=runtime.paths.for_instance(agent_id))
        except InstanceConfigError:
            raise
        except SandboxPolicyError as error:
            raise InstanceConfigError(str(error)) from None
        except ConfigurationFieldError as error:
            raise InstanceConfigError(f"Invalid {error.location}") from None
        except (OSError, ValueError, TypeError, KeyError):
            # Paths, plugin metadata and validation errors may embed raw credentials.
            raise InstanceConfigError("Invalid registration configuration or dependency") from None

    return replace(prepare(), refresh_registered=prepare)


def check_static_agent_configuration(runtime, *, plugins=None, subagents=None):
    """Shared registration/preflight checks; never import plugin code or open a model."""
    try:
        selected = (
            resolve_plugins(runtime.settings.plugins, runtime.extensions.plugin_roots)
            if plugins is None
            else plugins
        )
        children = (
            [
                (root, spec.id, child)
                for root, spec in selected
                for child in load_declared_subagents(root, spec)
            ]
            if subagents is None
            else subagents
        )
        for root, spec in selected:
            if spec.system_prompt_file is not None:
                contained_path(root, spec.system_prompt_file).read_text(encoding="utf-8")
        for root, _pid, child in children:
            if child.system_prompt_file is not None:
                contained_path(root, child.system_prompt_file).read_text(encoding="utf-8")
        entry, owner = runtime.settings.dataagent.entry, runtime.plugin_entry
        if owner is not None and owner.kind == "manifest":
            load_manifest_prompt(runtime, owner)
        if entry and (owner is None or owner.kind != "manifest"):
            matches = [
                child
                for root, pid, child in children
                if child.name == entry
                and (owner is None or (root, pid) == (owner.root, owner.manifest.id))
            ]
            if len(matches) != 1 or matches[0].kind != "compiled":
                raise InstanceConfigError("Entry must name one installed compiled subagent")
    except ManifestResourceError as error:
        raise InstanceConfigError(str(error)) from None
    except (ValueError, OSError, TypeError):
        raise InstanceConfigError("Invalid static Agent entry or plugin resource") from None
