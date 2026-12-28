"""Assemble file and shell access with a session-specific working directory.

Without the session sandbox, both use host permissions: input protection and output
placement are prompt conventions, not enforced access boundaries. With it enabled, every
file operation and command runs in that session's Bubblewrap view instead.
"""

from collections.abc import Sequence
from pathlib import Path

from dataagent.bootstrap import PreparedRuntime
from dataagent.bootstrap.paths import SessionPaths, WorkspaceInput, ensure_session
from dataagent.core.backends import CompositeBackend, LocalShellBackend
from dataagent.sandbox.backend import BubblewrapSandbox, SandboxView


def build_filesystem_backend(
    runtime: PreparedRuntime,
    session: SessionPaths,
    *,
    workspaces: Sequence[WorkspaceInput] = (),
    skill_sources: Sequence[str] = (),
    inherit_env: bool = True,
) -> CompositeBackend:
    """Only the unsandboxed local shell honors the entry's inherit_env policy."""
    ensure_session(runtime.paths.instance_home, session)
    sandbox = runtime.settings.dataagent.sandbox
    if sandbox.enabled:
        shared = tuple(Path(path).resolve() for path in skill_sources)
        runtime.paths.register_sandbox_mounts(session, shared)
        backend = BubblewrapSandbox(
            SandboxView(
                outputs=session.outputs,
                sandbox=session.root / "sandbox",
                inputs=tuple(Path(item.path).resolve() for item in workspaces),
                shared=shared,
            ),
            default_timeout=sandbox.default_timeout,
            max_timeout=sandbox.max_timeout,
        )
    else:
        backend = LocalShellBackend(
            root_dir=session.outputs,
            virtual_mode=False,
            inherit_env=inherit_env,
        )
    return CompositeBackend(default=backend, routes={}, artifacts_root=str(session.artifacts))
