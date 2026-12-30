import pytest

from dataagent import LaunchOptions, cli, prepare_runtime
from dataagent.bootstrap.discovery import extension_revision
from dataagent.bootstrap.startup import refresh_extensions
from dataagent.host import InstanceConfigError, parse_instance_config

YAML = """agentId: alpha
models:
  primary: {name: test, base_url: 'http://localhost', api_key: test}
"""
REGISTERED = YAML + "dataagent: {entry: worker}\n"
AUTOMATIC = YAML.split("\n", 1)[1]


def prepare(content, home, *, user_id="default", agent_id=None):
    config = parse_instance_config(content)
    return config.prepare(config.agent_id or agent_id, host_home=home, user_id=user_id)


def test_empty_runtime_skips_default_preparation(monkeypatch, tmp_path):
    monkeypatch.setenv("DATAAGENT_HOME", str(tmp_path))
    env_file = tmp_path / "chosen.env"
    env_file.write_text("RUNTIME_PORT=9011\n")
    (tmp_path / "config.yaml").write_text('server: {port: "$env{RUNTIME_PORT}"}\n')
    monkeypatch.setattr(cli, "_prepare", lambda args: pytest.fail("prepared implicit agent"))
    calls = []
    monkeypatch.setattr(cli, "run_runtime", lambda *args, **kw: calls.append((args, kw)) or 0)
    args = ["runtime", "--user", "alice", "--env-file", str(env_file)]
    assert cli.main(args) == 0
    assert calls == [
        (
            ("127.0.0.1", 8790),
            {
                "host_home": tmp_path,
                "user_id": "alice",
                "env_file": env_file,
            },
        )
    ]


@pytest.mark.parametrize(
    "args,config,expected",
    [
        ([], None, ("127.0.0.1", 8790)),
        (["--host", "localhost", "--port", "9012"], None, ("localhost", 9012)),
        (["--host", "[::1]", "--port", "9014"], "invalid: [", ("::1", 9014)),
        ([], "invalid: [", ("127.0.0.1", 8790)),
        (["--port", "9015"], "server: {host: localhost, port: 9000}", ("127.0.0.1", 9015)),
        (["--host", "localhost"], "server: {port: 9016}", ("localhost", 8790)),
    ],
)
def test_runtime_listener_ignores_home_config(monkeypatch, tmp_path, args, config, expected):
    monkeypatch.setenv("DATAAGENT_HOME", str(tmp_path))
    if config:
        (tmp_path / "config.yaml").write_text(config)
    calls = []
    monkeypatch.setattr(cli, "run_runtime", lambda *addr, **kw: calls.append(addr) or 0)
    assert cli.main(["runtime", *args]) == 0
    assert calls == [expected]


