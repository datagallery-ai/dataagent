"""Create the private session venv once. The service never runs its interpreter."""

import os
import shutil
import site
import subprocess
import sys
import sysconfig
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

from dataagent.bootstrap.paths import RuntimePaths, ensure_private_dir, session_root
from dataagent.bootstrap.sandbox_mounts import interpreter_path
from dataagent.diagnostics.logging import log_context
from dataagent.diagnostics.render import log_event
from dataagent.sandbox.bwrap import LOG, RUN_COMMANDS, SandboxError, SandboxView, wait

_CREATE_TIMEOUT = 120
_PIP_SHIM = '#!/bin/sh\nexec "$(dirname "$0")/python" -m pip "$@"\n'
_BASE_PTH = "dataagent_base_environment.pth"


def check_entrypoints(venv: Path) -> None:
    """A missing executable could otherwise select the service's next PATH entry."""
    if venv.is_symlink() or not (venv / "pyvenv.cfg").is_file():
        raise SandboxError(f"Invalid session venv: {venv}")
    for name in ("python", "python3", "pip", "pip3"):
        path = venv / "bin" / name
        if not path.is_file() or not os.access(path, os.X_OK):
            raise SandboxError(f"Missing or non-executable session venv entry: {path}")


def _prepare_tmp(view: SandboxView) -> None:
    """The session can replace tmp/home. Never chmod a path it controls by name."""
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    with ExitStack() as stack:
        parent = os.open(view.sandbox, flags)
        stack.callback(os.close, parent)
        for name in ("tmp", "home"):
            with suppress(FileExistsError):
                os.mkdir(name, 0o700, dir_fd=parent)
            try:
                parent = os.open(name, flags, dir_fd=parent)
            except OSError as exc:
                raise SandboxError(f"Cannot open private sandbox directory {name}: {exc}") from exc
            stack.callback(os.close, parent)
            os.fchmod(parent, 0o700)


def prepare_environment(view: SandboxView) -> str:
    """Reuse the session's files as-is. Only a missing venv triggers creation."""
    ensure_private_dir(view.sandbox)
    _prepare_tmp(view)
    view.outputs.mkdir(parents=True, exist_ok=True)
    # Venv scripts embed absolute paths. Build in place while holding the lock
    # so a second backend cannot observe a partially initialized directory.
    with _locked(view.sandbox / "venv.lock"):
        RUN_COMMANDS.check_active()
        if os.path.lexists(view.venv):
            check_entrypoints(view.venv)
            return "reused"
        try:
            _create(view)
            check_entrypoints(view.venv)
        except BaseException:
            # Only remove the incomplete directory created by this attempt.
            shutil.rmtree(view.venv, ignore_errors=True)
            raise
        return "created"


def _create(view: SandboxView) -> None:
    options = ["--without-pip"]
    if sys.prefix == sys.base_prefix:
        options.append("--system-site-packages")

    def spawn():
        return subprocess.Popen(
            [str(interpreter_path()), "-m", "venv", *options, str(view.venv)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )

    with RUN_COMMANDS.launch(view.sandbox, log_context.get().get("runId"), spawn) as proc:
        result = wait(proc, timeout=_CREATE_TIMEOUT)
    if result.exit_code != 0:
        detail = (result.stderr + result.stdout).decode("utf-8", "replace").strip()
        if result.timed_out:
            detail = "timed out"
        raise SandboxError("Cannot create the session Python environment: " + detail[-400:])
    _finish(view.venv)


def _site_packages() -> Path:
    """Location of ``site-packages`` inside a virtual environment, relative to its root."""
    home = {"base": "/virtualenv", "platbase": "/virtualenv"}
    return Path(sysconfig.get_path("purelib", scheme="posix_prefix", vars=home)).relative_to(
        "/virtualenv"
    )


def _finish(venv: Path) -> None:
    """Reach pip and the base packages without copying them into the session."""
    for name in ("pip", "pip3"):
        shim = venv / "bin" / name
        shim.write_text(_PIP_SHIM, encoding="utf-8")
        shim.chmod(0o755)
    if sys.prefix != sys.base_prefix:
        # The service venv is not part of the base interpreter's site-packages.
        base = sorted({Path(path).resolve() for path in site.getsitepackages()})
        (venv / _site_packages() / _BASE_PTH).write_text(
            "".join(f"{path}\n" for path in base), encoding="utf-8"
        )


@contextmanager
def _locked(path: Path):
    """Hold an exclusive advisory lock, so processes of one session build in turn."""
    import fcntl

    path.touch()
    with path.open("r+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def remove_session_sandbox(paths: RuntimePaths, thread_id: str) -> None:
    """Stop local session processes and remove only their private runtime directory."""
    root = session_root(
        paths.instance_home, paths.user_id, thread_id, scoped=paths.agent_id is not None
    )
    expected = paths.instance_home / "runtime" / "users" / paths.user_id / "sessions" / thread_id
    target = root / "sandbox"
    if root != expected or target.resolve() != target:
        raise ValueError("Cannot verify ownership of session sandbox")
    try:
        with RUN_COMMANDS.cleanup(target):
            if target.exists():
                shutil.rmtree(target)
    except OSError:
        LOG.exception("Session sandbox cleanup failed", extra={"threadId": thread_id})
        raise
    log_event(LOG, "sandbox.cleanup", secrets=(), stage="cleanup", threadId=thread_id)
