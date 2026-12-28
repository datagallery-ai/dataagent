"""Assemble session file access and shell execution."""

from collections.abc import Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path

from dataagent.bootstrap import PreparedRuntime
from dataagent.bootstrap.paths import (
    SessionPaths,
    WorkspaceInput,
    ensure_session,
    output_directory,
    validate_outputs,
)
from dataagent.core.backends import CompositeBackend, LocalShellBackend
from dataagent.sandbox.backend import BubblewrapSandbox, SandboxView


class _SessionLocalShellBackend(LocalShellBackend):
    """Limit host file mutations while preserving the backend's read and shell behavior."""

    def __init__(self, root_dir: Path, *, inherit_env: bool, delivery_dir: Path | None) -> None:
        super().__init__(root_dir=root_dir, virtual_mode=False, inherit_env=inherit_env)
        self._delivery_dir = delivery_dir
        self._mutation_roots: ContextVar[tuple[Path, ...]] = ContextVar(
            "session_mutation_roots", default=()
        )

    @contextmanager
    def _mutation(self, *, allow_delivery: bool = False):
        roots = (self.cwd,)
        if allow_delivery and self._delivery_dir is not None:
            roots += (self._delivery_dir,)
        token = self._mutation_roots.set(roots)
        try:
            yield
        finally:
            self._mutation_roots.reset(token)

    def _resolve_path(self, key: str) -> Path:
        path = super()._resolve_path(key)
        roots = self._mutation_roots.get()
        if not roots:
            return path

        # Resolve parent links while keeping the final entry for O_NOFOLLOW and unlink.
        entry = path.parent.resolve() / path.name
        target = entry.resolve()
        if any(root in entry.parents and root in target.parents for root in roots):
            return entry

        destination = f"the session output directory '{self.cwd.as_posix()}'"
        if len(roots) > 1:
            destination += f" or the configured delivery directory '{roots[1].as_posix()}'"
        raise PermissionError(f"Use a path inside {destination}.")

    def write(self, file_path: str, content: str):
        with self._mutation(allow_delivery=True):
            return super().write(file_path, content)

    def edit(self, file_path: str, old_string: str, new_string: str, replace_all: bool = False):
        with self._mutation():
            return super().edit(file_path, old_string, new_string, replace_all)

    def delete(self, file_path: str):
        with self._mutation():
            return super().delete(file_path)

    def upload_files(self, files: list[tuple[str, bytes]]):
        with self._mutation(allow_delivery=True):
            return super().upload_files(files)


def build_filesystem_backend(
    runtime: PreparedRuntime,
    session: SessionPaths,
    *,
    workspaces: Sequence[WorkspaceInput] = (),
    skill_sources: Sequence[str] = (),
    inherit_env: bool = True,
    delivery_dir: Path | None = None,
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
        if delivery_dir is not None:
            delivery_dir = output_directory(delivery_dir)
            validate_outputs(replace(session, outputs=delivery_dir), tuple(workspaces))
        backend = _SessionLocalShellBackend(
            root_dir=session.outputs,
            inherit_env=inherit_env,
            delivery_dir=delivery_dir,
        )
    return CompositeBackend(default=backend, routes={}, artifacts_root=str(session.artifacts))