@pytest.mark.parametrize("content", [None, 'BROKEN="unterminated\n'])
def test_runtime_rejects_invalid_explicit_env_file(monkeypatch, tmp_path, content, capsys):
    monkeypatch.setenv("DATAAGENT_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text("server: {port: 9011}\n")
    env_file = tmp_path / "invalid.env"
    if content is not None:
        env_file.write_text(content)
    monkeypatch.setattr(cli, "run_runtime", lambda *a, **kw: pytest.fail("started runtime"))
    args = ["runtime", "--host", "127.0.0.1", "--port", "8790", "--env-file", str(env_file)]
    assert cli.main(args) == 1
    assert env_file.name in capsys.readouterr().err


@pytest.mark.parametrize(
    "args,reason",
    [
        (["--port", "0"], "greater_than_equal"),
        (["--port", "65536"], "less_than_equal"),
        (["--host", "bad/host"], "bind address"),
    ],
)
def test_runtime_listener_rejects_invalid_overrides(monkeypatch, args, reason, capsys):
    monkeypatch.setattr(cli, "run_runtime", lambda *a, **kw: pytest.fail("invalid listener"))
    assert cli.main(["runtime", *args]) == 1
    assert reason in capsys.readouterr().err


@pytest.mark.parametrize(
    "args",
    [
        ["serve", "--multi-agent"],
        ["runtime", "--reload"],
        ["runtime", "--config", "instance.yaml"],
        ["runtime", "--session", "some-thread"],
        ["runtime", "--stdio-ready"],
    ],
)
def test_runtime_and_serve_only_accept_their_own_options(args, monkeypatch):
    monkeypatch.setattr(cli, "serve", lambda *args, **kw: pytest.fail("accepted old option"))
    with pytest.raises(SystemExit, match="2"):
        cli.main(args)


def test_registration_refresh_keeps_yaml_and_ignores_home_extensions(tmp_path):
    (tmp_path / ".mcp.yaml").write_text("invalid")
    (tmp_path / "config.yaml").write_text("invalid")
    (tmp_path / "input").mkdir()
    content = YAML + "dataagent: {entry: worker, input_workspaces: [{name: docs, path: input}]}\n"
    runtime = prepare(content, tmp_path, user_id="alice")
    assert parse_instance_config(content) == parse_instance_config("# resubmitted\n" + content)
    assert runtime.paths.workspaces[0].path == tmp_path / "input"
    assert runtime.extensions.skill_sources == ()
    assert runtime.extensions.mcp_servers == {}
    refreshed = refresh_extensions(runtime)
    assert refreshed.model_name == "test" and refreshed.extensions == runtime.extensions


@pytest.mark.parametrize("entry", ["", "dataagent: {entry: null}\n"])
def test_ordinary_registration_shares_serve_home_extensions(tmp_path, entry):
    home = tmp_path / "home"
    skill = home / "skills/notes/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: notes\ndescription: Test skill\n---\nUse these notes.\n")
    mcp = home / ".mcp.yaml"
    mcp.write_text("mcpServers: {local: {command: ./serve-mcp}}\n")
    home_config = home / "config.yaml"
    home_config.write_text("not a valid product config")
    source = tmp_path / "serve.yaml"
    source.write_text(AUTOMATIC + entry)

    served = prepare_runtime(LaunchOptions(config=source))
    registered = prepare(AUTOMATIC + entry, home, agent_id="instance-a")
    assert registered.plugin_entry is None
    assert registered.settings == served.settings
    assert registered.extensions == served.extensions
    assert registered.extensions.skill_sources == ((str(home / "skills"), "User"),)
    connection = registered.extensions.mcp_servers["mcp__user__local"]
    assert connection["command"] == str(home / "serve-mcp")
    assert all(item.path != home_config for item in registered.report.configs)

    revision = extension_revision(registered)
    home_config.write_text("still invalid")
    assert extension_revision(registered) == revision

    skill.unlink()
    assert extension_revision(registered) != revision
    refreshed = refresh_extensions(registered)
    assert refreshed.extensions.skill_sources == ()
    assert refreshed.extensions == refresh_extensions(served).extensions

    revision = extension_revision(refreshed)
    mcp.write_text("mcpServers: {local: {command: ./updated-mcp}}\n")
    assert extension_revision(refreshed) != revision
    refreshed = refresh_extensions(refreshed)
    assert refreshed.extensions.mcp_servers["mcp__user__local"]["command"] == str(
        home / "updated-mcp"
    )
    assert refreshed.extensions == refresh_extensions(served).extensions
    assert refreshed.paths == registered.paths


@pytest.mark.parametrize(
    "content",
    [
        REGISTERED + "plugins: {paths: [/tmp/injected]}",
        REGISTERED + "plugins: {paths: ['$env{DG_RUNTIME_ROOT}/builds/../plugins/echo']}",
        REGISTERED + "plugins: {paths: ['$env{DG_RUNTIME_ROOT}/builds/build-1/plugins/../echo']}",
        REGISTERED + "plugins: {paths: ['$env{OTHER_ROOT}/builds/build-1/plugins/echo']}",
        REGISTERED + "plugins: {paths: ['$env{DATAAGENT_HOME}/plugins/../echo']}",
        REGISTERED + "plugins: {paths: ['$env{DATAAGENT_HOME}/plugins/echo/extra']}",
        REGISTERED + "plugins: {paths: ['$env{OTHER_HOME}/plugins/echo']}",
        YAML
        + "dataagent: {entry: worker, hooks: [{event: before_agent, entrypoint: 'hook.py:run'}]}",
    ],
)
def test_registration_requires_preinstalled_extensions(tmp_path, content):
    with pytest.raises(ValueError, match="preinstalled"):
        prepare(content, tmp_path)


