"""Read-only plugin discovery and configuration validation for Runtime hosts."""

import ast
import hashlib
import json
from importlib.metadata import version
from pathlib import PurePosixPath

from pydantic import ValidationError

from dataagent.bootstrap.config_files import ConfigurationFieldError, check_plugin_id, expand_env
from dataagent.bootstrap.environment import load_env, selected_env_path
from dataagent.bootstrap.instance_config import (
    InstanceConfigError,
    check_static_agent_configuration,
    parse_instance_config,
)
from dataagent.bootstrap.paths import RuntimePaths
from dataagent.bootstrap.runtime import public_model_label
from dataagent.config.declarations import RESERVED_PLUGIN_IDS, PluginSpec
from dataagent.config.plugins import contained_path
from dataagent.config.strict_yaml import parse_yaml


def same_yaml_value(left, right):
    """YAML booleans, integers and floats remain distinct at every nesting level."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(same_yaml_value(left[k], right[k]) for k in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(same_yaml_value(a, b) for a, b in zip(left, right))
    return left == right


def _structural_fields(raw, home, env, dotenv):
    check_plugin_id(raw)
    # Business parameters can reference secrets unavailable until the plugin is selected.
    # Validate resource references with the deployment environment, never export its values.
    return {
        **expand_env(
            {k: v for k, v in raw.items() if k != "params"},
            env,
            source=".plugin.yaml",
            home=home,
            dotenv=dotenv,
        ),
        **({"params": raw["params"]} if "params" in raw else {}),
    }


def authoring_catalog(home, *, env_file=None):
    dotenv = selected_env_path(home, env_file)
    env = load_env((dotenv,), env_file=env_file).values
    paths = RuntimePaths.resolve(home, ())
    roots = tuple(
        child
        for parent in (paths.builtin_plugins, home / "plugins")
        if parent.is_dir()
        for child in sorted(parent.iterdir())
        if child.is_dir() and not child.is_symlink() and not child.name.startswith(".")
    )
    plugins, diagnostics = [], []
    implementation = hashlib.sha256()
    for root in roots:
        if not (root / ".plugin.yaml").is_file():
            continue
        try:
            manifest_text = contained_path(root, ".plugin.yaml").read_text(encoding="utf-8")
            raw = parse_yaml(manifest_text)
            spec = PluginSpec.model_validate(_structural_fields(raw, home, env, dotenv))
            if spec.id != root.name or sum(r.name == root.name for r in roots) != 1:
                raise ValueError("Invalid plugin identity")
            # Discovery does not resolve dependencies of plugins the user has not selected.
            digest = hashlib.sha256()
            for file in sorted(root.rglob("*")):
                relative = file.relative_to(root)
                if (
                    file.is_file()
                    and not file.is_symlink()
                    and not any(
                        part == "__pycache__" or (part.startswith(".") and part != ".plugin.yaml")
                        for part in relative.parts
                    )
                ):
                    # Keep non-UTF-8 POSIX names in the revision without exposing
                    # their surrogate escapes in JSON or dropping the whole plugin.
                    digest.update(relative.as_posix().encode("utf-8", "surrogateescape"))
                    digest.update(hashlib.sha256(file.read_bytes()).digest())
            implementation.update(spec.id.encode() + digest.digest())
            files = {".plugin.yaml": manifest_text}
            if (root / "README.md").is_file():
                files["README.md"] = contained_path(root, "README.md").read_text(encoding="utf-8")
            plugins.append(
                {
                    "id": spec.id,
                    "name": spec.id,
                    "files": files,
                    "description": "Runtime preinstalled plugin",
                    "source": "builtin" if root.parent == paths.builtin_plugins else "home",
                }
            )
        except (ValueError, OSError, TypeError):
            diagnostics.append({"message": "An invalid installed plugin was omitted"})
    fingerprint = hashlib.sha256(
        json.dumps(plugins, sort_keys=True).encode() + implementation.digest()
    ).hexdigest()
    return {
        "contract_version": 1,
        "runtime_version": version("datagallery-dataagent"),
        "catalog_revision": fingerprint,
        "plugins": plugins,
        "diagnostics": diagnostics,
        "models": [{"id": "primary", "name": "Runtime model"}],
        "tools": [],
        "skills": [],
        "knowledge": [],
    }


def validate_authoring_config(
    yaml, plugin_manifests, *, home, user_id, env_file, instance_manifests=None
):
    try:
        config = parse_instance_config(yaml)
        if instance_manifests:
            config = config.bind_package(yaml, instance_manifests)
        runtime = config.prepare(
            config.agent_id or "validation-preview",
            host_home=home,
            user_id=user_id,
            env_file=env_file,
        )
        check_static_agent_configuration(runtime)
        # Preparation expands transitive dependencies into enabled. X may
        # submit workspace copies for plugins outside this Agent's package.
        enabled = runtime.settings.plugins.enabled
        # The catalog describes Home, but registration may have selected an
        # explicit build directory for a plugin or one of its dependencies.
        roots = {spec.id: root for root, spec in runtime.selected_plugins()}
        for pid in enabled:
            if pid not in plugin_manifests:
                continue
            if pid not in roots or not same_yaml_value(
                parse_yaml(plugin_manifests[pid]),
                parse_yaml(contained_path(roots[pid], ".plugin.yaml").read_text(encoding="utf-8")),
            ):
                raise InstanceConfigError(
                    "Workspace plugin declarations differ from Runtime; install the plugin on Runtime first"
                )
        info = authoring_catalog(home, env_file=env_file)
        return {
            "valid": True,
            "diagnostics": [],
            "contract_version": 1,
            "runtime_version": info["runtime_version"],
            "catalog_revision": info["catalog_revision"],
            "plugins": list(enabled),
        }
    except (InstanceConfigError, ValueError, OSError, TypeError):
        # Never echo YAML values, resolved credentials or host filesystem paths.
        return {
            "valid": False,
            "diagnostics": [
                {
                    "path": "config.yaml",
                    "message": "Runtime configuration/dependency validation failed; check fields, environment and preinstalled plugins",
                }
            ],
        }


def resolve_authoring_models(yaml, *, home, user_id, env_file, instance_manifests=None):
    """Resolve public model labels without exposing credentials or endpoints."""
    config = parse_instance_config(yaml)
    if instance_manifests:
        config = config.bind_package(yaml, instance_manifests)
    environment = load_env((selected_env_path(home, env_file),), env_file=env_file).values
    agent = config.raw.get("dataagent", {})
    models = config.raw.get("models")
    if not isinstance(agent, dict) or not isinstance(models, dict):
        raise ValueError("Invalid model declarations")
    selected = agent.get("model", "primary")
    if not isinstance(selected, str) or selected not in models:
        raise ValueError("Selected model is not declared")
    compiled_entry = None
    if agent.get("entry") is not None:
        runtime = config.prepare(
            config.agent_id or "validation-preview",
            host_home=home,
            user_id=user_id,
            env_file=env_file,
        )
        selected = runtime.model_display_alias
        compiled_entry = runtime.compiled_entry
    public = []
    for alias, settings in models.items():
        if (
            not isinstance(settings, dict)
            or not isinstance(settings.get("name"), str)
            or not settings["name"].strip()
        ):
            raise ValueError("Invalid model name")
        public.append({"id": alias, "name": public_model_label(settings["name"], environment)})
    return {
        "selected": selected,
        "models": public,
        "modelSelectable": compiled_entry is None,
        "compiledEntry": compiled_entry,
    }


class ValidationError_(ValueError):
    def __init__(self, code, message, diagnostics=None):
        super().__init__(message)
        self.code = code
        self.diagnostics = diagnostics or []


def _contained(path):
    value = PurePosixPath(path)
    if (
        value.is_absolute()
        or "\\" in path
        or any(part in {"..", ".", ""} for part in path.split("/"))
    ):
        raise ValidationError_(422, "插件声明引用了插件根之外的路径: " + path)
    return value.as_posix()


def _spec_errors(exc):
    return [
        {"path": ".".join(map(str, item["loc"])), "message": item["msg"]}
        for item in exc.errors(include_input=False, include_context=False, include_url=False)
    ]


def _validate_plugin_package(files, home, env_file):
    declarations = [path for path in files if path == ".plugin.yaml"]
    if not declarations:
        raise ValidationError_(422, "插件包根目录必须包含 .plugin.yaml")
    nested = [path for path in files if path.endswith("/.plugin.yaml")]
    if nested:
        raise ValidationError_(422, "插件包只能包含一个根 .plugin.yaml: " + nested[0])
    try:
        raw = parse_yaml(files[".plugin.yaml"])
    except (ValueError, TypeError) as exc:
        raise ValidationError_(422, str(exc)) from None
    dotenv = selected_env_path(home, env_file)
    env = load_env((dotenv,), env_file=env_file).values
    raw = _structural_fields(raw, home, env, dotenv)
    identifier = raw["id"]
    if identifier in RESERVED_PLUGIN_IDS:
        raise ValidationError_(403, "插件 ID 为保留名: " + str(identifier))
    try:
        spec = PluginSpec.model_validate(raw)
    except ValidationError as exc:
        raise ValidationError_(422, "插件声明未通过 Schema v3 校验", _spec_errors(exc)) from None

    def require(path, label):
        target = _contained(path)
        if target not in files:
            raise ValidationError_(422, f"缺少{label}: {target}")
        return target

    if spec.system_prompt_file:
        require(spec.system_prompt_file, "插件文件")
    for tool in spec.tools.values():
        require(tool.entrypoint.partition(":")[0], "工具入口")
    for path in spec.subagents:
        target = require(path, "子 Agent 声明")
        try:
            from dataagent.config.declarations import SubAgentSpec

            sub = SubAgentSpec.model_validate(parse_yaml(files[target]))
        except (ValidationError, ValueError) as exc:
            raise ValidationError_(422, f"子 Agent 声明无效: {target}") from exc
        for reference in (sub.system_prompt_file, sub.description_file):
            if reference:
                require(reference, "子 Agent 文件")
        if getattr(sub, "kind", None) == "compiled":
            require(sub.entrypoint.partition(":")[0], "子 Agent 入口")
    for folder in spec.skills:
        prefix = _contained(folder) + "/"
        if not any(path.startswith(prefix) and path.endswith("/SKILL.md") for path in files):
            raise ValidationError_(422, "插件 Skill 目录缺少 SKILL.md: " + prefix)
    if spec.state:
        require(spec.state.schema_ref.partition(":")[0], "Plugin State 文件")
    for path, content in files.items():
        if path.endswith(".py"):
            try:
                ast.parse(content, filename=path)
            except SyntaxError as exc:
                raise ValidationError_(
                    422, f"Python 语法错误: {path}:{exc.lineno}: {exc.msg}"
                ) from None
    return {"id": identifier, "tools": len(spec.tools), "skills": len(spec.skills)}


def validate_plugin_package(files, *, home, env_file=None):
    """Validate uploaded declarations and references without importing plugin code."""
    try:
        for path in files:
            _contained(path)
        preview = _validate_plugin_package(files, home, env_file)
        return {"valid": True, "diagnostics": [], "preview": preview}
    except ConfigurationFieldError as exc:
        return {"valid": False, "diagnostics": [{"path": ".plugin.yaml", "message": str(exc)}]}
    except (ValidationError_, ValueError, TypeError, OSError) as exc:
        if "$env{" in (files.get(".plugin.yaml") or ""):
            return {
                "valid": False,
                "diagnostics": [{"path": ".plugin.yaml", "message": "插件声明或环境变量无效"}],
            }
        return {
            "valid": False,
            "diagnostics": getattr(exc, "diagnostics", [])
            or [{"path": ".plugin.yaml", "message": str(exc)}],
        }
