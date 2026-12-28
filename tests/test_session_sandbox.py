"""Session sandbox acceptance: configuration, startup checks, backend contract and dependencies.

The Bubblewrap cases need Linux with a ``bwrap`` that can create user namespaces and are skipped
elsewhere. The pip test installs local wheels and needs no package index.
"""

import asyncio
import importlib.metadata
import inspect
import json
import logging
import os
import re
import select
import shlex
import shutil
import signal
import site
import subprocess
import sys
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import RecordingCallback, ScriptedModel, call
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from test_a2a_server import message, rpc, task_of
from test_api import client_for, query, sse

import dataagent.core.backends.sandbox as core_sandbox
import dataagent.sandbox.backend as sandbox_backend
import dataagent.sandbox.bwrap as bwrap
import dataagent.sandbox.environment as environment
import dataagent.sandbox.seccomp as seccomp
import dataagent.sandbox.startup as startup
from dataagent import create_agent
from dataagent.assembly.graph import build_graph
from dataagent.assembly.session_middleware import SessionFilesystemMiddleware
from dataagent.bootstrap import LaunchOptions, discovery, prepare_runtime, refresh_extensions
from dataagent.bootstrap.paths import RuntimePaths, WorkspaceInput
from dataagent.config.settings import SECTION_MODELS, SandboxSettings, Settings
from dataagent.core.backends import CompositeBackend, LocalShellBackend
from dataagent.core.graph import create_deep_agent
from dataagent.core.middleware.filesystem.filesystem import FilesystemMiddleware
from dataagent.diagnostics.logging import log_context
from dataagent.extensions.filesystem_backend import build_filesystem_backend
from dataagent.host import remove_session_sandbox
from dataagent.sandbox.backend import BubblewrapSandbox, stop_run_commands
from dataagent.sandbox.bwrap import RunCommands, SandboxView, readonly_roots
from dataagent.sandbox.environment import prepare_environment
from dataagent.sandbox.startup import FRAMEWORK_TIMEOUT_CEILING, check_session_sandbox

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="进程组与 PATH 语义仅 POSIX")
needs_bwrap = pytest.mark.skipif(
    sys.platform != "linux" or not shutil.which("bwrap"),
    reason="会话沙箱需要 Linux 上可用的 bwrap",
)
_FAILED_BWRAP = """#!/bin/sh
echo "bwrap: Can't mount proc on /newroot/proc: Operation not permitted" >&2
exit 1
"""


def _sleeper(token: str) -> str:
    """A long-running command whose process carries ``token`` as an argument."""
    return f"python3 -c 'import time; time.sleep(600)' {token}"


def _alive(token: str) -> list[str]:
    """Host PIDs of processes started by :func:`_sleeper` for this ``token``."""
    found = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                argv = (entry / "cmdline").read_bytes().split(b"\0")
            except OSError:
                continue
            if token.encode() in argv and b"sleep(600)" in b" ".join(argv):
                found.append(entry.name)
    return found


def _view(base: Path, tag: str, *inputs: Path) -> SandboxView:
    return SandboxView(
        outputs=base / tag / "outputs", sandbox=base / tag / "sandbox", inputs=inputs
    )


def _backend(view: SandboxView, **limits) -> BubblewrapSandbox:
    limits.setdefault("default_timeout", 30)
    limits.setdefault("max_timeout", 120)
    return BubblewrapSandbox(view, **limits)


# A session as a later process finds it: nothing is carried over from the process that came before.
_LATER_PROCESS = """
import sys
from pathlib import Path
from dataagent.sandbox.backend import BubblewrapSandbox
from dataagent.sandbox.bwrap import SandboxView
from dataagent.sandbox.environment import prepare_environment
view = SandboxView(outputs=Path(sys.argv[1]), sandbox=Path(sys.argv[2]))
outcome = prepare_environment(view)
result = BubblewrapSandbox(view, default_timeout=120, max_timeout=600).execute(sys.argv[3])
print(outcome, result.exit_code, result.output.strip())
"""


def _startup(tmp_path: Path, settings: SandboxSettings, *inputs: Path) -> Path:
    home = tmp_path / "home"
    (home / "runtime").mkdir(parents=True, exist_ok=True)
    workspaces = tuple(WorkspaceInput(f"data{i}", path) for i, path in enumerate(inputs))
    paths = RuntimePaths.resolve(home, workspaces, sandbox_enabled=settings.enabled)
    check_session_sandbox(settings, paths)
    return home


def _runtime(tmp_path: Path, extra: dict, top: dict | None = None):
    config = tmp_path / "config.yaml"
    config.write_text(
        json.dumps(
            {
                "models": {
                    "primary": {
                        "name": "test-model",
                        "base_url": "https://example.invalid/v1",
                        "api_key": "test-secret",
                    }
                },
                "dataagent": extra,
                **(top or {}),
            }
        )
    )
    return prepare_runtime(LaunchOptions(cwd=tmp_path, config=config))


async def _run(runtime, *tool_calls, after_build=None):
    model = ScriptedModel(responses=[*tool_calls, AIMessage(content="finished")])
    graph = build_graph(runtime, model=model, session=runtime.paths.for_session("sess-sandbox"))
    if after_build is not None:
        after_build()  # Break what a working session already relies on.
    result = await graph.ainvoke({"messages": [HumanMessage(content="work with the input")]})
    replies = [
        (message.name, str(message.content))
        for message in result["messages"]
        if isinstance(message, ToolMessage)
    ]
    assert isinstance(result["messages"][-1], AIMessage), "the conversation continues"
    return replies


# ---------------------------------------------------------------- configuration


@pytest.fixture(autouse=True)
def allow_sandbox_deployment(monkeypatch):
    """Exercise an authorized deployment unless a policy test overrides it."""
    monkeypatch.setenv("DATAAGENT_SANDBOX_ENABLED", "true")


def test_sandbox_is_off_by_default_and_configured_in_one_section():
    settings = Settings(models={"primary": {"name": "m", "base_url": "http://x", "api_key": "k"}})
    assert settings.dataagent.sandbox == SandboxSettings(
        enabled=False, default_timeout=120, max_timeout=3600
    )
    assert SandboxSettings in SECTION_MODELS
    with pytest.raises(ValueError, match="default_timeout must not exceed"):
        SandboxSettings(default_timeout=3601)
    with pytest.raises(ValueError):
        SandboxSettings(unknown=True)
    with pytest.raises(ValueError):
        SandboxSettings(enabled="yes")


@pytest.mark.parametrize(
    ("allowed", "enabled"),
    [(None, None), ("false", False), ("true", None), ("true", False), ("TRUE", True)],
)
def test_sandbox_deployment_permission_does_not_force_isolation(
    tmp_path, monkeypatch, allowed, enabled
):
    if allowed is None:
        monkeypatch.delenv("DATAAGENT_SANDBOX_ENABLED")
    else:
        monkeypatch.setenv("DATAAGENT_SANDBOX_ENABLED", allowed)
    sandbox = {"default_timeout": 45}
    if enabled is not None:
        sandbox["enabled"] = enabled
    runtime = _runtime(tmp_path, {"sandbox": sandbox})
    assert runtime.settings.dataagent.sandbox == SandboxSettings(
        enabled=bool(enabled), default_timeout=45
    )
    assert runtime.paths.sandbox_enabled is bool(enabled)
    assert bool(runtime.paths.private_files) is bool(enabled)


@pytest.mark.parametrize("allowed", [None, "false", ""])
def test_instance_cannot_authorize_itself(tmp_path, monkeypatch, allowed):
    if allowed is None:
        monkeypatch.delenv("DATAAGENT_SANDBOX_ENABLED")
    else:
        monkeypatch.setenv("DATAAGENT_SANDBOX_ENABLED", allowed)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("DATAAGENT_HOME", str(home))
    (home / ".env").write_text("DATAAGENT_SANDBOX_ENABLED=true\n")
    with pytest.raises(ValueError, match="DATAAGENT_SANDBOX_ENABLED=true"):
        _runtime(tmp_path, {"sandbox": {"enabled": True}})


