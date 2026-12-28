"""Build and start one session sandbox with Bubblewrap: a read-only allow-list plus private writes.

Bubblewrap builds the view from the service's own filesystem, so every path stays real:
a shared input, the session outputs and the installed program are reached at the paths the
model is told about. Commands share the service's PID namespace and read-only procfs,
so process arguments are visible across sessions. ``argv`` and ``environment`` describe
a view, ``run`` starts one command in it and ``RunCommands`` groups running commands by the
turn that started them.
"""

import asyncio
import json
import logging
import os
import select
import selectors
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from weakref import WeakValueDictionary

from dataagent.bootstrap.sandbox_mounts import readonly_roots
from dataagent.diagnostics.logging import log_context
from dataagent.sandbox._supervisor import SupervisedCommand, linux_fd
from dataagent.sandbox.seccomp import command_filter

# One component for every sandbox event; the run context adds thread, run and stage.
LOG = logging.getLogger("dataagent.sandbox")

BWRAP = "bwrap"
_CLEANUP_TIMEOUT = 5


@cache
def launcher_path() -> str:
    """Pin the host executable before constructing any session's PATH."""
    path = shutil.which(BWRAP)
    if not path or not os.path.isabs(path):
        raise SandboxError(
            "dataagent.sandbox.enabled requires bwrap on PATH in an absolute directory"
        )
    return os.path.realpath(path)


@dataclass(frozen=True)
class SandboxView:
    """What one session's commands can reach. ``inputs`` and ``shared`` are read-only."""

    outputs: Path
    sandbox: Path
    inputs: tuple[Path, ...] = ()
    shared: tuple[Path, ...] = ()

    @property
    def venv(self) -> Path:
        return self.sandbox / "venv"

    @property
    def tmp(self) -> Path:
        return self.sandbox / "tmp"


def _below_tmp(path: Path) -> bool:
    """Whether a path the session must see lies below a directory shown as the session's own."""
    return any(path.is_relative_to(shown) for shown in (Path("/tmp"), Path("/var/tmp")))


def argv(view: SandboxView, command: str) -> list[str]:
    """Wrap one shell command in its session view. ``command`` is passed as a single argument."""
    # Docker protects /proc/sys. Bubblewrap's --disable-userns needs to write
    # there, so the mandatory command filter blocks nested namespaces instead.
    args = [
        launcher_path(),
        "--unshare-user",
        "--unshare-ipc",
        "--unshare-uts",
        "--die-with-parent",
    ]
    # Adapted from OpenSandbox release-1.3.1, isolation/bwrap.go (Apache-2.0,
    # Copyright 2026 The OpenSandbox Authors). Start empty, never bind the host root.
    roots = readonly_roots()
    for root in roots:
        if not _below_tmp(root):
            args += ["--ro-bind", str(root), str(root)]
    # /tmp and /var/tmp show the session's temporary directory. They come before anything
    # else the session must see below them: those are mounted afterwards, on top of them.
    tmp = str(view.tmp)
    below_tmp = (root for root in roots if _below_tmp(root))
    args += ["--bind", tmp, "/tmp", "--bind", tmp, "/var/tmp"]
    for path in (*below_tmp, *view.inputs, *view.shared):
        args += ["--ro-bind", str(path), str(path)]
    for path in (view.tmp, view.venv, view.outputs):
        args += ["--bind", str(path), str(path)]
    # Keep the container's PID mapping and masked paths together. Mount these
    # last so that session bindings cannot shadow the read-only procfs.
    args += ["--dev", "/dev", "--ro-bind", "/proc", "/proc"]
    args += ["--chdir", str(view.outputs), "--", "/bin/sh", "-c", command]
    return args


def environment(view: SandboxView) -> dict[str, str]:
    """Start each launcher with session paths and a fixed locale, independent of the service."""
    return {
        "HOME": str(view.tmp / "home"),
        "TMPDIR": str(view.tmp),
        "VIRTUAL_ENV": str(view.venv),
        "PATH": f"{view.venv}/bin:/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
    }


