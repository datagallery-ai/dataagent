"""The single startup entry shared by hosts and the SDK: LaunchOptions in, PreparedRuntime out.

Order is fixed: Home → (optional) Home initialization → effective environment → configuration →
read-only inputs → extension locations. Nothing here
touches a terminal, HTTP, LangChain or plugin code.
"""

from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

from dataagent.bootstrap.config_files import (
    ENV_REFERENCE,
    ConfigSource,
    ConfigurationFieldError,
    ConfigurationLoadError,
    Layer,
    _load_layer,
    expand_env,
    freeze,
    load_layers,
    merge,
)
from dataagent.bootstrap.discovery import locate_extensions
from dataagent.bootstrap.environment import load_env, selected_env_path
from dataagent.bootstrap.mcp import load_mcp_config
from dataagent.bootstrap.options import LaunchOptions
from dataagent.bootstrap.paths import (
    RuntimePaths,
    WorkspaceInput,
    absolute,
    directory,
    find_session_binding,
    home_path,
    initialize_home,
    opaque_id,
    session_root,
)
from dataagent.bootstrap.runtime import PreparedRuntime, StartupReport
from dataagent.config.plugins import contained_path, resolve_plugins
from dataagent.config.settings import ServerSettings
from dataagent.config.strict_yaml import check_yaml_path, read_yaml


class SandboxPolicyError(ConfigurationLoadError):
    """Fixed deployment policy diagnostics safe to return during registration."""


def prepare_runtime(
    options: LaunchOptions | None = None, *, preview_home: bool = False
) -> PreparedRuntime:
    """Prepare effective configuration and declarations without executing plugin Python code."""
    options = options or LaunchOptions()
    # Step1. Resolve launch inputs; Home initialization is the only optional write here.
    user_id = opaque_id(options.user_id, "user id")
    if options.session_id is not None:
        opaque_id(options.session_id, "session id")
    cwd = directory(absolute(options.cwd, Path.cwd()), required=True)
    home = home_path(cwd)
    if options.init_home:
        initialize_home(home, initialize_config=options.config is None)

    cli_config = _explicit_file(options.config, cwd)
    env_file = _explicit_file(options.env_file, cwd)
    dotenv = selected_env_path(home, env_file)
    environment = load_env(() if env_file is not None else (dotenv,), env_file)
    layers = load_layers(
        home, environment.values, cli_config, dotenv=dotenv, preview_home=preview_home
    )
    runtime, _ = _prepare_layers(
        home, user_id, options.session_id, layers, environment, dotenv, env_file, cli_config
    )
    return runtime