def test_invalid_sandbox_deployment_permission_refuses_startup(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAAGENT_SANDBOX_ENABLED", "treu")
    with pytest.raises(ValueError, match="DATAAGENT_SANDBOX_ENABLED"):
        _runtime(tmp_path, {})


def test_the_switch_is_read_when_the_service_starts_not_when_extensions_reload(tmp_path):
    """T01: reloading extensions between turns keeps the switch the service started with."""
    config = tmp_path / "config.yaml"
    runtime = _runtime(tmp_path, {"sandbox": {"enabled": False}})
    document = json.loads(config.read_text())
    document["dataagent"]["sandbox"]["enabled"] = True
    config.write_text(json.dumps(document))
    assert refresh_extensions(runtime).settings.dataagent.sandbox.enabled is False
    restarted = prepare_runtime(LaunchOptions(cwd=tmp_path, config=config))
    assert restarted.settings.dataagent.sandbox.enabled is True, "read again at restart"


# ---------------------------------------------------------------- startup checks


@pytest.mark.skipif(sys.platform != "linux", reason="Linux startup checks")
def test_startup_refuses_an_isolation_setup_that_could_not_hold(tmp_path):
    ceiling = (
        inspect.signature(FilesystemMiddleware.__init__).parameters["max_execute_timeout"].default
    )
    assert FRAMEWORK_TIMEOUT_CEILING == ceiling, "one tool call cannot outlive the framework limit"
    home = _startup(tmp_path, SandboxSettings())
    assert list((home / "runtime").iterdir()) == [], "disabled: nothing is checked or created"
    with pytest.raises(ValueError, match="max_timeout must not exceed"):
        _startup(tmp_path, SandboxSettings(enabled=True, max_timeout=3601))
    nested = home / "outputs" / "input"
    nested.mkdir(parents=True)
    with pytest.raises(ValueError, match="overlaps the session output root directory"):
        _startup(tmp_path, SandboxSettings(enabled=True), nested)
    with pytest.raises(ValueError, match="overlaps the session"):
        _startup(tmp_path, SandboxSettings(enabled=True), home)


@posix_only
@needs_bwrap
def test_a_session_whose_output_overlaps_an_input_is_the_only_one_refused(tmp_path):
    """T03: a conflict that shows at a session fails that session alone, and says why."""
    shared = tmp_path / "input"
    shared.mkdir()
    (shared / "orders.csv").write_text("id\n")
    runtime = _runtime(
        tmp_path,
        {
            "sandbox": {"enabled": True},
            "input_workspaces": [{"name": "input", "path": str(shared), "read_only": True}],
        },
    )
    with pytest.raises(ValueError, match="overlaps an input workspace"):
        runtime.paths.open_session("clash", create=True, output_dir=shared / "out")
    assert not (shared / "out").exists(), "the input is left as it was"
    other = runtime.paths.for_session("fine")
    assert build_graph(runtime, model=ScriptedModel(responses=[]), session=other) is not None


@pytest.fixture
def fresh_launcher():
    bwrap.launcher_path.cache_clear()
    yield
    bwrap.launcher_path.cache_clear()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux startup checks")
def test_startup_reports_why_the_sandbox_cannot_start(
    tmp_path, monkeypatch, caplog, fresh_launcher
):
    monkeypatch.setenv("PATH", str(tmp_path / "without-bwrap"))
    with pytest.raises(ValueError, match="requires bwrap on PATH"):
        _startup(tmp_path, SandboxSettings(enabled=True))
    fake = tmp_path / "bwrap"
    fake.write_text(_FAILED_BWRAP)
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    marker = tmp_path / ".dockerenv"
    marker.touch()
    monkeypatch.setattr(startup, "_CONTAINER_MARKERS", (str(marker),))
    with caplog.at_level(logging.INFO, logger="dataagent.sandbox"):
        with pytest.raises(ValueError) as refused:
            _startup(tmp_path, SandboxSettings(enabled=True))
    text = str(refused.value)
    assert "startup check failed" in text and "Can't mount proc" in text
    assert "systempaths=unconfined" not in text
    for option in ("seccomp", "AppArmor"):
        assert option in text, "the message names what a Docker deployment has to allow"
    # T18: the result of the check is a `dataagent.sandbox` event, when it fails as well.
    events = [getattr(record, "dataagent_event", {}) for record in caplog.records]
    assert any(
        event.get("event") == "sandbox.startup" and "Can't mount proc" in event.get("error", "")
        for event in events
    ), events
    assert list((tmp_path / "home" / "runtime").iterdir()) == [], "a failed check leaves nothing"


@needs_bwrap
def test_startup_check_passes_and_leaves_the_shared_input_alone(tmp_path, monkeypatch):
    launches = []
    original = bwrap.start

    def count(*args, **kwargs):
        launches.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(bwrap, "start", count)
    shared = tmp_path / "input with 'quotes'"
    shared.mkdir()
    (shared / "orders.csv").write_text("orders")
    existing = shared / ".sandbox-probe"
    existing.write_text("keep")
    before = existing.stat().st_mtime_ns
    home = _startup(tmp_path, SandboxSettings(enabled=True), shared)
    assert list((home / "runtime").iterdir()) == []
    _startup(tmp_path, SandboxSettings(enabled=True), shared)
    with pytest.raises(ValueError, match="max_timeout must not exceed"):
        _startup(tmp_path, SandboxSettings(enabled=True, max_timeout=3601), shared)
    assert len(launches) == 1
    loader = Path("/lib/ld-linux-aarch64.so.1")
    if loader.is_file():
        assert loader in readonly_roots()
    assert Path("/lib") not in readonly_roots()
    assert existing.read_text() == "keep" and existing.stat().st_mtime_ns == before
    assert {path.name for path in shared.iterdir()} == {"orders.csv", ".sandbox-probe"}


@needs_bwrap
def test_startup_requires_pip_inside_the_sandbox(tmp_path, monkeypatch):
    def without_base_packages(view):
        prepare_environment(view)
        # Model a deployment where the base interpreter has no visible pip.
        for path in view.venv.glob("lib/python*/site-packages/*"):
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
        (view.venv / "pyvenv.cfg").write_text("include-system-site-packages = false\n")

    monkeypatch.setattr(startup, "prepare_environment", without_base_packages)
    with pytest.raises(ValueError, match="pip") as exc:
        _startup(tmp_path, SandboxSettings(enabled=True))
    assert "unconfined" not in str(exc.value)


@needs_bwrap
def test_startup_rejects_a_launcher_sharing_the_service_ipc_namespace(tmp_path, monkeypatch):
    original = bwrap.argv

    def shared_ipc(view, command):
        args = original(view, command)
        args.remove("--unshare-ipc")
        return args

    monkeypatch.setattr(bwrap, "argv", shared_ipc)
    # A Docker profile allowing only the full clone flag set rejects the
    # incomplete namespace request before the in-sandbox probe can run.
    with pytest.raises(
        ValueError, match=r"shared namespace: ipc|bwrap: No permissions .*namespace"
    ):
        _startup(tmp_path, SandboxSettings(enabled=True))


@needs_bwrap
def test_startup_requires_process_exit_monitoring(tmp_path, monkeypatch):
    def unavailable(pid):
        raise PermissionError("denied by deployment")

    monkeypatch.setattr(os, "pidfd_open", unavailable, raising=False)
    with pytest.raises(ValueError, match="pidfd_open.*denied by deployment"):
        _startup(tmp_path, SandboxSettings(enabled=True))


@needs_bwrap
def test_startup_rejects_a_pid_namespace_not_matching_proc(tmp_path, monkeypatch):
    original = bwrap.argv

    def split_pid(view, command):
        args = original(view, command)
        args.insert(1, "--unshare-pid")
        return args

    monkeypatch.setattr(bwrap, "argv", split_pid)
    with pytest.raises(ValueError, match=r"PID namespace|bwrap: No permissions .*namespace"):
        _startup(tmp_path, SandboxSettings(enabled=True))


# ---------------------------------------------------------------- mount view


@needs_bwrap
def test_shared_proc_preserves_process_tools_and_file_descriptors(tmp_path):
    backend = _backend(_view(tmp_path, "proc"))
    script = """
import os
assert os.statvfs('/proc').f_flag & os.ST_RDONLY
assert os.statvfs('/proc/sys').f_flag & os.ST_RDONLY
assert int(os.readlink('/proc/self')) == os.getpid()
print(os.readlink('/proc/self/ns/pid'))
"""
    result = backend.execute("python -c " + shlex.quote(script))
    assert result.exit_code == 0 and result.output.strip() == os.readlink("/proc/self/ns/pid")
    result = backend.execute(
        'ps -p "$$" -o pid= >/dev/null && free -m >/dev/null && '
        "printf hello | cat /dev/stdin && bash -c 'cat <(printf world)'"
    )
    assert result.exit_code == 0 and result.output == "helloworld", result.output


@needs_bwrap
def test_session_python_uses_the_mounted_binary_even_with_a_version_alias(tmp_path, monkeypatch):
    view = _view(tmp_path, "session")
    alias = tmp_path / "cpython-version"
    real = Path(sys.executable).resolve()
    alias.symlink_to(real.parent, target_is_directory=True)
    monkeypatch.setattr(sys, "executable", str(alias / real.name))
    prepare_environment(view)
    check = 'test -x "$VIRTUAL_ENV/bin/python" && "$VIRTUAL_ENV/bin/python" -I -c "import pip"'
    result = bwrap.run(view, check, timeout=10)
    assert result.exit_code == 0, result.stderr


@needs_bwrap
def test_linux_startup_with_kernel_fds_missing_from_python(tmp_path, monkeypatch):
    import ctypes

    libc = ctypes.CDLL(None)
    for name in ("pidfd_open", "memfd_create"):
        if not hasattr(libc, name):
            # This libc has no fallback. The normal startup check exercises os directly.
            continue
        monkeypatch.delattr(os, name, raising=False)
    _startup(tmp_path, SandboxSettings(enabled=True))


@needs_bwrap
def test_nonstandard_python_prefix_exposes_only_the_interpreter(tmp_path, monkeypatch):
    """A service venv links to an interpreter outside the system binary directories."""
    binary = tmp_path / "opt/python/bin/python3.12"
    binary.parent.mkdir(parents=True)
    shutil.copy(sys.executable, binary)
    private = binary.with_name("private.conf")
    private.write_text("service only")
    service = tmp_path / "service-python"
    service.symlink_to(binary)
    monkeypatch.setattr(sys, "executable", str(service))
    monkeypatch.setattr(bwrap, "readonly_roots", readonly_roots.__wrapped__)

    view = _view(tmp_path, "session")
    for path in (view.venv / "bin", view.tmp, view.outputs):
        path.mkdir(parents=True)
    (view.venv / "bin/python").symlink_to(binary)
    check = "import os,sys; assert os.statvfs(sys.executable).f_flag & os.ST_RDONLY"
    result = bwrap.run(
        view,
        f'test -x "$VIRTUAL_ENV/bin/python" && python -I -S -c {shlex.quote(check)} '
        f"&& test ! -e {shlex.quote(str(private))}",
        timeout=30,
    )
    assert result.exit_code == 0, result.stderr


@pytest.mark.skipif(sys.platform != "linux", reason="Linux mount layout")
def test_mount_view_shares_inputs_read_only_and_keeps_writes_in_the_session(tmp_path, monkeypatch):
    monkeypatch.setattr(bwrap, "launcher_path", lambda: "/usr/bin/bwrap")
    view = _view(tmp_path, "a", tmp_path / "input", tmp_path / "skills")
    args = bwrap.argv(view, "echo hi")
    assert args[0] == "/usr/bin/bwrap" and args[-4:] == ["--", "/bin/sh", "-c", "echo hi"]
    for flag in ("--unshare-user", "--unshare-ipc", "--unshare-uts", "--die-with-parent"):
        assert flag in args
    sources = lambda flag: {  # noqa: E731
        args[index + 1] for index, item in enumerate(args) if item == flag
    }
    assert {str(tmp_path / "input"), str(tmp_path / "skills")} <= sources("--ro-bind")
    assert sources("--bind") == {str(view.venv), str(view.tmp), str(view.outputs)}
    destinations = {args[index + 2] for index, item in enumerate(args) if item == "--bind"}
    assert {"/tmp", "/var/tmp", str(view.venv), str(view.outputs)} <= destinations
    assert "/" not in sources("--ro-bind"), "read-only root would expose other sessions"
    assert "/etc" not in sources("--ro-bind"), "/etc is exposed through an allow-list only"
    assert not {"/usr", "/etc/pip.conf", "/etc/pki", sys.prefix} & sources("--ro-bind")
    assert args.index(str(view.outputs)) < min(args.index("/proc"), args.index("--dev"))
    assert "/proc" in sources("--ro-bind")
    assert not {"--proc", "--unshare-pid", "--disable-userns"} & set(args)
    # /tmp comes first, so a session the host keeps below /tmp still sees its own directories.
    first = args.index("--bind")
    assert args[first + 1 : first + 3] == [str(view.tmp), "/tmp"]
    assert first < args.index(str(tmp_path / "input")) and first < args.index(str(view.venv))
    package = Path(bwrap.__file__).resolve().parents[1]
    assert str(package) in {str(path) for path in bwrap.readonly_roots()}
    # The same holds for a service program or environment a host keeps below /tmp.
    below, outside = Path("/tmp/service"), Path("/opt/service")
    monkeypatch.setattr(bwrap, "readonly_roots", lambda: (*readonly_roots(), below, outside))
    args = bwrap.argv(view, "echo hi")
    shown = args.index("/tmp")
    assert args.index(str(below)) > shown > args.index(str(outside))
    assert args[args.index("--chdir") + 1] == str(view.outputs)


def test_sandbox_launch_environment_is_session_only(tmp_path, monkeypatch):
    view = _view(tmp_path, "a")
    monkeypatch.setenv("LANG", "C")
    monkeypatch.setenv("PATH", "/service/bin")
    monkeypatch.setenv("DATAAGENT_TEST_MARKER", "service-only")
    env = bwrap.environment(view)
    assert set(env) == {"HOME", "TMPDIR", "VIRTUAL_ENV", "PATH", "LANG"}
    assert env == {
        "HOME": str(view.tmp / "home"),
        "TMPDIR": str(view.tmp),
        "VIRTUAL_ENV": str(view.venv),
        "PATH": f"{view.venv}/bin:/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
    }


# ---------------------------------------------------------------- backend contract


@needs_bwrap
def test_commands_run_in_their_own_session_view_and_share_it_with_file_tools(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAAGENT_TEST_MARKER", "service-only")
    left, right, empty = tmp_path / "left", tmp_path / "right", tmp_path / "empty"
    for source in (left, right, empty):
        source.mkdir()
        if source != empty:
            (source / "orders.csv").write_text("orders\n")
    a = _backend(_view(tmp_path, "a", left, empty))
    b = _backend(_view(tmp_path, "b", right))
    assert not (tmp_path / "a" / "sandbox").exists(), "assembling a session creates nothing"
    outputs = tmp_path / "a" / "outputs"
    other = tmp_path / "b" / "outputs" / "orders.csv"

    command = f"pwd; cat {shlex.quote(str(left / 'orders.csv'))}; echo oops >&2"
    result = a.execute(command)
    assert (result.exit_code, result.truncated) == (0, False)
    assert result.output == f"{outputs}\norders\n\n[stderr] oops"
    # Same contract as the shell the session would use without a sandbox.
    local = LocalShellBackend(root_dir=outputs, virtual_mode=False, inherit_env=True)
    assert (local.execute(command).output, local.execute("exit 3").output) == (
        result.output,
        "<no output>\n\nExit code: 3",
    )
    whitespace = "printf ' ' >&2"
    assert a.execute(whitespace).output == local.execute(whitespace).output == "[stderr] "
    assert (tmp_path / "a" / "sandbox" / "venv" / "pyvenv.cfg").is_file(), "created on first use"

    # T05: another session's output is not there to be read, by the shell or by a file tool.
    hidden = a.execute(f"cat {shlex.quote(str(other))}")
    assert hidden.exit_code != 0 and "No such file or directory" in hidden.output
    assert a.read(str(other)).error
    assert "orders.csv" in str(a.ls(str(left)).entries), "T04: a shared input can be listed"

    # T04: files cross between the file tools and the shell inside one session.
    assert a.write(str(outputs / "note.txt"), "written by the file tool").error is None
    assert a.execute("cat note.txt").output == "written by the file tool"
    a.execute("echo written by the shell > by-shell.txt")
    downloaded = a.download_files([str(outputs / "by-shell.txt")])[0]
    assert (downloaded.error, downloaded.content) == (None, b"written by the shell\n")

    # T04/T05: shared inputs stay read-only for every tool of the session.
    blocked = a.execute(f"touch {shlex.quote(str(left / 'hacked.txt'))}")
    assert blocked.exit_code != 0 and "Read-only file system" in blocked.output
    assert a.write(str(left / "hacked.txt"), "x").error
    assert not (left / "hacked.txt").exists()

    # T04: a shared input is read live, an empty one leaves the private output usable, and
    # reports of the same name belong to the session that wrote them.
    (left / "orders.csv").write_text("orders v2\n")
    assert "orders v2" in a.execute(f"cat {shlex.quote(str(left / 'orders.csv'))}").output
    assert a.ls(str(empty)).entries == [] and a.write(str(outputs / "x.txt"), "x").error is None
    a.execute("echo from a > report.txt")
    b.execute("echo from b > report.txt")
    assert (a.execute("cat report.txt").output, b.execute("cat report.txt").output) == (
        "from a\n",
        "from b\n",
    )

    # T08: each command starts a fresh shell in the output directory.
    assert local.execute("printf %s $DATAAGENT_TEST_MARKER").output == "service-only"
    child = (
        "cd /tmp && export SESSION_MARK=中文 && "
        """python -c 'import os; print(os.getenv("DATAAGENT_TEST_MARKER"), os.environ["SESSION_MARK"])'"""
    )
    assert a.execute(child).output == "None 中文\n"
    assert a.execute('pwd; echo "[$SESSION_MARK]"').output == f"{outputs}\n[]\n"

    # T13: nothing loads a `.env` from the output directory.
    (outputs / ".env").write_text("SESSION_ENV=loaded\n")
    assert a.execute('echo "[$SESSION_ENV]"').output == "[]\n"

    # T13: temporary files persist between the commands of this session and nowhere else.
    a.execute('echo kept > "$TMPDIR/scratch.txt"')
    assert a.execute("cat /tmp/scratch.txt").output == "kept\n"
    assert b.execute("cat /tmp/scratch.txt").exit_code != 0
    state = shlex.quote(str(tmp_path / "a" / "sandbox" / "venv.lock"))
    assert a.execute(f"test -e {state}").exit_code != 0, "the session state is not a file view"

    # The output contract is the local shell's.
    assert a.execute("true").output == "<no output>"
    assert a.execute("").exit_code == 1
    big = a.execute("python3 -c \"print('x' * 200_000)\"")
    assert big.truncated and big.output.endswith("... Output truncated at 100000 bytes.")
    assert b.execute("echo from b").output == "from b\n"


def _listing(reply: str) -> list[str]:
    """What a listing names; its order and the spelling of a directory differ by backend."""
    return sorted(path.rstrip("/") for path in re.findall(r"'([^']+)'", reply))


async def test_sandbox_write_file_rejects_relative_path_before_io(tmp_path, monkeypatch):
    backend = _backend(_view(tmp_path, "relative"))

    async def unexpected_write(*_args, **_kwargs):
        pytest.fail("A relative path reached the sandbox backend")

    monkeypatch.setattr(backend, "awrite", unexpected_write)
    model = ScriptedModel(
        responses=[
            call("write_file", {"file_path": "note.txt", "content": "note"}),
            AIMessage(content="done"),
        ]
    )
    graph = create_deep_agent(
        model=model, backend=backend, middleware=[SessionFilesystemMiddleware(backend=backend)]
    )
    result = await graph.ainvoke({"messages": [HumanMessage(content="Save a note")]})

    (reply,) = [item for item in result["messages"] if isinstance(item, ToolMessage)]
    assert reply.status == "error"
    assert "requires an absolute path" in reply.text


@needs_bwrap
async def test_the_file_tools_answer_as_they_do_without_the_sandbox(tmp_path):
    """Regression: the file operations of the framework parse their helpers' own output, so
    with the sandbox on, searching, listing, reading and writing answer as with it off. A
    search without a directory starts at the session's output directory, not at everything the
    sandbox lets the session see."""
    expected = None
    for root, enabled in ((tmp_path / "plain", False), (tmp_path / "sandboxed", True)):
        root.mkdir()
        runtime = _runtime(root, {"sandbox": {"enabled": enabled}})
        session = runtime.paths.for_session("sess-sandbox").outputs
        shutil.rmtree(session, ignore_errors=True)  # both runs share the Home of this test
        (session / "tables").mkdir(parents=True, exist_ok=True)
        (session / "tables" / "a.csv").write_text("id,city\n1,Oslo\n")
        (session / "empty.txt").write_text("")
        replies = await _run(
            runtime,
            call("glob", {"pattern": "**/*.csv", "path": str(session)}),
            call("glob", {"pattern": "**/*.csv"}),
            call("grep", {"pattern": "Oslo", "path": str(session)}),
            call("grep", {"pattern": "no-such-text", "path": str(session)}),
            call("ls", {"path": str(session)}),
            call("read_file", {"file_path": str(session / "empty.txt")}),
            call("read_file", {"file_path": str(session / "tables" / "a.csv")}),
            call(
                "write_file",
                {"file_path": str(session / "note.txt"), "content": "written by the tool"},
            ),
            call(
                "edit_file",
                {
                    "file_path": str(session / "note.txt"),
                    "old_string": "tool",
                    "new_string": "file tool",
                },
            ),
            call("read_file", {"file_path": str(session / "note.txt")}),
        )
        answers = [
            (
                name,
                _listing(reply) if name == "ls" else reply.replace(str(root), "<Home>"),
            )
            for name, reply in replies
        ]
        if expected is None:
            expected = answers
        assert answers == expected, "the same answers with and without the sandbox"
    assert all("a.csv" in expected[index][1] for index in (0, 1, 2)), expected[:3]
    assert "written by the file tool" in expected[-1][1]


@needs_bwrap
async def test_a_large_search_result_stays_whole_and_silence_stays_empty(tmp_path):
    """Regression: a listing larger than the limit for a command of the model is not cut in
    the middle of a line, and a helper that printed nothing is answered as nothing."""
    view = _view(tmp_path, "a")
    a = _backend(view)
    a.execute("mkdir many && seq 1 1800 | xargs -I{} touch many/file-with-a-longer-name-{}.txt")
    found = a.glob("*.txt", str(view.outputs / "many"))
    assert (found.error, len(found.matches), found.truncated) == (None, 1800, False)
    composite = CompositeBackend(default=a, routes={})
    assert (await composite.aglob("*.csv", ".")).matches == []
    assert (await composite.aglob("*.txt", str(view.outputs / "many"))) == found
    assert a.glob("*.csv", ".").matches == [], "a relative directory is the session's own"
    assert len(a.glob("**/*.txt").matches) == 1800 and len(a.glob("*.txt", "many").matches) == 1800
    assert a.grep("nothing-of-the-kind", ".").matches == []
    assert a.execute("true").output == "<no output>", "a command of the model keeps its contract"


@needs_bwrap
@pytest.mark.parametrize("file_glob", [None, "**/*.py"])
async def test_grep_paths_can_be_passed_directly_to_read_file(tmp_path, file_glob):
    runtime = _runtime(tmp_path, {"sandbox": {"enabled": True}})
    session, _ = runtime.paths.open_session("sess-sandbox", create=True)
    backend = build_filesystem_backend(runtime, session)
    hit = session.outputs / "tables" / "report.py"
    hit.parent.mkdir()
    hit.write_text("city = 'Oslo'")
    (session.outputs / "ignore.txt").write_text("Oslo")
    found = backend.grep("Oslo", glob=file_glob)
    assert found == await backend.agrep("Oslo", glob=file_glob)
    assert found.error is None
    expected = {str(hit)}
    if file_glob is None:
        expected.add(str(session.outputs / "ignore.txt"))
    assert {m["path"] for m in found.matches} == expected
    explicit = backend.grep("Oslo", path=str(hit.parent), glob=file_glob, max_count=1)
    assert explicit.error is None and [m["path"] for m in explicit.matches] == [str(hit)]
    path = next(m["path"] for m in found.matches if m["path"].endswith(".py"))
    replies = await _run(runtime, call("read_file", {"file_path": path}))
    assert "Oslo" in replies[0][1]


async def test_directory_timeout_is_distinct_from_empty_listing(tmp_path, monkeypatch):
    backend = _backend(_view(tmp_path, "listing"))
    for timed_out in (False, True):
        result = bwrap.Completed(124 if timed_out else 0, b"", b"", timed_out=timed_out)
        monkeypatch.setattr(backend, "_run", lambda *args, **kwargs: result)
        listing = backend.ls("/tmp")
        assert listing == await backend.als("/tmp")
        if timed_out:
            assert listing.entries is None and "timed out" in listing.error
        else:
            assert listing.error is None and listing.entries == []


@needs_bwrap
async def test_cancelled_directory_listing_is_not_an_empty_directory(tmp_path, monkeypatch):
    backend = _backend(_view(tmp_path, "listing"))
    assert backend.execute("touch present").exit_code == 0
    assert backend.ls(".").entries
    wait = bwrap.wait

    def cancel(proc, **kwargs):
        assert stop_run_commands(log_context.get()["runId"]) == 1
        return wait(proc, **kwargs)

    monkeypatch.setattr(bwrap, "wait", cancel)
    for method in ("ls", "als"):
        token = log_context.set({"threadId": "listing", "runId": f"cancel-{method}"})
        try:
            listing = backend.ls(".") if method == "ls" else await backend.als(".")
            assert listing.entries is None and "cancelled" in listing.error
        finally:
            log_context.reset(token)


@needs_bwrap
def test_cancellation_does_not_queue_cleanup_behind_an_unrelated_worker(tmp_path):
    view = _view(tmp_path, "saturated")
    backend = _backend(view)
    assert backend.execute("mkfifo pending").exit_code == 0

    async def run():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        release = threading.Event()
        task = asyncio.create_task(backend.aexecute("touch ready && cat pending"))
        try:
            async with asyncio.timeout(5):
                while not (view.outputs / "ready").exists():
                    await asyncio.sleep(0.01)
            other = loop.run_in_executor(None, release.wait, 10)
            task.cancel()
            done, _ = await asyncio.wait({task}, timeout=2)
            assert task in done and task.cancelled()
            assert not other.done()
        finally:
            release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


@needs_bwrap
async def test_async_search_timeout_reaps_only_that_command(tmp_path, monkeypatch):
    view = _view(tmp_path, "search")
    backend = _backend(view, default_timeout=10)
    assert backend.execute("mkfifo pending").exit_code == 0
    token = log_context.set({"threadId": "search", "runId": "search-timeout"})
    wait = bwrap.wait
    jobs = []

    def observe(proc, **kwargs):
        jobs.append(proc)
        return wait(proc, **kwargs)

    monkeypatch.setattr(bwrap, "wait", observe)
    monkeypatch.setattr(core_sandbox, "ASYNC_GREP_TIMEOUT", 1)
    sibling = asyncio.create_task(backend.aexecute("touch ready; sleep 2; echo complete"))
    try:
        async with asyncio.timeout(5):
            while not (view.outputs / "ready").exists():
                await asyncio.sleep(0.01)
        result = await backend.agrep("example", str(view.outputs / "pending"))
        assert result.error and "timed out" in result.error
        assert len(jobs) == 2 and jobs[1].poll() is not None
        assert (await sibling).output == "complete\n"
        assert (await backend.aexecute("echo next")).output == "next\n"
    finally:
        stop_run_commands("search-timeout", wait=True)
        await sibling
        log_context.reset(token)


@needs_bwrap
def test_launcher_is_pinned_before_session_environment_changes(
    tmp_path, monkeypatch, fresh_launcher
):
    _startup(tmp_path, SandboxSettings(enabled=True))
    expected = Path(shutil.which("bwrap")).resolve()
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    view = _view(tmp_path, "a")
    assert bwrap.argv(view, "true")[0] == str(expected)
    assert _backend(view).execute("printf ok").output == "ok"


@needs_bwrap
def test_direct_execution_bounds_both_pipes_and_keeps_exit_status(tmp_path, monkeypatch):
    backend = _backend(_view(tmp_path, "large"))
    assert backend.execute("true").exit_code == 0
    observed = []
    wait = bwrap.wait

    def observe(*args, **kwargs):
        result = wait(*args, **kwargs)
        observed.append((len(result.stdout), len(result.stderr)))
        return result

    monkeypatch.setattr(bwrap, "wait", observe)
    result = backend.execute(
        """python -c "import sys; print('文' * 100001); sys.stderr.write('e' * 2000000); sys.exit(7)" """
    )
    assert result.exit_code == 7 and result.truncated
    assert result.output.startswith("文" * 100000)
    assert result.output.endswith("... Output truncated at 100000 bytes.\n\nExit code: 7")
    assert max(observed[0]) < 500000
    assert backend.execute("printf ok; printf warning >&2").output == "ok\n[stderr] warning"


@needs_bwrap
def test_timeouts_are_checked_before_start_and_end_the_whole_process_group(tmp_path):
    a = _backend(_view(tmp_path, "a"), default_timeout=2)
    for rejected in (0, -1, 121):
        with pytest.raises(ValueError):
            a.execute("touch started.txt", timeout=rejected)
    assert not (tmp_path / "a" / "outputs" / "started.txt").exists(), "refused before any process"
    token = f"sbx-timeout-{tmp_path.name}"
    explicit = a.execute(_sleeper(token), timeout=1)
    assert explicit.exit_code == 124
    assert "timed out after 1 seconds (custom timeout)" in explicit.output
    default = a.execute(_sleeper(token))
    assert default.exit_code == 124 and "timed out after 2 seconds." in default.output
    time.sleep(0.3)
    assert _alive(token) == [], "a timed-out command left processes behind"


@needs_bwrap
@pytest.mark.parametrize("redirect", ["", ">/dev/null 2>&1"])
def test_command_exit_stops_background_children(tmp_path, redirect):
    view = _view(tmp_path, "background")
    result = _backend(view).execute(
        f"(touch ready && sleep 2 && touch late) {redirect} & "
        "while [ ! -f ready ]; do sleep 0.01; done; exit 7",
        timeout=5,
    )
    assert result.exit_code == 7 and (view.outputs / "ready").is_file()
    time.sleep(2.1)
    assert not (view.outputs / "late").exists()


@needs_bwrap
def test_runtime_death_ends_the_command_and_its_background_child(tmp_path):
    view = _view(tmp_path, "runtime-death")
    ready = view.outputs / "ready"
    # A finite task still writes its marker if the shell alone is killed.
    child = (
        "import os, time; from pathlib import Path; "
        "Path('ready').write_text(str(os.getpid())); "
        "time.sleep(1); Path('late').touch()"
    )
    command = f"python -c {shlex.quote(child)} >/dev/null 2>&1 & wait"
    runtime = [sys.executable, "-c", _LATER_PROCESS, str(view.outputs), str(view.sandbox), command]
    with subprocess.Popen(runtime, start_new_session=True) as proc:
        try:
            deadline = time.monotonic() + 20
            while not ready.exists() or not ready.stat().st_size:
                assert proc.poll() is None and time.monotonic() < deadline
                time.sleep(0.01)
            pid = int(ready.read_text())
            with os.fdopen(bwrap.linux_fd("pidfd_open", pid), "rb", buffering=0) as child_fd:
                proc.kill()
                proc.wait(timeout=5)
                assert select.select([child_fd], [], [], 3)[0], "child survived the Runtime"
        finally:
            if proc.poll() is None:
                proc.kill()
    assert not (view.outputs / "late").exists()


@needs_bwrap
async def test_execute_tool_does_not_wait_for_a_background_output_pipe(tmp_path):
    runtime = _runtime(tmp_path, {"sandbox": {"enabled": True}})
    session = runtime.paths.for_session("sess-sandbox")
    command = (
        "(touch ready && sleep 1 && touch late && sleep 10) & "
        "while [ ! -f ready ]; do sleep 0.01; done; echo done; exit 7"
    )
    [(name, reply)] = await _run(runtime, call("execute", {"command": command, "timeout": 2}))
    assert name == "execute" and "done" in reply and "exit code 7" in reply
    assert (session.outputs / "ready").is_file()
    await asyncio.sleep(1.1)
    assert not (session.outputs / "late").exists()


@posix_only
def test_stopping_a_run_ends_its_commands_and_refuses_new_ones(tmp_path):
    """The registry alone: what the backend hands it is a process group leader."""
    commands = RunCommands()
    token = f"sbx-cancel-{os.getpid()}-{tmp_path.name}"

    def spawn():
        return subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(600)", token], start_new_session=True
        )

    with pytest.raises(bwrap.RunStopped, match="cancelled"):
        with commands.launch(tmp_path, "run-1", spawn) as running:
            assert commands.cancel("run-1") == 1
            running.wait()
    assert running.returncode == -signal.SIGKILL
    with pytest.raises(bwrap.RunStopped, match="not started"):
        with commands.launch(tmp_path, "run-1", lambda: pytest.fail("late spawn")):
            pytest.fail("stopped run was accepted")
    assert _alive(token) == [], "a cancelled command left processes behind"


@needs_bwrap
async def test_a_stopped_run_ends_its_sandboxed_commands_including_background_children(tmp_path):
    a = _backend(_view(tmp_path, "a"))
    a.execute("true")
    token = f"sbx-background-{tmp_path.name}"
    context = log_context.set({"threadId": "t", "runId": "run-sandbox", "stage": "run"})
    try:
        tasks = [
            asyncio.create_task(coro)
            for coro in (
                asyncio.to_thread(a.execute, f"{_sleeper(token)} & {_sleeper(token)}"),
                asyncio.to_thread(a.execute, _sleeper(token)),
            )
        ]
        deadline = time.monotonic() + 10
        while len(_alive(token)) < 3 and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        assert len(_alive(token)) == 3, "a child agent and a background process both run"
        assert stop_run_commands("run-sandbox") == 2
        for task in tasks:
            result = await task
            assert (result.exit_code, result.output) == (
                130,
                "Error: Command was cancelled because the run was stopped.",
            )
        deadline = time.monotonic() + 5
        while _alive(token) and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        assert _alive(token) == [], "the background process of the run survived the stop"
        refused = await asyncio.to_thread(a.execute, "touch late.txt")
        assert (refused.exit_code, refused.output) == (
            None,
            "Error: Command was not started because the run was stopped.",
        )
        assert a.upload_files([("late.txt", b"late")])[0].error
        assert a.download_files(["late.txt"])[0].error
        assert not (tmp_path / "a" / "outputs" / "late.txt").exists()
        log_context.set({"threadId": "t", "runId": "run-next", "stage": "run"})
        assert a.execute("echo next turn").output == "next turn\n"
    finally:
        log_context.reset(context)
        for pid in _alive(token):
            os.kill(int(pid), signal.SIGKILL)


def test_reusing_run_id_in_another_session_does_not_inherit_cancellation():
    commands = RunCommands()
    commands.cancel("shared", "a")
    token = log_context.set({"threadId": "a", "runId": "shared"})
    try:
        with pytest.raises(bwrap.RunNotStarted):
            commands.check_active()
        log_context.set({"threadId": "b", "runId": "shared"})
        commands.check_active()
    finally:
        log_context.reset(token)


def test_cancelling_a_run_also_stops_its_sandboxed_commands(monkeypatch):
    from dataagent.server import app as server

    stopped = []
    monkeypatch.setattr(server, "stop_run_commands", lambda *ids: stopped.append(ids))
    handle = server._ActiveRun(server.DEFAULT_AGENT, None, "thread-1")
    app = SimpleNamespace(state=SimpleNamespace(active_runs={"run-1": handle}))
    assert server.cancel_active_run(app, "run-1") is True
    assert handle.event.is_set() and stopped == [("run-1", "thread-1")]
    handle.finished = True
    assert server.cancel_active_run(app, "run-1") is False and stopped == [("run-1", "thread-1")]
    assert server.cancel_active_run(app, "run-2") is False and stopped == [("run-1", "thread-1")]


@needs_bwrap
@pytest.mark.parametrize("mode", ["rest", "a2a", "disconnect"])
async def test_aborted_turn_reaps_running_command(tmp_path, mode, monkeypatch):
    thread = f"turn-{mode}"
    runtime = _runtime(
        tmp_path, {"sandbox": {"enabled": True}}, {"server": {"run_timeout_seconds": 2}}
    )
    session = runtime.paths.for_session(thread)
    view = SandboxView(session.outputs, session.root / "sandbox")
    prepare_environment(view)
    model = ScriptedModel(
        responses=[call("execute", {"command": "touch started; sleep 10; touch late"})]
    )
    async with client_for(runtime, model) as (client, _app):
        jobs = []
        wait = bwrap.wait

        def observe(proc, **kwargs):
            jobs.append(proc)
            return wait(proc, **kwargs)

        monkeypatch.setattr(bwrap, "wait", observe)
        try:
            if mode == "a2a":
                task = task_of(await rpc(client, message("start", thread)))
                assert task["status"]["state"] == "TASK_STATE_FAILED"
            else:
                request = asyncio.create_task(
                    client.post("/api/v1/runs", json=query(thread=thread))
                )
                if mode == "disconnect":
                    while not (session.outputs / "started").exists() and not request.done():
                        await asyncio.sleep(0.02)
                    request.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await request
                else:
                    assert any(event.get("code") == "TIMEOUT" for event in sse(await request))
            assert (session.outputs / "started").exists()
            assert jobs and all(proc.poll() is not None for proc in jobs)
            assert not (session.outputs / "late").exists()
        finally:
            for proc in jobs:
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGKILL)