def test_registration_accepts_plugin_paths_inside_build_packages(tmp_path, monkeypatch):
    runtime_root = tmp_path / "runtime"
    plugin = runtime_root / "builds" / "build-1" / "plugins" / "echo"
    plugin.mkdir(parents=True)
    (plugin / ".plugin.yaml").write_text("id: echo\nsystem_prompt_file: role.md\n")
    (plugin / "role.md").write_text("Build-packaged role.")
    monkeypatch.setenv("DG_RUNTIME_ROOT", str(runtime_root))
    content = AUTOMATIC + (
        "plugins:\n"
        "  enabled: [echo]\n"
        "  paths:\n"
        "    - '$env{DG_RUNTIME_ROOT}/builds/build-1/plugins/echo'\n"
    )
    runtime = prepare(content, tmp_path, agent_id="instance-a")
    assert runtime.settings.plugins.enabled == ("echo",)
    assert runtime.settings.plugins.paths == (plugin.resolve(),)


def test_registration_accepts_plugin_paths_inside_runtime_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    plugin = home / "plugins" / "echo"
    plugin.mkdir(parents=True)
    (plugin / ".plugin.yaml").write_text("id: echo\nsystem_prompt_file: role.md\n")
    (plugin / "role.md").write_text("Home-packaged role.")
    monkeypatch.setenv("DATAAGENT_HOME", str(home))
    content = AUTOMATIC + (
        "plugins:\n  enabled: [echo]\n  paths:\n    - '$env{DATAAGENT_HOME}/plugins/echo'\n"
    )
    runtime = prepare(content, home, agent_id="instance-a")
    assert runtime.settings.plugins.enabled == ("echo",)
    assert runtime.settings.plugins.paths == (plugin.resolve(),)


@pytest.mark.parametrize("kind", ["named", "compiled", "manifest"])
def test_home_only_changes_do_not_refresh_independent_agent(tmp_path, kind):
    owner = "package" if kind == "named" else "worker"
    package = tmp_path / "plugins" / owner
    package.mkdir(parents=True)
    manifest = package / ".plugin.yaml"
    if kind == "manifest":
        manifest.write_text(f"id: {owner}\nsystem_prompt_file: role.md\n")
        (package / "role.md").write_text("An independent role.")
    else:
        manifest.write_text(f"id: {owner}\nsubagents: [entry.yaml]\n")
        (package / "entry.yaml").write_text(
            "kind: compiled\nname: worker\ndescription: Test\nentrypoint: agent.py:build\n"
        )
    content = REGISTERED if kind == "named" else AUTOMATIC + "dataagent: {entry: worker}\n"
    content += f"plugins: {{enabled: [{owner}]}}\n"
    skill = tmp_path / "skills/notes/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: notes\ndescription: Test skill\n---\nUse these notes.\n")
    (tmp_path / ".mcp.yaml").write_text("invalid")

    runtime = prepare(content, tmp_path, agent_id="instance-a")
    assert runtime.settings.dataagent.entry == "worker"
    assert runtime.extensions.skill_sources == ()
    assert runtime.extensions.mcp_servers == {}
    first = extension_revision(runtime)
    (tmp_path / ".mcp.yaml").write_text("mcpServers: {local: {command: ./serve-mcp}}\n")
    skill.unlink()
    (tmp_path / "config.yaml").write_text("invalid")
    assert extension_revision(runtime) == first
    assert refresh_extensions(runtime).extensions == runtime.extensions


def test_reload_rebuilds_ordinary_serve(monkeypatch):
    import json

    import dataagent.server.app as app

    argv = ["serve", "--user", "alice", "--env-file", "chosen.env", "--reload"]
    monkeypatch.setenv("DATAAGENT_SERVE_ARGV", json.dumps(argv))
    monkeypatch.setenv("DATAAGENT_INSTANCE_ID", "serve-reload-test")
    monkeypatch.setattr(cli, "configure_logging", lambda *args: None)
    prepared = object()

    def prepare(options):
        assert (options.command, options.user, options.env_file) == ("serve", "alice", "chosen.env")
        return prepared

    monkeypatch.setattr(cli, "_prepare", prepare)
    monkeypatch.setattr(
        app,
        "create_app",
        lambda runtime, *, instance_id, home_locked: (runtime, instance_id, home_locked),
    )
    assert cli.reload_app() == (prepared, "serve-reload-test", True)