def _prepare_layers(
    home,
    user_id,
    session_id,
    layers,
    environment,
    dotenv,
    env_file,
    cli_config,
    *,
    registered=False,
):
    settings = merge(layers)

    # The deployment grants permission. Only the instance chooses its backend.
    allowed = environment.values.get("DATAAGENT_SANDBOX_ENABLED", "false").strip().lower()
    if allowed not in {"true", "false"}:
        raise SandboxPolicyError("DATAAGENT_SANDBOX_ENABLED must be true or false")
    if settings.dataagent.sandbox.enabled and allowed != "true":
        raise SandboxPolicyError(
            "dataagent.sandbox.enabled requires DATAAGENT_SANDBOX_ENABLED=true in the service process"
        )

    # Step2. Defaults come from YAML; opening an existing session reads its saved binding.
    workspaces = tuple(
        WorkspaceInput(item.name, item.path) for item in settings.dataagent.input_workspaces
    )
    if session_id is not None:
        binding = find_session_binding(session_root(home, user_id, session_id))
        if binding is None or binding.user_id != user_id or binding.thread_id != session_id:
            raise ValueError(
                f"Session {session_id} does not belong to user {user_id}. "
                "Choose one of this user's sessions or start a new one."
            )
    try:
        paths = RuntimePaths.resolve(
            home,
            workspaces,
            user_id=user_id,
            output_root=settings.dataagent.output_root,
            sandbox_enabled=settings.dataagent.sandbox.enabled,
        )
    except (ValueError, OSError):
        if registered:
            raise ConfigurationFieldError(
                "Invalid instance paths", "dataagent.input_workspaces or dataagent.output_root"
            ) from None
        raise

    if paths.sandbox_enabled:
        private_files = (home / "config.yaml", home / ".env", dotenv, cli_config)
        paths = replace(paths, private_files=tuple(dict.fromkeys(p for p in private_files if p)))

    # Step3. Ordinary agents share automatic Home Skills and MCP. Only local
    # configurations can register source-bound Hooks.
    include_home = not registered or settings.dataagent.entry is None
    if include_home:
        directory(home / "skills")
    if not registered:
        directory(home / "hooks")
    directory(home / "plugins")
    settings, extensions, plugin_origins, plugin_sources, selected = _configure_extensions(
        paths,
        layers,
        settings,
        environment.values,
        dotenv,
        include_home=include_home,
        registered=registered,
    )

    # Step4. Keep applied configuration sources visible in the returned PreparedRuntime.
    applied = {layer.scope for layer in layers}
    configs = [] if registered else [ConfigSource("user", home / "config.yaml", "user" in applied)]
    if cli_config is not None:
        configs.append(ConfigSource("cli", cli_config, True))
    report = StartupReport(
        configs=(*plugin_sources, *configs),
        plugin_origins=plugin_origins,
        env_file=env_file,
    )
    # Retain only model-referenced values, not the entire process environment. Resolve
    # secondary models on first use without rereading dotenv or changing os.environ.
    model_name_sources = {
        alias: fields["name"]
        for layer in layers
        for alias, fields in layer.data.get("models", {}).items()
        if "name" in fields
    }
    model_environment = MappingProxyType(
        {
            name: environment.values[name]
            for alias, model in settings.models.items()
            for value in (
                model_name_sources.get(alias, model.name),
                model.base_url,
                model.api_key.get_secret_value(),
            )
            for name in ENV_REFERENCE.findall(value)
            if name in environment.values
        }
    )
    runtime = PreparedRuntime(
        settings=settings,
        paths=paths,
        report=report,
        extensions=extensions,
        model_environment=model_environment,
        model_name_sources=MappingProxyType(model_name_sources),
        a2a_auth_token=environment.values.get("DATAAGENT_A2A_AUTH_TOKEN", "").strip() or None,
    )
    return runtime, selected


def refresh_extensions(runtime: PreparedRuntime) -> PreparedRuntime:
    """Reread extension declarations; retain the host's model, paths and launch policy.

    Pure preparation only. Hosts validate/compile the candidate before publishing it.
    The original Home and explicit configuration/env-file paths remain authoritative.
    """

    if runtime.refresh_registered is not None:
        fresh = runtime.refresh_registered()
        previous, entry = runtime.plugin_entry, fresh.plugin_entry
        if previous is not None and (entry is None or entry.kind != previous.kind):
            raise ValueError("A loaded instance cannot change its plugin entry kind")
        if previous is not None and entry is not None and entry.manifest.id != previous.manifest.id:
            raise ValueError("A loaded instance cannot change its plugin entry owner")
        if runtime.settings.dataagent.entry != fresh.settings.dataagent.entry:
            raise ValueError("A loaded instance cannot change its configured entry")
        return replace(
            runtime,
            settings=runtime.settings.model_copy(update={"plugins": fresh.settings.plugins}),
            extensions=fresh.extensions,
            report=fresh.report,
            plugin_entry=entry,
        )
    home = runtime.paths.home
    cli_config = next((item.path for item in runtime.report.configs if item.scope == "cli"), None)
    env_file = runtime.report.env_file
    dotenv = selected_env_path(home, env_file)
    environment = load_env(() if env_file is not None else (dotenv,), env_file)
    layers = load_layers(home, environment.values, cli_config, dotenv=dotenv)
    loaded = merge(layers)
    settings = runtime.settings.model_copy(
        update={
            "plugins": loaded.plugins,
            "a2a": loaded.a2a,
            "dataagent": runtime.settings.dataagent.model_copy(
                update={"hooks": loaded.dataagent.hooks}
            ),
        }
    )
    settings, extensions, origins, plugin_sources, _ = _configure_extensions(
        runtime.paths,
        layers,
        settings,
        environment.values,
        dotenv,
        include_home=runtime.extensions.include_home,
    )
    applied = {layer.scope for layer in layers}
    report = replace(
        runtime.report,
        plugin_origins=origins,
        configs=(
            *plugin_sources,
            *(
                replace(item, applied=item.scope in applied)
                for item in runtime.report.configs
                if item.scope != "plugin"
            ),
        ),
    )
    return replace(runtime, settings=settings, extensions=extensions, report=report)


