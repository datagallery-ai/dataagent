import json
import os
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from uuid import uuid4

import httpx
import pytest
from process_helpers import stop_child, wait_ready

from dataagent.cli import _listen, _parser, _prepare, check_port, runtime_url
from dataagent.server.sessions import home_lock, workspace_lock


def open_listener():
    """Bind an ephemeral port and keep listening until the child inherits the socket."""
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    sock.set_inheritable(True)
    return sock


def spawn_inherited(argv, listener, *, env, fd_env, **kwargs):
    """Hand a still-open listener to the child, then close this process's copy."""
    forwarded = {**env, fd_env: str(listener.fileno())}
    try:
        return subprocess.Popen(argv, env=forwarded, pass_fds=(listener.fileno(),), **kwargs)
    finally:
        listener.close()


def config_file(tmp_path, listener=None):
    if listener is None:
        # System tests still release the port and let the TUI bind it. They stay serial.
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
    else:
        port = listener.getsockname()[1]
    path = tmp_path / "config.yaml"
    path.write_text(
        json.dumps(
            {
                "models": {
                    "primary": {
                        "name": "process-test",
                        "base_url": "https://example.invalid/v1",
                        "api_key": "fake-test-key",
                    }
                },
                "server": {"port": port},
            }
        )
    )
    return path, port