@pytest.mark.parametrize(
    "agent", ["", "dataagent: {}", "dataagent: {entry: null}", "dataagent: {entry: '   '}"]
)
def test_registration_requires_explicit_entry(tmp_path, agent):
    with pytest.raises(InstanceConfigError, match="entry"):
        prepare(YAML + agent, tmp_path)


def test_registration_rejects_managed_role(tmp_path):
    with pytest.raises(InstanceConfigError):
        prepare(YAML + "dataagent: {entry: worker, role: {}}", tmp_path)


@pytest.mark.parametrize(
    "resources",
    [
        "system_prompt_file: private-marker",
        "skills: [private-marker]",
        "tools: {private-marker: {entrypoint: 'private-marker.py:tool'}}",
    ],
)
def test_registration_rejects_submitted_root_resources(tmp_path, resources):
    with pytest.raises(InstanceConfigError, match="preinstalled plugin") as exc:
        prepare(AUTOMATIC + f"dataagent: {{{resources}}}", tmp_path, agent_id="instance-a")
    assert "private-marker" not in str(exc.value)


def test_registration_accepts_legacy_empty_root_resource_fields(tmp_path):
    content = AUTOMATIC + "dataagent: {system_prompt_file: null, skills: [], tools: {}}"
    config = parse_instance_config(content)
    runtime = config.prepare("instance-a", host_home=tmp_path, user_id="default")
    assert runtime.settings.dataagent.entry is None
    assert config.raw["dataagent"] == {"system_prompt_file": None, "skills": [], "tools": {}}


@pytest.mark.parametrize("content", [AUTOMATIC, REGISTERED])
def test_registration_accepts_serve_listener_settings_with_timeout(tmp_path, content):
    content += "server: {host: '[::1]', port: 9900, run_timeout_seconds: 42}\n"
    settings = prepare(content, tmp_path, agent_id="instance-a").settings.server
    assert (settings.host, settings.port, settings.run_timeout_seconds) == ("::1", 9900, 42)


@pytest.mark.parametrize(
    "content,field",
    [
        (REGISTERED + "plugins: {enabled: [private-marker]}", "plugins"),
        (REGISTERED + "private-marker: 1", "configuration"),
        (REGISTERED.replace("api_key: test", "api_key: {private-marker: 3}"), "api_key"),
        (REGISTERED + "server: {host: 'private-marker /path'}", "server.host"),
        (REGISTERED + "server: {port: 65536}", "server.port"),
        (REGISTERED + "server: {run_timeout_seconds: 0}", "server.run_timeout_seconds"),
        (
            YAML
            + "dataagent: {entry: worker, input_workspaces: [{name: data, path: private-marker}]}",
            "input_workspaces",
        ),
        (YAML + "private-marker: [", "registration"),
        (YAML + "1: private-marker", "registration"),
    ],
)
def test_invalid_registration_only_reports_safe_field_names(tmp_path, content, field):
    with pytest.raises(InstanceConfigError) as exc:
        prepare(content, tmp_path)
    assert field in str(exc.value)
    assert "private-marker" not in str(exc.value)


def test_installed_plugins_survive_refresh_without_home_skills(tmp_path):
    (tmp_path / "skills").write_text("invalid and unrelated")
    plugin = tmp_path / "plugins" / "echo"
    plugin.mkdir(parents=True)
    manifest = plugin / ".plugin.yaml"
    manifest.write_text("id: echo\nparams: {version: 1}")
    content = REGISTERED + "plugins: {enabled: [echo]}"
    runtime = prepare(content, tmp_path)
    assert runtime.plugin_params()["echo"]["version"] == 1
    manifest.write_text("id: echo\nparams: {version: 2}")
    assert refresh_extensions(runtime).plugin_params()["echo"]["version"] == 2