def server_listen(options: LaunchOptions | None = None) -> tuple[str, int]:
    """Listen address of the selected config file, usable when prepare_runtime fails.

    Reads only the `server` section of `options.config` or Home `config.yaml` and expands
    `$env{NAME}` with the same environment as prepare_runtime. Invalid configuration is never replaced with defaults.
    """
    options = options or LaunchOptions()
    cwd = absolute(options.cwd, Path.cwd())
    home = home_path(cwd)
    path = _explicit_file(options.config, cwd) or home / "config.yaml"
    if options.config is None and not path.exists():
        return ServerSettings().host, ServerSettings().port
    raw = read_yaml(path)
    env_file = _explicit_file(options.env_file, cwd)
    dotenv = selected_env_path(home, env_file)
    environment = load_env(() if env_file is not None else (dotenv,), env_file)
    section = expand_env(
        raw.get("server", {}),
        environment.values,
        source=path,
        home=home,
        location=("server",),
        dotenv=dotenv,
    )
    server = ServerSettings.model_validate(section)
    return server.host, server.port


def _explicit_file(value, cwd: Path) -> Path | None:
    if value is None:
        return None
    return absolute(value, cwd)


def _configure_extensions(
    paths, layers, settings, environment, dotenv, *, include_home, registered=False
):
    try:
        settings, locations, origins, sources, selected = _configure_plugins(
            paths, layers, settings, environment, dotenv, include_home=include_home
        )
    except (ValueError, OSError):
        if registered:
            raise ConfigurationFieldError("Invalid preinstalled plugin", "plugins") from None
        raise
    mcp_roots = tuple(
        dict.fromkeys(
            root.resolve()
            for root in (*locations.plugin_roots, *settings.plugins.paths)
            if root.name in settings.plugins.enabled
        )
    )
    locations = replace(
        locations,
        mcp_servers=load_mcp_config(
            paths.home, mcp_roots, environment, dotenv=dotenv, include_home=locations.include_home
        ),
    )
    return settings, locations, origins, sources, selected


def _configure_plugins(paths, layers, settings, environment, dotenv, *, include_home):
    candidates, _ = locate_extensions(paths, layers, settings, include_home=include_home)
    selected = resolve_plugins(settings.plugins, candidates.plugin_roots)
    defaults = []
    for root, spec in selected:
        if spec.params:
            source = contained_path(root, ".plugin.yaml")
            params = expand_env(
                spec.params,
                environment,
                source=source,
                home=paths.home,
                location=("params",),
                dotenv=dotenv,
            )
            defaults.append(
                Layer(
                    scope="plugin",
                    path=source,
                    data=freeze({"plugins": {"config": {spec.id: params}}}),
                    env=environment,
                    home=paths.home,
                    base_dir=root,
                    dotenv=dotenv,
                )
            )
        if spec.defaults_file is not None:
            check_yaml_path(Path(spec.defaults_file))
            layer = _load_layer(
                "plugin",
                contained_path(root, spec.defaults_file),
                env=environment,
                home=paths.home,
                dotenv=dotenv,
            )
            defaults.append(replace(layer, base_dir=root))
    combined = (*defaults, *layers)
    effective = merge(combined)
    # Refresh only replaces plugin settings; host models, input paths and policy stay fixed.
    plugins = effective.plugins.model_copy(
        update={"enabled": tuple(spec.id for _, spec in selected)}
    )
    settings = settings.model_copy(update={"plugins": plugins})
    locations, origins = locate_extensions(paths, combined, settings, include_home=include_home)
    sources = tuple(ConfigSource("plugin", layer.path, True) for layer in defaults)
    return settings, locations, origins, sources, selected