def test_command_filter_refuses_unknown_abi(monkeypatch):
    monkeypatch.setattr(
        seccomp, "os", SimpleNamespace(uname=lambda: SimpleNamespace(machine="unknown"))
    )
    with pytest.raises(OSError, match="Unsupported session sandbox seccomp architecture"):
        seccomp.command_filter.__wrapped__()


@needs_bwrap
def test_command_filter_blocks_namespace_and_mount_changes_in_children(tmp_path):
    backend = _backend(_view(tmp_path, "a"))
    # Run in a grandchild. clone3 must report ENOSYS so libc can fall back to clone
    # for ordinary threads and subprocesses. Invalid mount targets never change state.
    check = """
import ctypes, errno, os, threading
libc = ctypes.CDLL(None, use_errno=True)
def blocked(fn, *args, expected=errno.EPERM):
    ctypes.set_errno(0)
    assert fn(*args) == -1 and ctypes.get_errno() == expected, (fn, ctypes.get_errno())
# A read-only personality query and an invalid seccomp operation exercise
# OpenSandbox's EACCES policy without changing the child or the host.
personality, seccomp_nr = {"x86_64": (135, 317), "aarch64": (92, 277)}[os.uname().machine]
blocked(libc.syscall, personality, 0xffffffff, expected=errno.EACCES)
blocked(libc.syscall, seccomp_nr, -1, 0, None, expected=errno.EACCES)
blocked(libc.unshare, 0x10000000)  # CLONE_NEWUSER
blocked(libc.unshare, 0)
blocked(libc.setsid, expected=errno.EACCES)
blocked(libc.setpgid, 0, 0, expected=errno.EACCES)
blocked(libc.syscall, 438, -1, -1, 0, expected=errno.EACCES)  # pidfd_getfd
blocked(libc.setns, -1, 0)
blocked(libc.mount, None, None, None, 0, None)
blocked(libc.umount2, None, 0)
blocked(libc.syscall, 428, -1, None, 0)  # open_tree
blocked(libc.syscall, 442, -1, None, 0, None, 0)  # mount_setattr
# CLONE_SIGHAND without CLONE_VM is invalid even without the filter. A
# namespace request must be rejected before the kernel checks that pair.
clone = {"x86_64": 56, "aarch64": 220}[os.uname().machine]
blocked(libc.syscall, clone, 0x10000000 | 0x800, None, None, None, 0)
blocked(libc.syscall, 435, None, 0, expected=errno.ENOSYS)  # clone3
thread = threading.Thread(target=lambda: print('thread ok'))
thread.start()
thread.join()
"""
    child = f"import subprocess,sys; subprocess.run([sys.executable, '-I', '-c', {check!r}], check=True)"
    result = backend.execute("python -c " + shlex.quote(child))
    assert result.exit_code == 0 and "thread ok" in result.output, result.output