def test_plugin_entry_owner_checked_when_extensions_refresh(tmp_path):
    content = REGISTERED.split("\n", 1)[1] + "plugins: {enabled: [worker]}\n"
    package = tmp_path / "plugins/worker"
    package.mkdir(parents=True)
    (package / ".plugin.yaml").write_text("id: worker\nsubagents: [entry.yaml]\n")
    declaration = "kind: compiled\nname: worker\ndescription: Test\nentrypoint: agent.py:build\n"
    (package / "entry.yaml").write_text(declaration)
    runtime = prepare(content, tmp_path, agent_id="instance-a")
    assert runtime.settings.dataagent.entry == "worker"

    dependency = tmp_path / "plugins/dependency"
    dependency.mkdir()
    (dependency / ".plugin.yaml").write_text("id: dependency\nsubagents: [entry.yaml]\n")
    (dependency / "entry.yaml").write_text(declaration)
    (package / ".plugin.yaml").write_text("id: worker\nrequires: [dependency]\n")
    with pytest.raises(InstanceConfigError, match="own same-name compiled entry"):
        refresh_extensions(runtime)

    (package / ".plugin.yaml").write_text("id: worker\nsystem_prompt_file: role.md\n")
    (package / "role.md").write_text("A manifest role.")
    with pytest.raises(ValueError, match="cannot change its plugin entry kind"):
        refresh_extensions(runtime)

    manifest_runtime = prepare(content, tmp_path, agent_id="instance-b")
    (package / ".plugin.yaml").write_text("id: worker\nsubagents: [entry.yaml]\n")
    with pytest.raises(ValueError, match="cannot change its plugin entry kind"):
        refresh_extensions(manifest_runtime)


def test_environment_refresh_cannot_change_owner_to_another_manifest(tmp_path, monkeypatch):
    for owner in ("first", "second"):
        package = tmp_path / "plugins" / owner
        package.mkdir(parents=True)
        (package / ".plugin.yaml").write_text(f"id: {owner}\nsystem_prompt_file: role.md\n")
        (package / "role.md").write_text("Independent role.")
    content = YAML.split("\n", 1)[1] + (
        'dataagent: {entry: "$env{TEST_ENTRY_OWNER}"}\n'
        'plugins: {enabled: ["$env{TEST_ENTRY_OWNER}"]}\n'
    )
    monkeypatch.setenv("TEST_ENTRY_OWNER", "first")
    runtime = prepare(content, tmp_path, agent_id="instance")
    assert runtime.plugin_entry.manifest.id == "first"
    monkeypatch.setenv("TEST_ENTRY_OWNER", "second")
    with pytest.raises(ValueError, match="cannot change its plugin entry owner"):
        refresh_extensions(runtime)


def test_serve_explicit_config_preserves_config_relative_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAAGENT_HOME", str(tmp_path / "home"))
    config_dir = tmp_path / "configs"
    (config_dir / "inputs").mkdir(parents=True)
    config = config_dir / "default.yaml"
    config.write_text(
        YAML.split("\n", 1)[1]
        + "server: {host: localhost, port: 9012}\n"
        + "dataagent: {input_workspaces: [{name: inputs, path: inputs}]}"
    )
    calls = []
    monkeypatch.setattr(cli, "serve", lambda *args, **kw: calls.append((args, kw)) or 0)
    assert cli.main(["serve", "--config", str(config)]) == 0
    (runtime, host, port), options = calls.pop()
    assert (host, port) == ("localhost", 9012)
    assert runtime.settings.dataagent.entry is None
    assert runtime.paths.agent_id is None
    assert runtime.paths.workspaces[0].path == config_dir / "inputs"
    assert runtime.paths.home == tmp_path / "home"
    assert options == {"stdio_ready": False}