def backend_preflight(fake_user, command, env_file=None, process_home=None, *arguments):
    env = {**os.environ, "DATAAGENT_LOG_CAPTURE": "backend"}
    if process_home is None:
        env.pop("DATAAGENT_HOME", None)
    else:
        env["DATAAGENT_HOME"] = str(process_home)
    args = [command, *arguments]
    if env_file is not None:
        args += ["--env-file", str(env_file)]
    script = """
import sys
from pathlib import Path
from dataagent.cli import main

Path.home = classmethod(lambda cls: Path(sys.argv[1]))
raise SystemExit(main(sys.argv[2:]))
"""
    return subprocess.run(
        [sys.executable, "-c", script, str(fake_user), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )


@pytest.mark.parametrize(
    ("command", "process_home", "dotenv", "default_dotenv"),
    [
        ("runtime", None, None, None),
        ("runtime", "  ", "DATAAGENT_HOME=\n", "DATAAGENT_HOME={fallback}\n"),
        ("runtime", "", None, 'DATAAGENT_HOME="  "\n'),
        ("serve", None, "BIND_PORT=8790\n", "DATAAGENT_HOME={fallback}\n"),
        ("serve-a2a", None, None, "BIND_PORT=8790\n"),
    ],
)
def test_backend_rejects_missing_home_before_initialization(
    tmp_path, command, process_home, dotenv, default_dotenv
):
    fake_user = tmp_path / "user"
    fallback = fake_user / ".dataagent"
    fallback.mkdir(parents=True)
    if default_dotenv is not None:
        (fallback / ".env").write_text(default_dotenv.format(fallback=fallback), encoding="utf-8")
    env_file = None
    if dotenv is not None:
        env_file = tmp_path / "launch.env"
        env_file.write_text(dotenv, encoding="utf-8")
    with open_listener() as listener:
        config_file(fallback, listener)
        result = backend_preflight(fake_user, command, env_file, process_home)

    assert result.returncode == 1, result.stderr
    assert "DATAAGENT_HOME is required" in result.stderr
    assert not (fallback / "runtime").exists()


@pytest.mark.parametrize(
    ("process_value", "explicit", "source"),
    [
        ("configured", True, "process"),
        ("configured", False, "process"),
        (None, True, "explicit"),
        ("  ", True, "explicit"),
        (None, False, "default"),
        ("  ", False, "default"),
    ],
)
def test_runtime_selects_home_from_startup_sources(tmp_path, process_value, explicit, source):
    fake_user = tmp_path / "user"
    fallback = fake_user / ".dataagent"
    homes = {name: tmp_path / f"from {name}" for name in ("process", "explicit", "default")}
    env_file = tmp_path / "launch.env"
    env_file.write_text(f'DATAAGENT_HOME="{homes["explicit"]}"\n', encoding="utf-8")
    if process_value == "configured":
        process_value = homes["process"]

    with open_listener() as listener:
        for directory in (fallback, *homes.values()):
            directory.mkdir(parents=True)
        default_dotenv = f'DATAAGENT_HOME="{homes["default"]}"\n'
        if source == "process" and not explicit:
            default_dotenv = 'DATAAGENT_HOME="unterminated\n'
        (fallback / ".env").write_text(default_dotenv, encoding="utf-8")
        result = backend_preflight(
            fake_user,
            "runtime",
            env_file if explicit else None,
            process_value,
            "--port",
            str(listener.getsockname()[1]),
        )

    assert result.returncode == 1 and "is occupied" in result.stderr, result.stderr
    assert [name for name, home in homes.items() if (home / "runtime/backend.lock").is_file()] == [
        source
    ]
    assert not (fallback / "runtime").exists()


def test_ready_url_brackets_ipv6_bind_addresses():
    assert runtime_url("127.0.0.1", 8790) == "http://127.0.0.1:8790/api/v1/runs"
    assert runtime_url("0.0.0.0", 8790) == "http://0.0.0.0:8790/api/v1/runs"
    assert runtime_url("::", 8790) == "http://[::]:8790/api/v1/runs"
    assert runtime_url("::0", 8790) == "http://[::0]:8790/api/v1/runs"
    assert runtime_url("::1", 8790) == "http://[::1]:8790/api/v1/runs"
    assert runtime_url("[::1]", 8790) == "http://[::1]:8790/api/v1/runs"


def test_occupied_port_is_untouched():
    with socket.socket() as original:
        original.bind(("127.0.0.1", 0))
        original.listen()
        port = original.getsockname()[1]
        with pytest.raises(RuntimeError, match="occupied"):
            check_port("127.0.0.1", port)
        assert original.fileno() >= 0


def test_workspace_lock_is_live_os_lock_not_stale_file(tmp_path):
    with workspace_lock(tmp_path):
        with pytest.raises(RuntimeError, match="owns this workspace"):
            with workspace_lock(tmp_path):
                pass
    assert (tmp_path / "backend.lock").exists()
    with workspace_lock(tmp_path):
        pass


def test_workspace_lock_refuses_redirected_file(tmp_path):
    state_dir = tmp_path / "runtime"
    state_dir.mkdir()
    target = tmp_path / "other"
    target.write_bytes(b"unchanged")
    (state_dir / "backend.lock").symlink_to(target)
    with pytest.raises(ValueError, match="symlinks"), workspace_lock(state_dir):
        pass
    assert target.read_bytes() == b"unchanged"


def test_linked_runtime_does_not_allow_redirecting_the_lock_file(tmp_path):
    state = tmp_path / "external-state"
    state.mkdir()
    (tmp_path / "runtime").symlink_to(state, target_is_directory=True)
    target = tmp_path / "other"
    (state / "backend.lock").symlink_to(target)
    with pytest.raises(ValueError, match="symlinks"), home_lock(tmp_path):
        pass
    assert not target.exists()


def test_real_backend_ready_and_graceful_cleanup(tmp_path):
    path, port = config_file(tmp_path)
    identity = str(uuid4())
    child = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "dataagent",
            "serve",
            "--config",
            str(path),
        ],
        env={
            **os.environ,
            "DATAAGENT_INSTANCE_ID": identity,
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        wait_ready(
            child,
            f"http://127.0.0.1:{port}/healthz",
            "test-token",
            identity,
            stopped=threading.Event(),
            timeout=15,
        )
        assert child.poll() is None
        runtime = tmp_path / "home/runtime"
        assert not (tmp_path / ".dataagent/state").exists()
        assert (runtime / "logs").is_dir() and (runtime / "backend.lock").is_file()
        for path in (runtime, runtime / "logs"):
            assert path.stat().st_mode & 0o777 == 0o700
    finally:
        stop_child(child, process_group=True)
    assert child.poll() is not None
    check_port("127.0.0.1", port)
    with workspace_lock(tmp_path / "home/runtime"):
        pass


@contextmanager
def rest_process(home, command, *arguments):
    with subprocess.Popen(
        [sys.executable, "-m", "dataagent", command, *arguments],
        env={
            **os.environ,
            "DATAAGENT_HOME": str(home),
            "DATAAGENT_INSTANCE_ID": str(uuid4()),
        },
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as process:
        try:
            yield process
        finally:
            stop_child(process, process_group=True)


def rest_status(command, port):
    path = {
        "runtime": "/api/v1/runtime/ready",
        "serve": "/ready",
        "serve-a2a": "/.well-known/agent-card.json",
    }[command]
    return httpx.get(f"http://127.0.0.1:{port}{path}", trust_env=False, timeout=0.5)


def wait_rest(process, command, port):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if process.poll() is not None:
            pytest.fail(f"{command} exited before ready: {process.stderr.read()}")
        try:
            if rest_status(command, port).status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.05)
    pytest.fail(f"{command} did not become ready")


@pytest.mark.parametrize("command", ["serve", "serve-a2a"])
def test_single_agent_locks_linked_runtime_directory(tmp_path, command):
    state = tmp_path / "external-state"
    state.mkdir()
    (tmp_path / "runtime").symlink_to(state, target_is_directory=True)
    _, port = config_file(tmp_path)
    with rest_process(tmp_path, command) as process:
        wait_rest(process, command, port)
        assert (state / "backend.lock").is_file()
        with pytest.raises(RuntimeError, match="occupied"), workspace_lock(state):
            pass
    with workspace_lock(state):
        pass


def test_runtime_rejects_linked_state_before_creating_lock(tmp_path):
    state = tmp_path / "external-state"
    state.mkdir()
    (tmp_path / "runtime").symlink_to(state, target_is_directory=True)
    config_file(tmp_path)
    with rest_process(tmp_path, "runtime") as process:
        assert process.wait(timeout=15) != 0
        assert "symlinks" in process.stderr.read()
    assert not (state / "backend.lock").exists()
    assert not (state / "multi-agent").exists()


@pytest.mark.parametrize("first", ["serve", "serve-a2a", "runtime"])
def test_backends_conflict_in_same_home(tmp_path, first):
    home = tmp_path / "home"
    home.mkdir()
    alias = tmp_path / "home-alias"
    alias.symlink_to(home, target_is_directory=True)
    overrides = tmp_path / "override"
    overrides.mkdir()
    with (
        open_listener() as runtime_socket,
        open_listener() as serve_socket,
        open_listener() as a2a_socket,
    ):
        home_config, runtime_port = config_file(home, runtime_socket)
        serve_config, serve_port = config_file(overrides, serve_socket)
        a2a_port = a2a_socket.getsockname()[1]
    ports = {"runtime": runtime_port, "serve": serve_port, "serve-a2a": a2a_port}
    arguments = {
        "runtime": ["--port", str(runtime_port)],
        "serve": ["--config", str(serve_config)],
        "serve-a2a": ["--port", str(a2a_port)],
    }
    first_args = [*arguments[first], "--reload"] if first == "serve" else arguments[first]
    with rest_process(home, first, *first_args) as running:
        wait_rest(running, first, ports[first])
        assert list((home / "runtime").rglob("*.lock")) == [home / "runtime/backend.lock"]
        for second, args in arguments.items():
            second_args = [*args, "--stdio-ready"] if second == "serve" else args
            with rest_process(alias, second, *second_args) as rejected:
                assert rejected.wait(timeout=15) != 0
                diagnostic = rejected.stderr.read()
                assert str(home) in diagnostic and "is occupied" in diagnostic
                assert '"type": "ready"' not in rejected.stdout.read()
        assert rest_status(first, ports[first]).status_code == 200
    assert home_config.is_file()
    with rest_process(home, "runtime", *arguments["runtime"]) as retry:
        wait_rest(retry, "runtime", runtime_port)


@pytest.mark.parametrize("first,second", [("serve", "runtime"), ("runtime", "serve")])
def test_rest_commands_conflict_on_port_then_coexist(tmp_path, first, second):
    first_home, second_home = tmp_path / "first", tmp_path / "second"
    first_home.mkdir()
    second_home.mkdir()
    config, port = config_file(first_home)
    second_config = second_home / "config.yaml"
    second_config.write_bytes(config.read_bytes())

    def start(home, command, port):
        args = ["--port", str(port)] if command == "runtime" else []
        return rest_process(home, command, *args)

    with start(first_home, first, port) as running:
        wait_rest(running, first, port)
        with start(second_home, second, port) as rejected:
            assert rejected.wait(timeout=15) != 0
            assert f"Port 127.0.0.1:{port} is occupied" in rejected.stderr.read()
        _, next_port = config_file(second_home)
        assert next_port != port
        with start(second_home, second, next_port) as retry:
            wait_rest(retry, second, next_port)
            assert rest_status(first, port).status_code == 200


def test_concurrent_runtime_and_serve_startups_have_one_home_owner(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    with open_listener() as runtime_socket, open_listener() as serve_socket:
        config, runtime_port = config_file(tmp_path, runtime_socket)
        override, serve_port = config_file(other, serve_socket)
    with (
        rest_process(tmp_path, "runtime", "--port", str(runtime_port)) as runtime,
        rest_process(tmp_path, "serve", "--config", str(override)) as serve,
    ):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and serve.poll() is None and runtime.poll() is None:
            time.sleep(0.05)
        if runtime.poll() is not None:
            rejected, accepted, command, port = runtime, serve, "serve", serve_port
        else:
            rejected, accepted, command, port = serve, runtime, "runtime", runtime_port
        assert rejected.poll() not in (None, 0)
        assert "is occupied" in rejected.stderr.read()
        wait_rest(accepted, command, port)
    assert config.is_file()


def test_backends_coexist_in_separate_homes(tmp_path):
    a2a_home, serve_home = tmp_path / "a2a", tmp_path / "serve"
    a2a_home.mkdir()
    serve_home.mkdir()
    with (
        open_listener() as runtime_socket,
        open_listener() as a2a_socket,
        open_listener() as serve_socket,
    ):
        runtime_port = runtime_socket.getsockname()[1]
        _, a2a_port = config_file(a2a_home, a2a_socket)
        _, serve_port = config_file(serve_home, serve_socket)
    with (
        rest_process(tmp_path, "runtime", "--port", str(runtime_port)) as runtime,
        rest_process(a2a_home, "serve-a2a") as a2a,
        rest_process(serve_home, "serve") as serve,
    ):
        wait_rest(runtime, "runtime", runtime_port)
        wait_rest(a2a, "serve-a2a", a2a_port)
        wait_rest(serve, "serve", serve_port)
        runtime_card = httpx.get(
            f"http://127.0.0.1:{runtime_port}/.well-known/agent-card.json", trust_env=False
        )
        assert runtime_card.status_code == 404


def _run_serve(tmp_path, *args):
    """Start ``dataagent serve`` against an isolated Home and return when it exits."""
    log_path = tmp_path / "stderr.txt"
    log_file = log_path.open("w")
    env = {**os.environ, "DATAAGENT_HOME": str(tmp_path / "home")}
    for name in ("LLM_MODEL", "LLM_BASE_URL", "LLM_API_KEY"):
        env.pop(name, None)
    child = subprocess.Popen(
        [sys.executable, "-m", "dataagent", "serve", *args],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=log_file,
        start_new_session=True,
    )
    try:
        try:
            code = child.wait(timeout=20)
        except subprocess.TimeoutExpired:
            log_file.flush()
            pytest.fail(f"Backend stayed up.\n{log_path.read_text()}")
        log_file.flush()
        return code, log_path.read_text()
    finally:
        if child.poll() is None:
            stop_child(child, process_group=True)
        log_file.close()


def test_missing_config_exits_without_listening(tmp_path):
    code, text = _run_serve(tmp_path, "--config", str(tmp_path / "missing.yaml"))
    assert code == 1
    assert "dataagent.startup" in text
    assert "Configuration file does not exist" in text
    assert "missing.yaml" in text


def test_invalid_config_exits_without_listening(tmp_path):
    path = tmp_path / "broken.yaml"
    path.write_text("{")
    code, text = _run_serve(tmp_path, "--config", str(path))
    assert code == 1
    assert "dataagent.startup" in text
    assert "invalid YAML syntax" in text


def test_unsupported_config_version_exits_with_error(tmp_path):
    path = tmp_path / "old.yaml"
    path.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "dataagent": {"model": {"name": "primary"}},
                "a2a": {"agents": []},
                "semantic": {"timeout": 30},
            }
        )
    )
    code, text = _run_serve(tmp_path, "--config", str(path))
    assert code == 1
    assert "old.yaml" in text
    assert "schema_version: Input should be 5" in text