@needs_bwrap
def test_invalid_command_filter_refuses_startup_and_execution(tmp_path, monkeypatch):
    view = _view(tmp_path, "a")
    backend = _backend(view)
    assert backend.execute("true").exit_code == 0
    monkeypatch.setattr(bwrap, "command_filter", lambda: b"invalid")
    with pytest.raises(ValueError, match="sandbox startup check failed"):
        _startup(tmp_path, SandboxSettings(enabled=True))
    result = backend.execute("touch unexpected")
    assert result.exit_code is None and "seccomp" in result.output.lower(), result.output
    assert not (view.outputs / "unexpected").exists()


@needs_bwrap
def test_explicit_user_namespace_is_mandatory(tmp_path, monkeypatch):
    # Exercise a real launcher refusing an unsupported flag. No retry with weaker isolation.
    original = bwrap.argv

    def unsupported(view, command):
        args = original(view, command)
        args[args.index("--unshare-user")] = "--unsupported-userns-option"
        return args

    monkeypatch.setattr(bwrap, "argv", unsupported)
    with pytest.raises(ValueError, match="unsupported-userns-option"):
        _startup(tmp_path, SandboxSettings(enabled=True))


@needs_bwrap
def test_command_stderr_with_bwrap_prefix_keeps_the_command_result(tmp_path):
    backend = _backend(_view(tmp_path, "a"))
    result = backend.execute("echo result; echo 'bwrap: report' >&2; exit 1")
    assert result.exit_code == 1
    assert "result" in result.output and "bwrap: report" in result.output
    assert "could not start" not in result.output


@needs_bwrap
async def test_isolation_failure_is_a_tool_error_and_never_a_plain_shell(tmp_path, monkeypatch):
    """T16: the sandbox breaks while the session runs; no operation falls back to the host."""
    runtime = _runtime(tmp_path, {"sandbox": {"enabled": True}})
    outputs = runtime.paths.for_session("sess-sandbox").outputs
    fake = tmp_path / "bwrap"
    fake.write_text(_FAILED_BWRAP)
    fake.chmod(0o755)

    def break_sandbox():
        monkeypatch.setattr(bwrap, "launcher_path", lambda: str(fake))

    replies = await _run(
        runtime,
        call("execute", {"command": "touch escaped.txt"}),
        call("read_file", {"file_path": str(outputs / "x.txt")}),
        call("write_file", {"file_path": str(outputs / "y.txt"), "content": "y"}),
        call("glob", {"pattern": "*.txt", "path": str(outputs)}),
        call("grep", {"pattern": "y", "path": str(outputs)}),
        call("execute", {"command": "echo again"}),
        after_build=break_sandbox,
    )
    names = ["execute", "read_file", "write_file", "glob", "grep", "execute"]
    assert [name for name, _text in replies] == names
    for _name, text in replies:
        assert "Can't mount proc" in text, text
    assert not (outputs / "escaped.txt").exists(), "T16: the command did not run on the host"
    assert not (outputs / "y.txt").exists()


@needs_bwrap
def test_a_sandbox_that_cannot_even_start_is_a_tool_error(tmp_path, monkeypatch):
    """T16: losing the pinned executable fails the tool call."""
    backend = _backend(_view(tmp_path, "a"))
    assert backend.execute("echo warm").exit_code == 0
    monkeypatch.setattr(bwrap, "launcher_path", lambda: str(tmp_path / "removed"))
    gone = backend.execute("echo hi")
    assert gone.exit_code is None and "Cannot start bwrap" in gone.output, gone.output
    listing = backend.execute('python3 -c "\nprint(1)\n" 2>/dev/null')
    assert '"error"' in listing.output and "Cannot start bwrap" in listing.output


# ---------------------------------------------------------------- dependencies