class SandboxError(RuntimeError):
    """The sandbox itself could not be built or used. The command did not run unsandboxed."""


@dataclass(frozen=True)
class Completed:
    exit_code: int
    stdout: bytes
    stderr: bytes
    timed_out: bool = False
    truncated: bool = False


def _kill(proc: subprocess.Popen) -> None:
    """End the command group, including children kept in it by the command filter."""
    if isinstance(proc, SupervisedCommand):
        proc.stop()
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def start(
    view: SandboxView, command: str, *, status_fd: int, stdin: bool = False
) -> subprocess.Popen:
    """Start a supervised command in its own process group inside the view."""
    command_args = argv(view, command)
    try:
        # Cache the bytes only. Parallel launches must not share a file offset.
        with os.fdopen(linux_fd("memfd_create", "dataagent-seccomp"), "wb") as policy:
            policy.write(command_filter())
            policy.seek(0)
            return SupervisedCommand(
                command_args,
                status_fd=status_fd,
                policy_fd=policy.fileno(),
                stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=environment(view),
                cwd=str(view.outputs),
                start_new_session=True,
            )
    except OSError as exc:
        raise SandboxError(f"Cannot start {BWRAP}: {exc}") from exc


def _leader_fd(proc: subprocess.Popen):
    try:
        fd = linux_fd("pidfd_open", proc.pid)
    except OSError as exc:
        raise OSError(f"pidfd_open is required for sandbox command cleanup: {exc}") from exc
    return os.fdopen(fd, "rb", buffering=0)


def _collect(
    proc: subprocess.Popen, timeout: float, stdin: bytes | None, limit: int | None
) -> tuple[bytes, bytes, bool]:
    """Drain both pipes and stop background children as soon as the leader exits."""
    deadline = time.monotonic() + timeout
    stdout, stderr = bytearray(), bytearray()
    pending = memoryview(stdin or b"")
    truncated = False
    with (
        proc.stdout,
        proc.stderr,
        proc.stdin or nullcontext(),
        selectors.DefaultSelector() as pipes,
        _leader_fd(proc) as leader,
    ):
        pipes.register(leader, selectors.EVENT_READ)
        pipes.register(proc.stdout, selectors.EVENT_READ, stdout)
        pipes.register(proc.stderr, selectors.EVENT_READ, stderr)
        if proc.stdin:
            if pending:
                pipes.register(proc.stdin, selectors.EVENT_WRITE)
            else:
                proc.stdin.close()
        while pipes.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(proc.args, timeout)
            for key, _ in pipes.select(remaining):
                if key.fileobj is leader:
                    # A background process may keep the pipes open or redirect both.
                    # Kill the group before wait() can release its leader's PID.
                    pipes.unregister(leader)
                    _kill(proc)
                    continue
                if key.fileobj is proc.stdin:
                    try:
                        written = os.write(key.fd, pending[: select.PIPE_BUF])
                        pending = pending[written:]
                    except BrokenPipeError:
                        pending = pending[:0]
                    if not pending:
                        pipes.unregister(proc.stdin)
                        proc.stdin.close()
                    continue
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    pipes.unregister(key.fd)
                    continue
                available = len(chunk) if limit is None else limit - len(key.data)
                truncated |= len(chunk) > available
                key.data.extend(chunk[:available])
        proc.wait(timeout=max(0, deadline - time.monotonic()))
    return bytes(stdout), bytes(stderr), truncated


def wait(
    proc: subprocess.Popen,
    *,
    timeout: float,
    stdin: bytes | None = None,
    output_limit: int | None = None,
) -> Completed:
    """Collect a started command. At ``timeout`` its whole process group is ended."""
    try:
        stdout, stderr, truncated = _collect(proc, timeout, stdin, output_limit)
    except subprocess.TimeoutExpired:
        _kill(proc)
        proc.wait()
        return Completed(124, b"", b"", timed_out=True)
    except OSError as exc:
        _kill(proc)
        proc.wait()
        raise SandboxError(f"Cannot collect sandbox output: {exc}") from exc
    return Completed(proc.returncode, stdout, stderr, truncated=truncated)