def test_loaded_config_without_model_env_stays_unready(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("DATAAGENT_HOME", str(tmp_path / "home"))
    for name in ("LLM_MODEL", "LLM_BASE_URL", "LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert _prepare(_parser().parse_args(["serve"])) is None
    assert "missing environment variable" in caplog.text


def test_serve_config_comes_only_from_the_flag():
    serve = _parser().parse_args(["serve"])
    a2a = _parser().parse_args(["serve-a2a"])
    chosen = _parser().parse_args(["serve", "--config", "/tmp/chosen.yaml"])
    assert serve.config is None
    assert a2a.config is None
    assert chosen.config == "/tmp/chosen.yaml"


def test_backend_entrypoints_share_cli_module():
    from importlib.metadata import distribution
    from pathlib import Path

    from dataagent.cli import main

    package = distribution("datagallery-dataagent")
    assert package.metadata["Name"] == "datagallery-dataagent"
    entrypoint = next(item for item in package.entry_points if item.name == "dataagent")
    assert not any(item.name == "dataagent-v2" for item in package.entry_points)
    assert entrypoint.value == "dataagent.cli:main"
    assert entrypoint.load() is main
    assert not (Path(__file__).resolve().parents[1] / "serve").exists()
    result = subprocess.run(
        [sys.executable, "-m", "dataagent", "--help"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0
    assert "usage: dataagent" in result.stdout
    assert "DataAgent backend" in result.stdout
    assert "serve-a2a" in result.stdout
    reloaded = subprocess.run(
        [sys.executable, "-m", "dataagent", "serve", "--help"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert reloaded.returncode == 0 and "--reload" in reloaded.stdout
    assert not Path(os.environ["DATAAGENT_HOME"]).exists()


def test_degraded_start_keeps_configured_listen_address(tmp_path, monkeypatch) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(json.dumps({"server": {"host": "0.0.0.0", "port": 8801}}))
    assert _listen(None, str(config)) == ("0.0.0.0", 8801)

    monkeypatch.setenv("DATAAGENT_HOME", str(tmp_path / "home"))
    assert _listen(None) == ("127.0.0.1", 8790)
    (tmp_path / "broken.yaml").write_text("{")
    with pytest.raises(ValueError, match="invalid YAML syntax"):
        _listen(None, str(tmp_path / "broken.yaml"))


def test_degraded_start_expands_env_in_listen_address(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("BIND_HOST", raising=False)
    monkeypatch.delenv("BIND_PORT", raising=False)
    config = tmp_path / "config.yaml"
    config.write_text(
        json.dumps({"server": {"host": "$env{BIND_HOST}", "port": "$env{BIND_PORT}"}})
    )
    env_file = tmp_path / "custom.env"
    env_file.write_text("BIND_HOST=0.0.0.0\nBIND_PORT=8802\n")
    assert _listen(None, str(config), str(env_file)) == ("0.0.0.0", 8802)

    monkeypatch.setenv("BIND_HOST", "127.0.0.2")
    monkeypatch.setenv("BIND_PORT", "8803")
    assert _listen(None, str(config)) == ("127.0.0.2", 8803)


def test_missing_env_in_any_section_stays_unready_like_models(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("DATAAGENT_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("SEMANTIC_PASSWORD", raising=False)
    for name, value in (
        ("LLM_MODEL", "m"),
        ("LLM_BASE_URL", "http://127.0.0.1:1/v1"),
        ("LLM_API_KEY", "k"),
    ):
        monkeypatch.setenv(name, value)
    config = tmp_path / "config.yaml"
    config.write_text(
        json.dumps(
            {
                "models": {
                    "primary": {
                        "name": "$env{LLM_MODEL}",
                        "base_url": "$env{LLM_BASE_URL}",
                        "api_key": "$env{LLM_API_KEY}",
                    }
                },
                "semantic": {
                    "base_url": "http://127.0.0.1:1",
                    "username": "u",
                    "password": "$env{SEMANTIC_PASSWORD}",
                },
            }
        )
    )
    assert _prepare(_parser().parse_args(["serve", "--config", str(config)])) is None
    assert "missing environment variable SEMANTIC_PASSWORD" in caplog.text