@pytest.mark.skipif(sys.platform != "linux", reason="Linux startup checks")
async def test_hosts_refuse_the_sandbox_before_any_session_exists(
    tmp_path, monkeypatch, fresh_launcher
):
    """T02: an SDK host fails in create_agent, a REST host refuses startup."""
    fake = tmp_path / "bwrap"
    fake.write_text(_FAILED_BWRAP)
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    runtime = _runtime(tmp_path, {"sandbox": {"enabled": True}})
    with pytest.raises(ValueError, match=r"startup check failed: .*Can't mount proc"):
        create_agent(runtime)
    sessions = runtime.paths.for_session("any").root.parent
    assert not sessions.exists() or not any(sessions.iterdir()), "no session was created"

    with pytest.raises(ValueError, match="Can't mount proc"):
        async with client_for(runtime, ScriptedModel(responses=[])):
            pytest.fail("REST must refuse startup when sandbox checks fail")


@needs_bwrap
async def test_a_restarted_service_continues_the_conversation_and_reuses_the_session(
    tmp_path, caplog
):
    """T15: a service that starts again over the same Home picks the conversation up at its
    checkpoint, reads back what was written before, and reuses the session's environment."""
    settings = {"sandbox": {"enabled": True}}
    before = ScriptedModel(
        responses=[
            call(
                "execute",
                {"command": 'echo before > note.txt && echo kept > "$TMPDIR/scratch.txt"'},
            ),
            AIMessage(content="written"),
        ]
    )
    with caplog.at_level(logging.INFO, logger="dataagent.sandbox"):
        runtime = _runtime(tmp_path, settings)
        async with client_for(runtime, before) as (client, _app):
            first = task_of(await rpc(client, message("write it down", "sess-sandbox")))
        assert first["status"]["state"] == "TASK_STATE_COMPLETED", first
        session = runtime.paths.for_session("sess-sandbox")
        assert (session.outputs / "note.txt").read_text().strip() == "before"

        after = ScriptedModel(
            responses=[
                call("read_file", {"file_path": str(session.outputs / "note.txt")}),
                call("execute", {"command": 'cat "$TMPDIR/scratch.txt"'}),
                AIMessage(content="still there"),
            ]
        )
        restarted = _runtime(tmp_path, settings)
        async with client_for(restarted, after) as (client, _app):
            second = task_of(await rpc(client, message("what did I write?", "sess-sandbox")))
    assert second["status"]["state"] == "TASK_STATE_COMPLETED", second
    history = [message.content for message in after.requests[0]]
    assert "write it down" in history and "written" in history, "continued from the checkpoint"
    # The last request carries the whole conversation; its last two tool messages are this turn's.
    replies = [
        message.content for message in after.requests[-1] if isinstance(message, ToolMessage)
    ][-2:]
    assert "before" in replies[0] and "kept" in replies[1], replies
    outcomes = [
        getattr(record, "dataagent_event", {}).get("outcome")
        for record in caplog.records
        if getattr(record, "dataagent_event", {}).get("event") == "sandbox.ready"
    ]
    assert outcomes == ["created", "reused"], outcomes


def _wheel(directory: Path, version: str) -> Path:
    """A real offline installation with no build backend, index or external fixtures."""
    name = "sandbox_sample"
    info = f"{name}-{version}.dist-info"
    wheel = directory / f"{name}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(f"{name}.py", f"version = {version!r}\n")
        archive.writestr(
            f"{info}/METADATA", f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
        )
        archive.writestr(
            f"{info}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        )
        archive.writestr(
            f"{info}/RECORD",
            "".join(f"{path},,\n" for path in [*archive.namelist(), f"{info}/RECORD"]),
        )
    return wheel


@needs_bwrap
def test_session_pip_installs_stay_private(tmp_path):
    """T12, T15: pip works offline, the next process reuses the venv in place."""
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    view = _view(tmp_path, "a", wheels)
    a, b = _backend(view), _backend(_view(tmp_path, "b", wheels))
    check = "python3 -c 'import sandbox_sample as pkg; print(pkg.version)'"
    for backend, version in ((a, "1.0"), (b, "2.0")):
        wheel = _wheel(wheels, version)
        result = backend.execute(f"pip install --no-index {shlex.quote(str(wheel))}")
        assert result.exit_code == 0, result.output
        if backend is a:
            assert b.execute(check).exit_code != 0
    assert not list(view.venv.glob("lib/python*/site-packages/pip"))
    assert a.execute(check).output.strip() == "1.0"
    assert b.execute(check).output.strip() == "2.0"
    with pytest.raises(importlib.metadata.PackageNotFoundError):
        importlib.metadata.version("sandbox_sample")
    later = [sys.executable, "-c", _LATER_PROCESS, str(view.outputs), str(view.sandbox), check]
    restarted = subprocess.run(later, capture_output=True, text=True, check=True)
    assert restarted.stdout == "reused 0 1.0\n", restarted.stderr
    assert a.execute("pip uninstall -y sandbox_sample").exit_code == 0
    assert a.execute(check).exit_code != 0
    assert b.execute(check).output.strip() == "2.0"


@posix_only
def test_reusing_session_rejects_linked_home_without_changing_permissions(tmp_path, monkeypatch):
    monkeypatch.delattr(os, "pidfd_open", raising=False)
    view = _view(tmp_path, "reuse")
    # Exercise POSIX directory handling without launching a Linux-only job.
    (view.venv / "bin").mkdir(parents=True)
    (view.venv / "pyvenv.cfg").touch()
    for name in ("python", "python3", "pip", "pip3"):
        (view.venv / "bin" / name).symlink_to(sys.executable)
    assert prepare_environment(view) == "reused"
    target = tmp_path / "untouched"
    target.mkdir()
    target.chmod(0o750)
    home = view.tmp / "home"
    home.rmdir()
    home.symlink_to(target, target_is_directory=True)
    with pytest.raises(bwrap.SandboxError, match="home"):
        prepare_environment(view)
    assert target.stat().st_mode & 0o777 == 0o750
    home.unlink()
    assert prepare_environment(view) == "reused"
    assert home.stat().st_mode & 0o777 == 0o700


@needs_bwrap
def test_missing_session_interpreter_stops_execution(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="dataagent.sandbox")
    view = _view(tmp_path, "existing")
    backend = _backend(view)
    assert backend.execute("true").exit_code == 0
    config = view.venv / "pyvenv.cfg"
    text = config.read_text()
    (view.venv / "bin/python3").unlink()
    for caller in (backend, _backend(view)):
        result = caller.execute('python3 -c \'open("unexpected", "w")\'')
        assert result.exit_code is None and "venv" in result.output
        assert not (view.outputs / "unexpected").exists()
        assert config.read_text() == text
    event = caplog.records[-1].dataagent_event
    assert event["failure"] == "SandboxError" and event["commandId"]
    assert "toolCallId" not in event


def test_sandbox_cleanup_preserves_outputs_binding_and_other_sessions(tmp_path):
    shared = tmp_path / "input"
    shared.mkdir()
    (shared / "orders.csv").write_text("id")
    runtime = _runtime(tmp_path, {"sandbox": {"enabled": True}})
    paths = runtime.paths
    for name in ("a", "b"):
        session, _ = paths.open_session(
            name, create=True, input_workspaces=(WorkspaceInput("data", shared),)
        )
        (session.outputs / "report").write_text(name)
        for rel in ("venv/package", "tmp/scratch", "venv.lock"):
            path = session.root / "sandbox" / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name)
    a, b = paths.for_session("a"), paths.for_session("b")
    (a.traces / "history").write_text("saved")
    remove_session_sandbox(runtime, "a")
    remove_session_sandbox(runtime, "a")
    assert not (a.root / "sandbox").exists()
    assert (a.outputs / "report").read_text() == "a"
    assert (a.traces / "history").read_text() == "saved"
    assert paths.open_session("a", create=False)[0] == a
    assert (b.outputs / "report").read_text() == "b"
    assert (b.root / "sandbox" / "venv" / "package").read_text() == "b"
    assert (shared / "orders.csv").read_text() == "id"
    adopted = tmp_path / "external"
    adopted.mkdir()
    (adopted / "original").write_text("keep")
    external, _ = paths.open_session("external", create=True, output_dir=adopted)
    (external.root / "sandbox").mkdir()
    remove_session_sandbox(runtime, "external")
    assert not (external.root / "sandbox").exists()
    assert (adopted / "original").read_text() == "keep"


@posix_only
def test_sandbox_cleanup_rejects_redirected_session_state(tmp_path):
    runtime = _runtime(tmp_path, {"sandbox": {"enabled": True}})
    paths = runtime.paths
    a, _ = paths.open_session("a", create=True)
    (a.root / "sandbox").symlink_to(a.outputs, target_is_directory=True)
    (a.outputs / "report").write_text("saved")
    with pytest.raises(ValueError, match="ownership"):
        remove_session_sandbox(runtime, "a")
    assert (a.outputs / "report").read_text() == "saved"