def run(
    view: SandboxView,
    command: str,
    *,
    stdin: bytes | None = None,
    timeout: float,
    output_limit: int | None = None,
) -> Completed:
    """Run one shell command inside the view to completion."""
    if stdin is not None and output_limit is not None:
        raise ValueError("Bounded command output requires closed stdin")
    run_id = log_context.get().get("runId")
    try:
        reader, writer = os.pipe()
    except OSError as exc:
        raise SandboxError(f"Cannot open {BWRAP} status pipe: {exc}") from exc
    with os.fdopen(reader, "rb") as status:
        with (
            os.fdopen(writer, "wb"),
            RUN_COMMANDS.launch(
                view.sandbox,
                run_id,
                lambda: start(view, command, status_fd=writer, stdin=stdin is not None),
            ) as proc,
        ):
            result = wait(proc, stdin=stdin, timeout=timeout, output_limit=output_limit)
        # Both launcher and command can exit 1 and print "bwrap: ...". Only a completed
        # command has an exit-code record. The earlier child-pid precedes mount setup.
        if result.exit_code == 1 and not any("exit-code" in json.loads(line) for line in status):
            raise SandboxError(
                "Session sandbox could not start: "
                + result.stderr.decode("utf-8", "replace").strip()[:300]
            )
        return result


class RunStopped(SandboxError):
    """The owning turn was stopped before or during this command."""


class RunNotStarted(RunStopped):
    """No subprocess was launched."""


class _Job:
    def __init__(self, proc: subprocess.Popen):
        self.proc = proc
        self.cancelled = False


class _Run:
    def __init__(self) -> None:
        self.cancelled = False
        self.marked = time.monotonic()
        self.jobs: set[_Job] = set()
        self.on_empty: Callable[[], None] | None = None

    def stop(self) -> int:
        self.cancelled = True
        self.marked = time.monotonic()
        for job in self.jobs:
            job.cancelled = True
            _kill(job.proc)
        return len(self.jobs)


class _Session:
    """Shared by backends for one private runtime directory, even without a run ID."""

    def __init__(self):
        self.jobs: set[_Job] = set()
        self.active = 0
        self.cleaning = False
        self.generation = 0


