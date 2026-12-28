"""Startup checks for session isolation: static path conflicts, then one real sandbox."""

import os
import shlex
import shutil
import sys
from pathlib import Path
from secrets import token_hex

import dataagent
from dataagent.bootstrap.paths import RuntimePaths, ensure_private_dir, paths_overlap
from dataagent.config.settings import SandboxSettings
from dataagent.diagnostics.render import log_event
from dataagent.sandbox.bwrap import (
    LOG,
    SandboxError,
    SandboxView,
    launcher_path,
    readonly_roots,
    run,
)
from dataagent.sandbox.environment import prepare_environment

# The agent framework's filesystem middleware rejects a per-call timeout above this value.
# test_session_sandbox pins this constant to that middleware's own default.
FRAMEWORK_TIMEOUT_CEILING = 3600
_CHECK_TIMEOUT = 60
_DOCKER_HINT = (
    "In Docker, check that seccomp and AppArmor allow Bubblewrap to create user namespaces, "
    "bind /proc read-only and perform mount, umount2 and pivot_root during setup."
)
_CONTAINER_MARKERS = ("/.dockerenv", "/run/.containerenv")
_VERIFIED: set[tuple] = set()


def check_session_sandbox(settings: SandboxSettings, paths: RuntimePaths) -> None:
    """Refuse an isolation setup that could not hold. Raises ``ValueError`` before any session."""
    if not settings.enabled:
        return
    inputs = tuple(item.path for item in paths.workspaces)
    output_root, state_dir = paths.output_root, paths.state_dir
    private_files = paths.private_mount_paths
    key = (paths.instance_home, output_root, state_dir, private_files, inputs)
    try:
        if sys.platform != "linux":
            raise ValueError("dataagent.sandbox.enabled requires Linux")
        if settings.max_timeout > FRAMEWORK_TIMEOUT_CEILING:
            raise ValueError(
                "dataagent.sandbox.max_timeout must not exceed "
                f"{FRAMEWORK_TIMEOUT_CEILING} seconds, the limit the agent framework applies "
                "to each tool call"
            )
        if key in _VERIFIED:
            return
        for workspace in inputs:
            # A read-only input can neither contain a directory sessions write to, nor the
            # private state of every session.
            for name, area in (
                ("session output root", output_root),
                ("session runtime", state_dir),
            ):
                if paths_overlap(workspace, area):
                    raise ValueError(
                        f"Input workspace overlaps the {name} directory, so it could not stay "
                        f"read-only and private: {workspace}"
                    )
        for root in (*readonly_roots(), *inputs):
            if any(paths_overlap(root, path) for path in (output_root, state_dir, *private_files)):
                raise ValueError(f"Sandbox mount overlaps private data or configuration: {root}")
        _verify_isolation(paths.instance_home, inputs)
    except (ValueError, OSError) as error:
        log_event(LOG, "sandbox.startup", secrets=(), stage="startup", error=str(error))
        raise
    _VERIFIED.add(key)


def _docker_hint() -> str:
    """The container permissions Bubblewrap needs; only meaningful inside a container."""
    inside = any(Path(marker).exists() for marker in _CONTAINER_MARKERS)
    return f" {_DOCKER_HINT}" if inside else ""