def test_empty_host_rejects_invalid_user(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAAGENT_HOME", str(tmp_path))
    monkeypatch.setattr(cli, "run_runtime", lambda *args, **kw: pytest.fail("accepted user"))
    assert cli.main(["runtime", "--user", "../alice"]) == 1


def test_cli_keeps_single_and_multi_agent_sessions_separate(tmp_path, monkeypatch):
    config = tmp_path / "default.yaml"
    config.write_text(YAML.split("\n", 1)[1])
    runtime = prepare_runtime(LaunchOptions(config=config))
    paths = runtime.paths.for_instance("dataagent")
    runtime.paths.open_session("standalone", create=True)
    paths.open_session("default-thread", create=True)
    runtime.paths.for_instance("worker").open_session("worker-thread", create=True)
    monkeypatch.setattr(cli, "serve", lambda runtime, *args, **kw: 0 if runtime else 1)
    assert cli.main(["serve", "--config", str(config), "--session", "standalone"]) == 0
    assert cli.main(["serve", "--config", str(config), "--session", "default-thread"]) == 1
    assert cli.main(["serve", "--config", str(config), "--session", "worker-thread"]) == 1


def test_concurrent_plugin_loads_keep_sibling_imports_local(tmp_path, monkeypatch):
    import sys
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from types import ModuleType

    from dataagent.extensions.loading import PythonLoader

    gate = ModuleType("_dataagent_runtime_test_gate")
    gate.first_entered = Event()
    gate.first_imported = Event()
    gate.second_imported = Event()
    monkeypatch.setitem(sys.modules, gate.__name__, gate)
    first = tmp_path / "first"
    second = tmp_path / "second"
    for root in (first, second):
        root.mkdir()
        (root / "_dataagent_runtime_test_sibling.py").write_text(f"label = {root.name!r}")
    (first / "entry.py").write_text(
        "import _dataagent_runtime_test_gate as gate\n"
        "gate.first_entered.set()\n"
        "gate.second_imported.wait(1)\n"
        "from _dataagent_runtime_test_sibling import label\n"
        "gate.first_imported.set()\n"
    )
    (second / "entry.py").write_text(
        "import _dataagent_runtime_test_gate as gate\n"
        "from _dataagent_runtime_test_sibling import label\n"
        "gate.second_imported.set()\n"
        "gate.first_imported.wait(5)\n"
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        left = pool.submit(PythonLoader().load, first, "entry.py:label")
        assert gate.first_entered.wait(5)
        right = pool.submit(PythonLoader().load, second, "entry.py:label")
        assert (left.result(timeout=5), right.result(timeout=5)) == ("first", "second")


@pytest.mark.parametrize(
    "suffix, error",
    [
        ("schema_version: 4", "schema_version 4 is no longer supported"),
        ("plugins: {config: {}}", "plugins.config was removed"),
        ("plugins: {config: {echo: {version: 1}}}", "plugins.config was removed"),
    ],
)
def test_registration_rejects_legacy_configuration_with_migration_error(tmp_path, suffix, error):
    with pytest.raises(InstanceConfigError, match=error):
        prepare(REGISTERED + suffix, tmp_path)


def test_compiled_workflow_selects_its_own_model_independently_of_root(tmp_path):
    import json
    from pathlib import Path

    from conftest import ScriptedModel

    from dataagent import SubagentServices
    from dataagent.bootstrap.authoring import resolve_authoring_models
    from dataagent.bootstrap.runtime import select_session_model
    from dataagent.extensions.loading import PythonLoader
    from examples.copy_plugin import copy_plugin

    source = Path(__file__).resolve().parents[1] / "dataagent/plugins/nl2sql"
    root = tmp_path / "plugins/nl2sql-entry"
    root.mkdir(parents=True)
    (root / ".plugin.yaml").write_text(
        (source / ".plugin.yaml")
        .read_text()
        .replace("id: nl2sql", "id: nl2sql-entry")
        .replace("model: primary", "model: sql")
    )
    copy_plugin(source, root)
    msg = json.dumps(
        {
            "agentId": "tester",
            "schema_version": 5,
            "models": {
                k: {"name": k, "base_url": "http://unused", "api_key": "dummy"}
                for k in ["primary", "sql"]
            },
            "dataagent": {"entry": "nl2sql"},
            "plugins": {"enabled": ["nl2sql-entry"]},
        }
    )
    opts = dict(user_id="tester", env_file=None)
    metadata = resolve_authoring_models(msg, home=tmp_path, **opts)
    assert metadata["selected"] == "primary"
    assert metadata["compiledEntry"] == "nl2sql"
    assert metadata["modelSelectable"] is False
    runtime = parse_instance_config(msg).prepare("tester", host_home=tmp_path, **opts)
    build = PythonLoader().load(root, "subagents/nl2sql.py:build_subagent")
    requested = []

    def get_model(name):
        requested.append(name)
        return ScriptedModel(responses=[])

    build(runtime.plugin_params()["nl2sql-entry"], SubagentServices(get_model=get_model))
    assert requested == ["sql"]
    assert runtime.public_model_name() == "primary"
    with pytest.raises(ValueError, match="does not support changing the session model"):
        select_session_model(runtime, "sql")


def test_registered_build_plugin_stays_pinned_across_home_updates(tmp_path, monkeypatch):
    from dataagent.bootstrap.startup import select_session_plugins

    home = tmp_path / "home"
    root = tmp_path / "runtime"
    monkeypatch.setenv("DG_RUNTIME_ROOT", str(root))
    build = root / "builds" / "release" / "plugins" / "echo"
    current = home / "plugins" / "echo"
    extra = home / "plugins" / "extra"
    for path, version in ((build, 1), (current, 2), (extra, 3)):
        path.mkdir(parents=True)
        (path / ".plugin.yaml").write_text(f"id: {path.name}\nparams: {{version: {version}}}\n")
    content = AUTOMATIC + (
        "plugins:\n"
        "  enabled: [echo]\n"
        "  paths: ['$env{DG_RUNTIME_ROOT}/builds/release/plugins/echo']\n"
    )
    runtime = prepare(content, home, agent_id="instance-a")
    assert runtime.selected_plugins()[0][0] == build
    assert runtime.report.plugin_origins == (("echo", ("explicit",)),)
    before = extension_revision(runtime)
    (current / ".plugin.yaml").write_text("id: echo\nparams: {version: 4}\n")
    assert extension_revision(runtime) == before
    refreshed = refresh_extensions(runtime)
    assert refreshed.plugin_params()["echo"]["version"] == 1
    session = select_session_plugins(refreshed, ["extra", "echo"])
    assert session.plugin_params() == {"extra": {"version": 3}, "echo": {"version": 1}}
    assert current not in session.extensions.plugin_roots
    normal = prepare(AUTOMATIC + "plugins: {enabled: [echo]}\n", home, agent_id="instance-b")
    assert normal.plugin_params()["echo"]["version"] == 4


def test_registered_build_cannot_mask_builtin_or_other_explicit_roots(tmp_path, monkeypatch):
    monkeypatch.setenv("DG_RUNTIME_ROOT", str(tmp_path))
    for name in ("nl2sql", "echo"):
        for revision in ("old", "new"):
            root = tmp_path / "builds" / revision / "plugins" / name
            root.mkdir(parents=True)
            (root / ".plugin.yaml").write_text(f"id: {name}\n")
        paths = [
            f"'$env{{DG_RUNTIME_ROOT}}/builds/{revision}/plugins/{name}'"
            for revision in (("old",) if name == "nl2sql" else ("old", "new"))
        ]
        source = AUTOMATIC + f"plugins: {{enabled: [{name}], paths: [{', '.join(paths)}]}}\n"
        with pytest.raises(InstanceConfigError):
            prepare(source, tmp_path, agent_id="instance-a")


def test_missing_explicit_build_plugin_never_falls_back_to_home(tmp_path, monkeypatch):
    monkeypatch.setenv("DG_RUNTIME_ROOT", str(tmp_path))
    current = tmp_path / "plugins" / "echo"
    current.mkdir(parents=True)
    (current / ".plugin.yaml").write_text("id: echo\n")
    source = AUTOMATIC + (
        "plugins:\n"
        "  enabled: [echo]\n"
        "  paths: ['$env{DG_RUNTIME_ROOT}/builds/missing/plugins/echo']\n"
    )
    with pytest.raises(InstanceConfigError):
        prepare(source, tmp_path, agent_id="instance-a")