@needs_bwrap
@pytest.mark.parametrize("stop", ["cleanup", "cancel"])
async def test_stop_between_command_and_capture_prevents_a_late_write(tmp_path, monkeypatch, stop):
    runtime = _runtime(tmp_path, {"sandbox": {"enabled": True}})
    session, _ = runtime.paths.open_session("capture", create=True)
    view = SandboxView(session.outputs, session.root / "sandbox")
    backend = _backend(view)
    target = view.outputs / "late"
    entered, release = threading.Event(), threading.Event()
    snapshot = backend._snapshot_capture_target

    def pause(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return snapshot(*args, **kwargs)

    monkeypatch.setattr(backend, "_snapshot_capture_target", pause)
    token = log_context.set({"threadId": "capture", "runId": "pending-save"})
    try:
        task = asyncio.create_task(
            backend.aexecute_with_offload("printf result", str(target), max_inline_bytes=1)
        )
        assert await asyncio.to_thread(entered.wait, 5)
        if stop == "cleanup":
            await asyncio.to_thread(remove_session_sandbox, runtime, "capture")
            assert not view.sandbox.exists()
        else:
            stop_run_commands("pending-save", "capture")
    finally:
        log_context.reset(token)
        release.set()
    result = await task
    assert not result.offloaded and not target.exists()
    if stop == "cleanup":
        assert "cleanup" in result.response.output and not view.sandbox.exists()
    else:
        assert result.response.exit_code == 130 and "cancelled" in result.response.output
    assert backend.execute("echo next").output == "next\n"


@needs_bwrap
async def test_sandbox_cleanup_stops_all_turns_and_unlabelled_commands(tmp_path):
    runtime = _runtime(tmp_path, {"sandbox": {"enabled": True}})
    paths = runtime.paths
    a, b = [paths.open_session(name, create=True)[0] for name in ("a", "b")]
    left = _backend(SandboxView(a.outputs, a.root / "sandbox"))
    right = _backend(SandboxView(b.outputs, b.root / "sandbox"))
    assert left.execute("echo kept > report").exit_code == right.execute("true").exit_code == 0
    marker = f"cleanup-{os.getpid()}-{tmp_path.name}"

    def run(backend, turn):
        ctx = log_context.set({"threadId": "a", "runId": turn} if turn else {})
        try:
            return backend.execute(
                _sleeper(marker if backend is left else marker + "-b"), timeout=15
            )
        finally:
            log_context.reset(ctx)

    tasks = [asyncio.create_task(asyncio.to_thread(run, left, turn)) for turn in ("r1", "r2", None)]
    other = asyncio.create_task(asyncio.to_thread(run, right, None))
    try:
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline and (
            len(_alive(marker)) != 3 or not _alive(marker + "-b")
        ):
            await asyncio.sleep(0.05)
        assert len(_alive(marker)) == 3 and _alive(marker + "-b")
        await asyncio.wait_for(asyncio.to_thread(remove_session_sandbox, runtime, "a"), 5)
        assert not _alive(marker) and _alive(marker + "-b")
        assert not (a.root / "sandbox").exists() and (b.root / "sandbox").is_dir()
        assert all(result.exit_code == 130 for result in await asyncio.gather(*tasks))
        assert (a.outputs / "report").read_text() == "kept\n"
    finally:
        for token in (marker, marker + "-b"):
            for pid in _alive(token):
                try:
                    os.kill(int(pid), signal.SIGKILL)
                except ProcessLookupError:
                    pass
        await asyncio.gather(*tasks, other, return_exceptions=True)
    assert left.execute("cat report").output == "kept\n"
    assert (a.root / "sandbox" / "venv").is_dir()


def test_cleanup_deadline_preserves_busy_sandbox_for_retry(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path, {"sandbox": {"enabled": True}})
    session, _ = runtime.paths.open_session("busy", create=True)
    sandbox = session.root / "sandbox"
    sandbox.mkdir()
    marker = sandbox / "in-use"
    marker.write_text("keep")
    monkeypatch.setattr(bwrap, "_CLEANUP_TIMEOUT", 0.05)
    with bwrap.RUN_COMMANDS.operation(bwrap.RUN_COMMANDS.session(sandbox)):
        with pytest.raises(TimeoutError, match="cleanup"):
            remove_session_sandbox(runtime, "busy")
        assert marker.read_text() == "keep"
    remove_session_sandbox(runtime, "busy")
    assert not sandbox.exists()


async def test_sandbox_cleanup_rejects_new_work_and_allows_retry(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path, {"sandbox": {"enabled": True}})
    session, _ = runtime.paths.open_session("a", create=True)
    sandbox = session.root / "sandbox"
    sandbox.mkdir()
    entered, release = threading.Event(), threading.Event()
    original = shutil.rmtree

    def fail_once(path, *args, **kwargs):
        if path != sandbox:
            return original(path, *args, **kwargs)
        entered.set()
        assert release.wait(5)
        raise PermissionError("busy")

    with monkeypatch.context() as patch:
        patch.setattr(environment.shutil, "rmtree", fail_once)
        task = asyncio.create_task(asyncio.to_thread(remove_session_sandbox, runtime, "a"))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            late = _backend(SandboxView(session.outputs, sandbox))
            patch.setattr(bwrap, "_CLEANUP_TIMEOUT", 0.05)
            with pytest.raises(TimeoutError, match="cleanup"):
                remove_session_sandbox(runtime, "a")
            assert "cleanup" in late.execute("touch late").output
            assert not (session.outputs / "late").exists()
        finally:
            release.set()
        with pytest.raises(PermissionError, match="busy"):
            await task
    remove_session_sandbox(runtime, "a")
    assert not sandbox.exists()


# ---------------------------------------------------------------- through the agent


def _execution_events(caplog):
    events = (getattr(record, "dataagent_event", {}) for record in caplog.records)
    return [event for event in events if event.get("event") == "sandbox.execute"]


@needs_bwrap
async def test_parallel_commands_log_their_own_tool_call(tmp_path, caplog):
    runtime = _runtime(tmp_path, {"sandbox": {"enabled": True}})
    calls = [
        call("execute", {"command": "echo private-marker"}, id="fast"),
        call("execute", {"command": "sleep 3", "timeout": 1}, id="slow"),
    ]
    with caplog.at_level(logging.INFO, logger="dataagent.sandbox"):
        await _run(runtime, AIMessage(content="", tool_calls=[c.tool_calls[0] for c in calls]))
    commands = _execution_events(caplog)
    by_call = {event["toolCallId"]: event for event in commands if "toolCallId" in event}
    assert not by_call["fast"]["timedOut"] and by_call["slow"]["timedOut"]
    assert by_call["fast"]["commandId"] != by_call["slow"]["commandId"]
    assert "private-marker" not in str(commands)
    assert "toolCallId" not in log_context.get()


@needs_bwrap
async def test_sandboxed_session_tool_calls_follow_the_design(tmp_path):
    left = tmp_path / "left"
    left.mkdir()
    (left / "orders.csv").write_text("orders")
    runtime = _runtime(
        tmp_path,
        {
            "sandbox": {"enabled": True},  # T01: this instance opts in
            "input_workspaces": [{"name": "data", "path": str(left)}],
        },
    )
    outputs = runtime.paths.for_session("sess-sandbox").outputs
    replies = await _run(
        runtime,
        call("read_file", {"file_path": str(left / "orders.csv")}),  # T05: readable
        call("execute", {"command": f"echo changed > {shlex.quote(str(left / 'orders.csv'))}"}),
        call("write_file", {"file_path": str(left / "new.txt"), "content": "x"}),
        call("execute", {"command": "echo result > result.txt"}),
        call("read_file", {"file_path": str(outputs / "result.txt")}),  # T04: the file tool sees it
        call("execute", {"command": "python3 -c \"print('y' * 200_000)\""}),  # T11: saved, not lost
        call("execute", {"command": "echo too slow", "timeout": 3601}),  # T09: refused before start
        call("execute", {"command": "echo done"}),
    )
    texts = [text for _name, text in replies]
    assert [name for name, _text in replies] == [
        "read_file",
        "execute",
        "write_file",
        "execute",
        "read_file",
        "execute",
        "execute",
        "execute",
    ]
    assert "orders" in texts[0]
    assert "Read-only file system" in texts[1]
    assert "Read-only file system" in texts[2], "T04: the file tool cannot change a shared input"
    assert "result" in texts[4]
    saved = outputs / "artifacts" / "large_tool_results"
    assert texts[5].startswith("Tool result too large") and str(saved) in texts[5]
    assert [path.stat().st_size for path in saved.iterdir()] == [200_001], "the complete output"
    assert "exceeds maximum allowed (3600s)" in texts[6]
    assert texts[7].startswith("done"), "the session continues after the refused command"
    assert (left / "orders.csv").read_text() == "orders" and not (left / "new.txt").exists()
    assert (outputs / "result.txt").read_text().strip() == "result"

    # T11: what was set aside is read back by its path, a page at a time.
    (read_back,) = await _run(
        runtime, call("read_file", {"file_path": str(next(saved.iterdir())), "limit": 1})
    )
    assert "yyyyy" in read_back[1]


@needs_bwrap
async def test_home_skill_mounts_follow_each_selection_and_hide_namespace_files(tmp_path):
    skills = tmp_path / "home" / "skills"
    alpha, beta = skills / "alpha", skills / "group" / "beta"
    for directory in (alpha, beta):
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(
            f"---\nname: {directory.name}\ndescription: Use {directory.name} now.\n---\n"
        )
        (directory.parent / "other.txt").write_text("not a Skill")
    export = beta / "export.sh"
    export.write_text("echo scratch > /tmp/draft.txt && printf 'amount\\n10\\n' > report.csv\n")
    runtime = _runtime(tmp_path, {"sandbox": {"enabled": True}})
    model = ScriptedModel(responses=[])
    files = [alpha / "SKILL.md", beta / "SKILL.md", skills / "other.txt", beta.parent / "other.txt"]
    command = (
        "for f in "
        + shlex.join(str(f) for f in files)
        + '; do if test -r "$f"; then echo "$f"; fi; done'
    )
    async with client_for(runtime, model) as (client, _):
        for selection, visible in (
            (None, [alpha, beta]),
            (["beta"], [beta]),
            ([], []),
            (None, [alpha, beta]),
        ):
            start = len(model.requests)
            run = command
            if selection == ["beta"]:
                run += " && " + shlex.join(["sh", str(export)])
            model.responses.extend([call("execute", {"command": run}), AIMessage(content="ok")])
            body = query(thread="scoped-skills")
            if selection is not None:
                body["extensionSelection"] = {"skills": selection}
            response = await client.post("/api/v1/runs", json=body)
            assert any(e["type"] == "RUN_FINISHED" for e in sse(response))
            prompt = str(model.requests[start][0].content)
            for path in (alpha, beta):
                assert (f"Use {path.name} now." in prompt) == (path in visible)
            output = str(model.requests[-1][-1].content)
            assert "exit code 0" in output
            for path in files:
                assert (str(path) in output) == (path.parent in visible)
        session = runtime.paths.for_session("scoped-skills")
        assert (session.root / "sandbox/tmp/draft.txt").read_text() == "scratch\n"
        outputs = "/api/v1/sessions/scoped-skills/outputs"
        listing = await client.get(outputs)
        assert [file["path"] for file in listing.json()["data"]["files"]] == ["report.csv"]
        download = await client.get(outputs + "/download", params={"path": "report.csv"})
        assert download.status_code == 200 and download.content == b"amount\n10\n"


@needs_bwrap
def test_home_skill_mount_rejects_directory_alias_outside_home(tmp_path):
    skills = tmp_path / "home/skills"
    (skills / "alpha").mkdir(parents=True)
    (skills / "alpha/SKILL.md").write_text("---\nname: alpha\ndescription: Inside Home.\n---\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "SKILL.md").write_text("---\nname: outside\ndescription: Outside Home.\n---\n")
    (skills / "outside").symlink_to(outside, target_is_directory=True)
    runtime = _runtime(tmp_path, {"sandbox": {"enabled": True}})
    with pytest.raises(ValueError, match="escapes Home"):
        build_graph(
            runtime, model=ScriptedModel(responses=[]), session=runtime.paths.for_session("alias")
        )


@posix_only
def test_home_skill_mount_keeps_available_siblings_during_uninstall(tmp_path, monkeypatch):
    home = tmp_path / "home"
    skills = home / "skills"
    kept, removed = skills / "kept", skills / "removed"
    for folder in (kept, removed):
        folder.mkdir(parents=True)
        (folder / "SKILL.md").touch()
    alias = tmp_path / "alias"
    alias.symlink_to(home, target_is_directory=True)
    entries = discovery._skill_entries

    def uninstall_after_listing(source):
        result = entries(source)
        removed.rename(tmp_path / "uninstalled")
        return result

    monkeypatch.setattr(discovery, "_skill_entries", uninstall_after_listing)
    assert discovery.home_skill_directories(alias, str(skills)) == [str(kept.resolve())]
    assert discovery.home_skill_directories(alias, str(removed)) == []


@needs_bwrap
@pytest.mark.parametrize("origin", ["home", "plugin"])
async def test_subagents_work_in_the_same_session_sandbox(tmp_path, caplog, origin):
    """T04, T06: run an installed Skill, read its output from the parent and reject
    scripts that try to write back into the installation."""
    home = tmp_path / "home"
    root = home if origin == "home" else home / "plugins" / "reporting"
    skill = root / "skills" / "tally"
    script = skill / "scripts" / "tally.py"
    script.parent.mkdir(parents=True)
    if origin == "plugin":
        (root / ".plugin.yaml").write_text(json.dumps({"id": "reporting", "skills": ["skills"]}))
    (skill / "SKILL.md").write_text(
        "---\nname: tally\ndescription: Count the data rows of a CSV file.\n---\n\n"
        "Run scripts/run.sh with the input path and read report.txt from the working directory.\n"
    )
    (skill / "label.txt").write_text("rows")
    (skill.parent / "other.txt").write_text("outside the Skill")
    (script.parent / "helper.py").write_text("def count(rows): return len(rows[1:])\n")
    launcher = script.parent / "run.sh"
    launcher.write_text('#!/bin/sh\nexec python3 "$(dirname "$0")/tally.py" "$@"\n')
    script.write_text(
        "import sys\nfrom pathlib import Path\nfrom helper import count\n"
        "skill = Path(__file__).parents[1]\n"
        "label = (skill / 'label.txt').read_text()\n"
        "rows = Path(sys.argv[1]).read_text().splitlines()\n"
        "Path('report.txt').write_text(f'{label}={count(rows)}')\n"
        "print('sibling visible:', (skill.parent / 'other.txt').exists())\n"
    )
    misplaced = script.parent / "misplaced.py"
    misplaced.write_text(
        "from pathlib import Path\nPath(__file__).with_name('wrong.txt').write_text('wrong')\n"
    )
    shared = tmp_path / "input data"
    shared.mkdir()
    orders = shared / "orders.csv"
    orders.write_text("id,amount\n1,10\n")
    runtime = _runtime(
        tmp_path,
        {
            "sandbox": {"enabled": True},
            "input_workspaces": [{"name": "input", "path": str(shared), "read_only": True}],
        },
        top={"plugins": {"enabled": ["reporting"]}} if origin == "plugin" else None,
    )
    source = Path(bwrap.__file__).with_name("__init__.py")
    config = shlex.quote(str(tmp_path / "config.yaml"))
    inspect_source = f"test ! -e {config} && head -n 1 {shlex.quote(str(source))}"
    session = runtime.paths.for_session("sess-sandbox")
    output = session.outputs / "report.txt"
    model = ScriptedModel(
        responses=[
            call("task", {"subagent_type": "general-purpose", "description": "Count the input"}),
            call("read_file", {"file_path": str(skill / "SKILL.md")}),
            call("read_file", {"file_path": str(script)}),
            call("execute", {"command": shlex.join(["sh", str(launcher), str(orders)])}),
            call("execute", {"command": shlex.join(["python3", str(misplaced)])}),
            call("execute", {"command": f"echo broken > {shlex.quote(str(script))}"}),
            call("execute", {"command": f"cat {shlex.quote(str(orders))}"}),
            call("execute", {"command": f"echo changed > {shlex.quote(str(orders))}"}),
            call("execute", {"command": inspect_source}),
            AIMessage(content="rows=1"),
            call("read_file", {"file_path": str(output)}),
            call("execute", {"command": inspect_source}),
            AIMessage(content="rows=1"),
        ]
    )
    caplog.set_level(logging.INFO, logger="dataagent.sandbox")
    hooks = RecordingCallback()
    await (
        build_graph(runtime, model=model, session=session)
        .with_config(callbacks=[hooks])
        .ainvoke({"messages": [HumanMessage(content="Count the input")]})
    )
    for request in model.requests[:2]:
        assert "Count the data rows of a CSV file." in str(request[0].content)
    outputs = [
        str(details["output"])
        for name, event, details in hooks.events
        if event == "on_tool_end" and name != "task"
    ]
    # The parent task does not execute commands. Each nested tool owns its own logs.
    expected = {
        tool["id"] for msg in model.responses for tool in msg.tool_calls if tool["name"] != "task"
    }
    assert {e["toolCallId"] for e in _execution_events(caplog) if "toolCallId" in e} == expected
    rules, code, run, wrong, overwrite, data, change, child_source, saved, parent_source = outputs
    assert "Session sandbox" in child_source and "Session sandbox" in parent_source
    assert "Run scripts/run.sh" in rules and "from helper import count" in code
    assert "exit code 0" in run and f"sibling visible: {origin == 'plugin'}" in run
    assert output.read_text() == "rows=1" and "rows=1" in saved
    assert "Read-only file system" in wrong and "exit code 1" in wrong
    assert not (script.parent / "wrong.txt").exists()
    assert not (session.outputs / "wrong.txt").exists()
    assert "Read-only file system" in overwrite
    assert "id,amount" in data and "Read-only file system" in change
    assert orders.read_text() == "id,amount\n1,10\n"
    assert script.read_text().startswith("import sys"), "the Skill stays as installed"
    report = next(
        details["output"]
        for name, event, details in hooks.events
        if event == "on_tool_end" and name == "task"
    )
    assert "rows=1" in str(report), "T06: the report reaches the main agent"


@needs_bwrap
def test_unauthorized_resources_stay_invisible_by_every_route(tmp_path):
    """T05: shell, Python, a file tool and path aliases alike cannot reach what is not shared."""
    shared, private = tmp_path / "input", tmp_path / "service"
    for directory in (shared, private):
        directory.mkdir()
    (shared / "orders.csv").write_text("id\n")
    secret = private / "service-secret.yaml"
    secret.write_text("api_key: not-for-sessions\n")
    a = _backend(_view(tmp_path, "a", shared))
    other = tmp_path / "b" / "outputs" / "secret.txt"
    other.parent.mkdir(parents=True)
    other.write_text("not-for-sessions")
    outputs = tmp_path / "a" / "outputs"
    quoted = shlex.quote(str(secret))
    parent = shlex.quote(str(private))
    probes = [
        f"cat {quoted}",
        f"grep -r not-for-sessions {parent}",
        f"ls {parent}",
        f'python3 -c "print(open({str(secret)!r}).read())"',
        "python3 -c \"import subprocess; print(subprocess.run(['cat', "
        f'{str(secret)!r}], capture_output=True).stdout)"',
        f"cat {shlex.quote(str(other))}",
        f"ln -s {quoted} alias.yaml && cat alias.yaml",
        f"ln {quoted} hard.yaml && cat hard.yaml",
        'cat $(dirname "$PWD")/../service/service-secret.yaml',
        f"cat /proc/self/root{quoted} /proc/1/root{quoted}",
    ]
    for probe in probes:
        result = a.execute(probe)
        assert "not-for-sessions" not in result.output, probe
    found = a.execute("find / -name service-secret.yaml 2>/dev/null")
    assert "service-secret" not in found.output, "nothing to find from the sandbox root"
    assert a.read(str(secret)).error and a.read(str(other)).error, "file tools likewise"
    assert not (outputs / "hard.yaml").exists()

    # T07: every operation of the sandbox interface is bound, whoever calls it and with no
    # model tool or approval in between: the interface itself holds the limits.
    assert a.ls(str(private)).error
    assert a.edit(str(secret), "api_key", "x").error and a.delete(str(secret)).error
    assert all(item.error for item in a.download_files([str(secret)]))
    # A path outside the session and outside its /tmp cannot be written at all.
    assert a.write("/opt/nobody/report.txt", "x").error
    assert a.upload_files([("/opt/nobody/report.txt", b"x")])[0].error
    assert all(item.error for item in a.upload_files([(str(shared / "added.txt"), b"x")]))
    # The host's /tmp is the session's own /tmp inside the sandbox, so a host file kept there
    # is invisible to every operation of the interface and stays as it is; what the session
    # writes under /tmp is its own and is covered with the temporary directory checks.
    assert a.read(str(secret)).error
    assert a.glob("**/service-secret.yaml", "/").matches == []
    assert not a.grep("not-for-sessions", ".").matches, "nothing to search from the sandbox"
    assert secret.read_text() == "api_key: not-for-sessions\n"
    assert not (shared / "added.txt").exists() and not Path("/opt/nobody").exists()


@needs_bwrap
async def test_approval_gates_a_sandboxed_command_and_still_bounds_it(tmp_path, monkeypatch):
    """T07: a rejected command never runs; an approved one still cannot leave its session."""
    import dataagent.assembly.graph as assembly

    build = assembly.create_deep_agent
    monkeypatch.setattr(
        assembly,
        "create_deep_agent",
        lambda **kwargs: build(
            **kwargs, interrupt_on={"execute": {"allowed_decisions": ["approve", "reject"]}}
        ),
    )
    shared = tmp_path / "input"
    shared.mkdir()
    orders = shared / "orders.csv"
    orders.write_text("id\n")
    runtime = _runtime(
        tmp_path,
        {
            "sandbox": {"enabled": True},
            "input_workspaces": [{"name": "input", "path": str(shared), "read_only": True}],
        },
    )
    session = runtime.paths.for_session("sess-sandbox")
    model = ScriptedModel(
        responses=[
            call("execute", {"command": "touch ran.txt"}),
            AIMessage(content="went on"),
            call("execute", {"command": "touch ran.txt"}),
            call("execute", {"command": f"echo changed > {orders}"}),
            AIMessage(content="done"),
        ]
    )
    graph = build_graph(runtime, model=model, session=session, checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "sess-sandbox"}}

    async def turn(text, decision):
        result = await graph.ainvoke({"messages": [HumanMessage(content=text)]}, config)
        while "__interrupt__" in result:
            (waiting,) = result["__interrupt__"]
            assert not (session.outputs / "ran.txt").exists() or decision == "approve"
            result = await graph.ainvoke(
                Command(resume={waiting.id: {"decisions": [{"type": decision}]}}), config
            )
        return result

    refused = await turn("run", "reject")
    assert not (session.outputs / "ran.txt").exists(), "a rejected command did not run"
    assert refused["messages"][-1].content == "went on", "the conversation continues"
    allowed = await turn("run again", "approve")
    assert (session.outputs / "ran.txt").exists(), "an approved command ran in the sandbox"
    assert orders.read_text() == "id\n", "approval does not open what the sandbox closes"
    assert "Read-only file system" in str(allowed["messages"][-2].content)
    assert allowed["messages"][-1].content == "done"


@needs_bwrap
async def test_a_session_that_only_converses_gets_no_sandbox(tmp_path):
    """T14: the sandbox of a session is created by its first command, not by the conversation."""
    runtime = _runtime(tmp_path, {"sandbox": {"enabled": True}})
    session = runtime.paths.for_session("sess-sandbox")
    model = ScriptedModel(responses=[AIMessage(content="Hello")])
    await build_graph(runtime, model=model, session=session).ainvoke(
        {"messages": [HumanMessage(content="hi")]}
    )
    assert session.root.exists() and not (session.root / "sandbox").exists()


def test_disabled_sandbox_imports_without_fcntl(tmp_path, monkeypatch):
    script = """
import sys
sys.modules["fcntl"] = None
from dataagent import create_agent
from dataagent.extensions.filesystem_backend import build_filesystem_backend
from dataagent.bootstrap import LaunchOptions, prepare_runtime
from dataagent.core.backends import LocalShellBackend
from pathlib import Path
work = Path(sys.argv[1])
runtime = prepare_runtime(LaunchOptions(cwd=work, config=work / "config.yaml"))
session, inputs = runtime.paths.open_session("disabled", create=True)
assert isinstance(build_filesystem_backend(runtime, session, workspaces=inputs).default, LocalShellBackend)
"""
    _runtime(tmp_path, {})
    subprocess.run([sys.executable, "-B", "-c", script, str(tmp_path)], check=True)
    monkeypatch.setattr(startup.sys, "platform", "win32")
    _startup(tmp_path, SandboxSettings())
    with pytest.raises(ValueError, match="requires Linux"):
        _startup(tmp_path, SandboxSettings(enabled=True))


@posix_only
def test_sandbox_checks_new_and_saved_inputs_against_all_sessions(tmp_path):
    paths = _runtime(tmp_path, {"sandbox": {"enabled": True}}).paths
    b, _ = paths.open_session("b", create=True)
    alias = tmp_path / "alias"
    alias.symlink_to(b.outputs, target_is_directory=True)
    external, _ = paths.open_session("external", create=True, output_dir=tmp_path / "custom")
    for path in (
        tmp_path,
        b.outputs,
        b.artifacts,
        alias,
        paths.state_dir,
        b.root,
        external.outputs,
    ):
        with pytest.raises(ValueError, match="overlap"):
            paths.open_session("a", create=True, input_workspaces=(WorkspaceInput("data", path),))
        assert paths.open_session("a", create=False) is None
    # A pre-sandbox binding is still checked when resumed.
    legacy = replace(paths, sandbox_enabled=False)
    legacy.open_session("legacy", create=True, input_workspaces=(WorkspaceInput("data", alias),))
    with pytest.raises(ValueError, match="overlap"):
        paths.open_session("legacy", create=False)
    assert legacy.open_session("legacy", create=False)
    assert paths.open_session("b", create=False)[0] == b
    assert paths.open_session("a", create=True)


@posix_only
def test_sdk_outputs_cannot_share_the_program_mount_on_bind_or_resume(tmp_path, monkeypatch):
    paths = _runtime(tmp_path, {"sandbox": {"enabled": True}}).paths
    packages = tmp_path / "base" / "site-packages"
    packages.mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(packages, target_is_directory=True)
    previous = site.getsitepackages()
    monkeypatch.setattr(site, "getsitepackages", lambda: [*previous, str(packages)])
    readonly_roots.cache_clear()
    try:
        for target in (alias / "reports", packages.parent):
            with pytest.raises(ValueError, match="overlap"):
                paths.open_session("a", create=True, output_dir=target)
            assert paths.open_session("a", create=False) is None
        assert not (packages / "reports").exists()
        ordinary = replace(paths, sandbox_enabled=False)
        ordinary.open_session("old", create=True, output_dir=packages / "old")
        with pytest.raises(ValueError, match="overlap"):
            paths.open_session("old", create=False)
        a, _ = paths.open_session("a", create=True, output_dir=tmp_path / "external")
        b, _ = paths.open_session("b", create=True)
        assert paths.open_session("a", create=False)[0] == a
        assert a.outputs != b.outputs
    finally:
        readonly_roots.cache_clear()


@posix_only
@pytest.mark.parametrize("first", ["sandbox", "ordinary", "resumed"])
def test_sandbox_inputs_are_reserved_for_both_kinds_of_writers(tmp_path, first):
    paths = _runtime(tmp_path, {"sandbox": {"enabled": True}}).paths
    reader = paths.for_instance("reader")
    writer = replace(paths.for_instance("writer"), sandbox_enabled=False)
    shared = tmp_path / "shared"
    shared.mkdir()
    inputs = (WorkspaceInput("data", shared),)

    def write():
        return writer.open_session("writer", create=True, output_dir=shared / "private")

    def read():
        return reader.open_session("reader", create=True, input_workspaces=inputs)

    if first == "ordinary":
        write()
        with pytest.raises(ValueError, match="overlap"):
            read()
        assert reader.open_session("reader", create=False) is None
        assert writer.open_session("writer", create=False)
        return
    if first == "resumed":
        replace(reader, sandbox_enabled=False).open_session(
            "reader", create=True, input_workspaces=inputs
        )
    original = read()
    with pytest.raises(ValueError, match="overlap"):
        write()
    assert writer.open_session("writer", create=False) is None
    assert not (shared / "private").exists()
    assert reader.open_session("reader", create=False) == original
    assert writer.open_session("writer", create=True, output_dir=tmp_path / "outside")


@posix_only
@pytest.mark.parametrize("skill_first", [False, True])
def test_skill_mounts_and_external_outputs_cannot_overlap(tmp_path, skill_first):
    runtime = _runtime(tmp_path, {"sandbox": {"enabled": True}})
    paths = runtime.paths
    skill = tmp_path / "shared-skill"
    skill.mkdir()
    output = skill / "private"
    reader, _ = paths.open_session("reader", create=True)

    def mount(source):
        return build_filesystem_backend(runtime, reader, skill_sources=[str(source)])

    if skill_first:
        mount(skill)
        with pytest.raises(ValueError, match="overlap"):
            paths.open_session("writer", create=True, output_dir=output)
        assert paths.open_session("writer", create=False) is None
        paths.open_session("writer", create=True, output_dir=tmp_path / "other-output")
    else:
        paths.open_session("writer", create=True, output_dir=output)
        with pytest.raises(ValueError, match="overlap"):
            mount(skill)
        other = tmp_path / "other-skill"
        other.mkdir()
        mount(other)


@posix_only
def test_shared_binding_checks_resolve_each_stored_output_once_per_check(tmp_path, monkeypatch):
    paths = _runtime(tmp_path, {"sandbox": {"enabled": True}}).paths
    first, second = paths.for_instance("first"), paths.for_instance("second")
    external = tmp_path / "outside"
    previous, _ = first.open_session("writer", create=True, output_dir=external)
    roots = tuple(tmp_path / f"skill-{i}" for i in range(8))
    for root in roots:
        root.mkdir()
    inputs = tuple(WorkspaceInput(root.name, root) for root in roots)
    reader, _ = second.open_session("reader", create=True, input_workspaces=inputs)
    calls = []
    resolve = Path.resolve

    def observe(path, *args, **kwargs):
        if path == previous.outputs:
            calls.append(path)
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", observe)
    second.register_sandbox_mounts(reader, roots)
    assert len(calls) == 1
    calls.clear()
    assert second.open_session("reader", create=False)
    assert len(calls) == 1
    # A previous result must never mask a changed alias in a later transaction.
    external.rename(tmp_path / "original")
    external.symlink_to(roots[-1], target_is_directory=True)
    with pytest.raises(ValueError, match="overlap"):
        second.register_sandbox_mounts(reader, roots)
    with pytest.raises(ValueError, match="overlap"):
        second.open_session("reader", create=False)


@needs_bwrap
def test_stopped_run_never_creates_a_venv(tmp_path):
    view = _view(tmp_path, "cold")
    ctx = log_context.set({"runId": "cancel-before-prepare"})
    try:
        stop_run_commands("cancel-before-prepare")
        backend = _backend(view)
        assert "not started" in backend.execute("true").output
        assert backend.upload_files([("late", b"x")])[0].error
        assert not view.venv.exists()
    finally:
        log_context.reset(ctx)


@needs_bwrap
def test_capture_limit_is_reported_and_files_are_private(tmp_path):
    view = _view(tmp_path, "a")
    a = _backend(view)
    b = _backend(_view(tmp_path, "b"))
    cap = 10 * 1024 * 1024
    for size in (200_000, cap - 12, cap - 11, cap - 10, cap + 100):
        path = view.outputs / f"{size}.txt"
        result = a.execute_with_offload(
            f"python -c \"print('BEGIN'); print('x' * {size}); print('END')\"",
            str(path),
            max_inline_bytes=4096,
        )
        assert result.offloaded and result.response.truncated == (size + 11 > cap)
        assert path.stat().st_size == min(size + 11, cap)
        assert path.read_bytes().endswith(b"END\n") == (size + 11 <= cap)
        assert "BEGIN" in str(a.read(str(path), limit=1))
        assert b.read(str(path)).error


@needs_bwrap
def test_failed_capture_never_reports_a_previous_result(tmp_path):
    view = _view(tmp_path, "capture")
    backend = _backend(view)
    assert backend.execute("printf OLD-REPORT > report && chmod 444 report").exit_code == 0
    path = view.outputs / "report"
    result = backend.execute_with_offload("printf NEW-REPORT", str(path), max_inline_bytes=5)
    assert not result.offloaded and "Cannot save" in result.response.output
    assert result.response.exit_code == 0 and not result.response.truncated
    assert "OLD-REPORT" not in result.response.output
    assert path.read_bytes() == b"OLD-REPORT"
    assert not list(path.parent.glob(".capture.*"))
    path.chmod(0o600)
    saved = backend.execute_with_offload("printf NEW-REPORT", str(path), max_inline_bytes=5)
    assert saved.offloaded and saved.response.output == "NEW-REPORT"
    assert path.read_bytes() == b"NEW-REPORT"
    assert not list(path.parent.glob(".capture.*"))


@needs_bwrap
async def test_capture_keeps_command_status_and_reports_storage_errors(tmp_path):
    view = _view(tmp_path, "capture")
    backend = _backend(view, default_timeout=3, max_timeout=4)
    path = view.outputs / "with spaces" / "saved"
    command = "printf start; printf end >&2; exit 130"
    result = await backend.aexecute_with_offload(
        command, str(path), max_inline_bytes=4, max_capture_bytes=8
    )
    assert result.offloaded and not result.response.truncated
    assert result.response.exit_code == 130 and path.read_bytes() == b"startend"
    for cap in (9, 8, 7):
        failed = backend.execute_with_offload(
            command, str(path / "invalid"), max_inline_bytes=4, max_capture_bytes=cap
        )
        assert not failed.offloaded and "Cannot save" in failed.response.output
        assert failed.response.exit_code == 130
        assert failed.response.truncated == (len(b"startend") > cap)
    assert path.read_bytes() == b"startend"
    assert backend.execute("mkfifo blocked").exit_code == 0
    blocked = await backend.aexecute_with_offload(
        "printf data", str(view.outputs / "blocked"), max_inline_bytes=1, timeout=1
    )
    assert not blocked.offloaded and blocked.response.exit_code == 124
    assert "timed out after 1 seconds" in blocked.response.output


@needs_bwrap
async def test_execute_distinguishes_a_save_failure_from_an_output_limit(tmp_path):
    runtime = _runtime(tmp_path, {"sandbox": {"enabled": True}})
    target = runtime.paths.for_session("sess-sandbox").artifacts / "large_tool_results"

    def block_save():
        target.write_text("existing file")

    [(_, reply)] = await _run(
        runtime,
        call("execute", {"command": "python3 -c \"print('x' * 200_000)\""}),
        after_build=block_save,
    )
    assert "Cannot save" in reply and "exit code 0" in reply
    assert "truncated due to size limits" not in reply and "was saved" not in reply
    assert target.read_text() == "existing file"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux startup checks")
def test_startup_refuses_configuration_in_shared_program_directory(tmp_path, monkeypatch):
    program = tmp_path / "program"
    program.mkdir()
    runtime = _runtime(program, {"sandbox": {"enabled": True}})
    monkeypatch.setattr(startup, "readonly_roots", lambda: (program,))
    with pytest.raises(ValueError, match="overlaps private"):
        create_agent(runtime)


@pytest.mark.parametrize("fail_prepare", [True, False])
def test_failed_startup_leaves_existing_probes_intact(tmp_path, monkeypatch, fail_prepare):
    package = tmp_path / "program"
    shared = tmp_path / "input"
    for root in (package, shared):
        root.mkdir()
        (root / ".sandbox-probe").write_text("owned")
    monkeypatch.setattr(startup, "dataagent", SimpleNamespace(__file__=package / "__init__.py"))
    monkeypatch.setattr(startup, "launcher_path", lambda: "/usr/bin/bwrap")

    def prepare(*args, **kwargs):
        if fail_prepare:
            raise bwrap.SandboxError("initialization failed")

    monkeypatch.setattr(startup, "prepare_environment", prepare)
    monkeypatch.setattr(startup, "run", lambda *a, **kw: bwrap.Completed(1, b"", b"failed"))
    with pytest.raises(ValueError, match="startup check failed"):
        startup._verify_isolation(tmp_path / "home", (shared,))
    for root in (package, shared):
        assert (root / ".sandbox-probe").read_text() == "owned"


@needs_bwrap
def test_upload_streams_across_pipe_boundaries_and_handles_early_close(tmp_path):
    view = _view(tmp_path, "upload")
    backend = _backend(view)
    data = bytes(range(256)) * 4096
    failed, saved = backend.upload_files([("missing/file", data), ("saved", data)])
    assert failed.error and not saved.error
    assert (view.outputs / "saved").read_bytes() == data


@needs_bwrap
async def test_download_limits_return_whole_files_in_order(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox_backend, "_DOWNLOAD_FILE_LIMIT", 4)
    monkeypatch.setattr(sandbox_backend, "_DOWNLOAD_BATCH_LIMIT", 6)
    backend = _backend(_view(tmp_path, "downloads"))
    files = [("exact", b"\xff\x00ab"), ("large", b"12345"), ("two bytes", b"cd"), ("empty", b"")]
    assert all(not item.error for item in backend.upload_files(files))
    paths = ["large", "exact", "missing", "exact", "two bytes", "empty", "two bytes"]
    results = await backend.adownload_files(paths)
    assert [item.path for item in results] == paths
    assert [item.content for item in results] == [None, files[0][1], None, None, b"cd", b"", None]
    assert "file" in results[0].error and results[2].error
    assert "batch" in results[3].error and "batch" in results[6].error
    stream, exact = backend.download_files(["/dev/zero", "exact"])
    assert stream.error and stream.content is None
    assert exact.content == files[0][1]


@pytest.fixture
def transfer_backend(tmp_path, monkeypatch):
    backend = CompositeBackend(default=_backend(_view(tmp_path, "transfer")), routes={})
    assert backend.execute("mkfifo pending && echo kept > saved").exit_code == 0
    entered = threading.Event()
    jobs = []
    wait = bwrap.wait

    def observe(proc, **kwargs):
        jobs.append(proc)
        entered.set()
        return wait(proc, **kwargs)

    monkeypatch.setattr(bwrap, "wait", observe)
    return backend, entered, jobs


@needs_bwrap
async def test_cancel_during_transfer_stops_only_its_turn(transfer_backend, caplog):
    caplog.set_level(logging.INFO, logger="dataagent.sandbox")
    backend, entered, _ = transfer_backend
    context = log_context.set({"threadId": "transfer", "runId": "transfer-cancel"})
    try:
        task = asyncio.create_task(backend.adownload_files(["pending", "saved"]))
        assert await asyncio.to_thread(entered.wait, 5)
        assert stop_run_commands("transfer-cancel") == 1
        blocked, skipped = await asyncio.wait_for(task, 5)
        assert blocked.error and skipped.error
        assert any(
            getattr(record, "dataagent_event", {}).get("failure") == "RunStopped"
            for record in caplog.records
        )
    finally:
        log_context.reset(context)
    assert backend.download_files(["saved"])[0].content == b"kept\n"


@needs_bwrap
@pytest.mark.parametrize("action", ["upload", "download"])
async def test_cancelling_one_transfer_reaps_it_and_keeps_the_run_active(
    transfer_backend, action, monkeypatch, caplog
):
    backend, entered, jobs = transfer_backend
    caplog.set_level(logging.INFO, logger="dataagent.sandbox")
    finished = threading.Event()
    batch = getattr(backend.default, f"{action}_files")

    def observe_batch(*args, **kwargs):
        try:
            return batch(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(backend.default, batch.__name__, observe_batch)
    run_id = f"cancel-one-{action}"
    token = log_context.set({"threadId": "transfer", "runId": run_id})
    try:
        transfer = (
            backend.aupload_files([("pending", b"blocked"), ("saved", b"unexpected")])
            if action == "upload"
            else backend.adownload_files(["pending", "saved"])
        )
        task = asyncio.create_task(transfer)
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(jobs) == 1 and jobs[0].poll() is not None
        assert await asyncio.to_thread(finished.wait, 5)
        assert [event["failure"] for event in _execution_events(caplog)] == ["RunStopped"]
        assert (await backend.aexecute("cat saved")).output == "kept\n"
    finally:
        stop_run_commands(run_id, wait=True)
        log_context.reset(token)


@needs_bwrap
async def test_cancelling_delete_after_preflight_preserves_the_file(tmp_path, monkeypatch):
    view = _view(tmp_path, "delete")
    backend = _backend(view)
    assert backend.execute("echo kept > saved").exit_code == 0
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    execute = backend.execute

    def pause_removal(command):
        if not command.startswith("rm "):
            return execute(command)
        entered.set()
        try:
            assert release.wait(5)
            return execute(command)
        finally:
            finished.set()

    with monkeypatch.context() as patch:
        patch.setattr(backend, "execute", pause_removal)
        task = asyncio.create_task(backend.adelete("saved"))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()
        assert await asyncio.to_thread(finished.wait, 5)
    assert (view.outputs / "saved").read_text() == "kept\n"
    assert (await backend.adelete("saved")).error is None
    assert not (view.outputs / "saved").exists()


@needs_bwrap
def test_writable_input_fails_real_mount_check_without_touching_files(tmp_path, monkeypatch):
    shared = tmp_path / "input"
    shared.mkdir()
    argv = bwrap.argv

    def writable_input(view, command):
        args = argv(view, command)
        index = args.index(str(shared))
        assert args[index - 1] == "--ro-bind"
        args[index - 1] = "--bind"
        return args

    monkeypatch.setattr(bwrap, "argv", writable_input)
    with pytest.raises(ValueError, match="shared inputs stay read-only"):
        _startup(tmp_path, SandboxSettings(enabled=True), shared)
    assert not list(shared.iterdir())


@needs_bwrap
def test_cancel_during_venv_creation_allows_a_clean_retry(tmp_path, monkeypatch):
    view = _view(tmp_path, "cancel")
    backend = _backend(view)
    wait = environment.wait

    def cancel(proc, **kwargs):
        assert stop_run_commands("during-create") == 1
        return wait(proc, **kwargs)

    token = log_context.set({"runId": "during-create"})
    try:
        with monkeypatch.context() as patch:
            patch.setattr(environment, "wait", cancel)
            assert backend.execute("touch late").exit_code == 130
        assert not view.venv.exists()
        assert not (view.outputs / "late").exists()
    finally:
        log_context.reset(token)
    assert backend.execute("python -c 'print(42)'").output.strip() == "42"


def test_instance_cleanup_and_saved_inputs_stay_scoped(tmp_path):
    host = _runtime(tmp_path, {"sandbox": {"enabled": True}})
    instance = replace(host, paths=host.paths.for_instance("alpha"))
    sibling = host.paths.for_instance("beta")
    for paths in (host.paths, instance.paths, sibling):
        session = paths.for_session("same")
        (session.root / "sandbox").mkdir(parents=True)
    remove_session_sandbox(instance, "same")
    assert not (instance.paths.for_session("same").root / "sandbox").exists()
    for paths in (host.paths, sibling):
        assert (paths.for_session("same").root / "sandbox").exists()

    for source in (host.paths.state_dir, sibling.instance_home):
        with pytest.raises(ValueError, match="overlaps private"):
            instance.paths.open_session(
                "other", create=True, input_workspaces=(WorkspaceInput("private", source),)
            )
    instance.paths.open_session("allowed", create=True)
    assert instance.paths.open_session("allowed", create=False) is not None