def _namespace_probe() -> str:
    """Verify the private namespaces and the service's read-only process view."""
    names = ("user", "mnt", "ipc", "uts")
    host = {name: os.readlink(f"/proc/self/ns/{name}") for name in names}
    pid_ns = os.readlink("/proc/self/ns/pid")
    script = f"""
import ctypes, errno, os
for name, parent in {host!r}.items():
    if os.readlink('/proc/self/ns/' + name) == parent:
        raise SystemExit('shared namespace: ' + name)
if os.readlink('/proc/self/ns/pid') != {pid_ns!r}:
    raise SystemExit('expected the service PID namespace')
if int(os.readlink('/proc/self')) != os.getpid():
    raise SystemExit('/proc does not match the PID namespace')
for path in ('/proc', '/proc/sys'):
    if not os.statvfs(path).f_flag & os.ST_RDONLY:
        raise SystemExit(path + ' must be read-only')
libc = ctypes.CDLL(None, use_errno=True)
if libc.unshare(0) != -1 or ctypes.get_errno() != errno.EPERM:
    raise SystemExit('missing namespace filter')
# An invalid group ID cannot change the probe's group, even without a filter.
if libc.setpgid(0, -1) != -1 or ctypes.get_errno() != errno.EACCES:
    raise SystemExit('missing process group filter')
"""
    return f'"$VIRTUAL_ENV/bin/python" -I -S -c {shlex.quote(script)}'


def _verify_isolation(home: Path, inputs: tuple[Path, ...]) -> None:
    """Start one throwaway sandbox and confirm the view it gives a session."""
    try:
        launcher_path()
    except SandboxError as exc:
        raise ValueError(str(exc)) from exc
    namespace_probe = _namespace_probe()
    checks = home / "runtime" / "sandbox-check"
    base = checks / f"{os.getpid()}-{token_hex(4)}"
    ensure_private_dir(base)
    probe, other = base / "input", base / "other" / "outputs"
    probe.mkdir()
    (probe / "marker").write_text("shared input\n", encoding="utf-8")
    other.mkdir(parents=True)
    inputs = inputs or (probe,)
    view = SandboxView(outputs=base / "outputs", sandbox=base / "sandbox", inputs=inputs)
    package = Path(dataagent.__file__).resolve().parent

    # Check the mount flag inside the namespace. A write probe could mutate
    # user files even when startup ultimately fails.
    def stays_readonly(path: Path) -> str:
        script = "import os,sys; sys.exit(not (os.statvfs(sys.argv[1]).f_flag & os.ST_RDONLY))"
        return f'"$VIRTUAL_ENV/bin/python" -I -S -c {shlex.quote(script)} {shlex.quote(str(path))}'

    steps = [
        ("session Python must be executable", 'test -x "$VIRTUAL_ENV/bin/python"'),
        (
            "session outputs are writable and head can read them",
            "echo x > .probe && head -c 1 -- .probe && rm .probe",
        ),
        (
            "shared inputs stay read-only",
            " && ".join(stays_readonly(path) for path in inputs),
        ),
        ("another session's outputs are invisible", f"test ! -e {shlex.quote(str(other))}"),
        (
            "the installed program is read-only",
            f"test -d {shlex.quote(str(package))} && {stays_readonly(package)}",
        ),
        ("isolated mounts, read-only shared /proc and command filter", namespace_probe),
        (
            "service Python must provide pip for sessions",
            '"$VIRTUAL_ENV/bin/python" -I -m pip --version',
        ),
    ]
    # Run the checks in one mount namespace. Preserve the first failing stage
    # even for silent shell tests, without modifying any shared input.
    script = "\n".join(
        f"( {command} ) || {{ echo {shlex.quote(label)} >&2; exit 1; }}" for label, command in steps
    )
    try:
        prepare_environment(view)
        try:
            result = run(view, script, timeout=_CHECK_TIMEOUT)
        except SandboxError as exc:
            raise SandboxError(f"{str(exc).rstrip('.')}.{_docker_hint()}") from exc
        if result.exit_code != 0:
            detail = result.stderr.decode("utf-8", "replace").strip()[-400:]
            if result.timed_out:
                detail = "isolation probe timed out"
            raise SandboxError(detail)
    except SandboxError as exc:
        raise ValueError(f"dataagent.sandbox startup check failed: {exc}") from exc
    finally:
        shutil.rmtree(base, ignore_errors=True)
        try:
            checks.rmdir()
        except OSError:
            pass
    log_event(LOG, "sandbox.startup", secrets=(), stage="startup", checks=len(steps))
