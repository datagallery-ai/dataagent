"""Assemble native file and shell access with a session-specific working directory.

Both use host permissions without sandboxing. Input protection and output placement
are prompt conventions, not enforced access boundaries.
"""

from dataagent.bootstrap import PreparedRuntime
from dataagent.bootstrap.paths import SessionPaths, ensure_session
from dataagent.core.backends import CompositeBackend, LocalShellBackend


def build_filesystem_backend(
    runtime: PreparedRuntime, session: SessionPaths, *, inherit_env: bool = True
) -> CompositeBackend:
    """Use native operations, keeping the session cwd and artifact location explicit."""
    ensure_session(runtime.paths.instance_home, session)
    backend = LocalShellBackend(
        root_dir=session.outputs,
        virtual_mode=False,
        inherit_env=inherit_env,
    )
    return CompositeBackend(default=backend, routes={}, artifacts_root=str(session.artifacts))