class RunCommands:
    """Sandboxed commands grouped by run, so stopping a run ends every command it started.

    Launch and registration are atomic with respect to cancellation. Waiting is concurrent.
    """

    _STALE_AFTER = 3600.0

    def __init__(self) -> None:
        self._lock = threading.Condition()
        self._sessions: WeakValueDictionary[Path, _Session] = WeakValueDictionary()
        self._runs: dict[tuple[str | None, str], _Run] = {}
        self._call = ContextVar[_Run | None]("sandbox_async_call", default=None)

    async def run_async(self, function, /, *args, **kwargs):
        """Cancel only this worker's processes if the caller stops waiting for its result."""
        call = _Run()
        token = self._call.set(call)
        try:
            return await asyncio.to_thread(function, *args, **kwargs)
        except asyncio.CancelledError:
            # The default executor may be saturated. Let the last exiting
            # command wake this task directly, even with a single worker.
            loop = asyncio.get_running_loop()
            deadline = loop.time() + _CLEANUP_TIMEOUT
            drained = asyncio.Event()
            with self._lock:
                if not call.stop():
                    raise
                call.on_empty = lambda: loop.call_soon_threadsafe(drained.set)
            try:
                async with asyncio.timeout_at(deadline):
                    await drained.wait()
            except TimeoutError:
                LOG.warning("Timed out waiting for sandbox command cleanup")
            finally:
                with self._lock:
                    call.on_empty = None
            raise
        finally:
            self._call.reset(token)

    def _drain(self, group: _Run, run_id: str | None = None) -> None:
        with self._lock:
            if not self._lock.wait_for(lambda: not group.jobs, timeout=_CLEANUP_TIMEOUT):
                LOG.warning(
                    "Timed out waiting for sandbox command cleanup",
                    extra={"runId": run_id or log_context.get().get("runId")},
                )

    def _prune(self) -> None:
        """Forget finished runs; a cancelled one stays long enough to refuse late commands."""
        now = time.monotonic()
        expired = [
            run_id
            for run_id, run in self._runs.items()
            if not run.jobs and (not run.cancelled or now - run.marked > self._STALE_AFTER)
        ]
        for run_id in expired:
            del self._runs[run_id]

    def call_cancelled(self) -> bool:
        call = self._call.get()
        return call is not None and call.cancelled

    def check_active(self) -> None:
        if self.call_cancelled():
            raise RunNotStarted("Command was not started because the call was cancelled.")
        context = log_context.get()
        run_id = context.get("runId")
        if run_id is None:
            return
        with self._lock:
            self._prune()
            run = self._runs.get((context.get("threadId"), run_id))
            if run and run.cancelled:
                raise RunNotStarted("Command was not started because the run was stopped.")

    def session(self, sandbox: Path) -> _Session:
        with self._lock:
            return self._sessions.setdefault(sandbox, _Session())

    @contextmanager
    def operation(self, session: _Session, generation: int | None = None):
        """Keep the session alive during preparation and execution."""
        with self._lock:
            if session.cleaning:
                raise RunNotStarted("Session sandbox cleanup is in progress.")
            if generation is not None and generation != session.generation:
                raise SandboxError("Session sandbox cleanup invalidated the pending operation.")
            session.active += 1
        try:
            yield
        finally:
            with self._lock:
                session.active -= 1
                self._lock.notify_all()

    @contextmanager
    def cleanup(self, sandbox: Path):
        """Stop this session and drain its callers before removing any runtime files."""
        session = self.session(sandbox)
        deadline = time.monotonic() + _CLEANUP_TIMEOUT

        def wait_until(ready):
            if not self._lock.wait_for(ready, timeout=deadline - time.monotonic()):
                raise TimeoutError("Session sandbox cleanup timed out. Retry when idle.")

        with self._lock:
            wait_until(lambda: not session.cleaning)
            session.cleaning = True
        try:
            with self._lock:
                for job in session.jobs:
                    job.cancelled = True
                    _kill(job.proc)
                wait_until(lambda: not session.jobs and not session.active)
                session.generation += 1
            yield
        finally:
            with self._lock:
                session.cleaning = False
                self._lock.notify_all()

    @contextmanager
    def launch(self, sandbox: Path, run_id: str | None, spawn):
        session = self.session(sandbox)
        with self._lock:
            if session.cleaning:
                raise RunNotStarted("Session sandbox cleanup is in progress.")
            groups = []
            if call := self._call.get():
                groups.append(call)
            if run_id is not None:
                self._prune()
                key = (log_context.get().get("threadId"), run_id)
                groups.append(self._runs.setdefault(key, _Run()))
            if any(group.cancelled for group in groups):
                raise RunNotStarted("Command was not started because the run was stopped.")
            job = _Job(spawn())
            session.jobs.add(job)
            for group in groups:
                group.jobs.add(job)
        try:
            yield job.proc
        finally:
            with self._lock:
                for group in groups:
                    group.jobs.discard(job)
                    if not group.jobs and group.on_empty is not None:
                        group.on_empty()
                session.jobs.discard(job)
                self._lock.notify_all()
        if job.cancelled:
            raise RunStopped("Command was cancelled because the run was stopped.")

    def cancel(self, run_id: str, thread_id: str | None = None, *, wait: bool = False) -> int:
        """Mark the run cancelled and end each of its running process groups."""
        with self._lock:
            self._prune()
            key = (thread_id or log_context.get().get("threadId"), run_id)
            run = self._runs.setdefault(key, _Run())
            count = run.stop()
        if wait and count:
            self._drain(run, run_id)
        return count


RUN_COMMANDS = RunCommands()
