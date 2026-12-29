"""Resolve and validate runtime paths; explicitly initialize the user Home when requested.

Importing this module and resolving paths never create files or directories; only
initialize_home writes the default Home layout, and session helpers write a session tree
when a host opens one. Resource discovery belongs to discovery; workspace selection
belongs to startup, and model file permissions belong to extensions.filesystem_backend.
"""

import asyncio
import json
import logging
import os
import re
import sqlite3
import sys
import threading
from collections.abc import Iterable
from contextlib import asynccontextmanager, closing, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from functools import lru_cache
from importlib.resources import files
from pathlib import Path

from dataagent.bootstrap.sandbox_mounts import readonly_roots
from dataagent.config.declarations import OPAQUE_ID_PATTERN

logger = logging.getLogger(__name__)

TEMPLATES = (("config.yaml", "config.yaml"), (".env", "env.example"))
_OPAQUE_ID = re.compile(OPAQUE_ID_PATTERN)
_SQLITE_WRITE_LOCKS: dict[Path, threading.Lock] = {}
_SQLITE_WRITE_LOCKS_GUARD = threading.Lock()


def _sqlite_write_lock(database: Path) -> threading.Lock:
    path = database.resolve()
    with _SQLITE_WRITE_LOCKS_GUARD:
        return _SQLITE_WRITE_LOCKS.setdefault(path, threading.Lock())


@contextmanager
def sqlite_write_lock(database: Path):
    """Coordinate all in-process writers that share a SQLite file."""
    lock = _sqlite_write_lock(database)
    with lock:
        yield


@asynccontextmanager
async def async_sqlite_write_lock(database: Path):
    """Acquire the same SQLite writer lock without blocking the event loop."""
    lock = _sqlite_write_lock(database)
    # Never leave a worker thread acquiring a lock after its waiter is cancelled.
    # The non-blocking attempt and entry into try/finally contain no await.
    while not lock.acquire(blocking=False):
        await asyncio.sleep(0.01)
    try:
        yield
    finally:
        lock.release()


def opaque_id(value: str, label: str) -> str:
    """Accept a path-safe id: letters, digits, underscore and hyphen, at most 128 characters."""
    if not isinstance(value, str) or _OPAQUE_ID.fullmatch(value) is None:
        raise ValueError(f"{label} must be a safe opaque id of at most 128 characters")
    return value


@dataclass(frozen=True)
class WorkspaceInput:
    """One read-only input. `name` is a logical label and is never a path segment."""

    name: str
    path: Path


@dataclass(frozen=True)
class SessionPaths:
    """One session's Home state directories and its independently located outputs."""

    root: Path
    outputs: Path
    traces: Path
    host_home: Path | None = field(default=None, compare=False)
    agent_id: str | None = field(default=None, compare=False)

    @property
    def artifacts(self) -> Path:
        return self.outputs / "artifacts"


@dataclass(frozen=True)
class SessionBinding:
    user_id: str
    thread_id: str
    workspaces: tuple[WorkspaceInput, ...]
    outputs: Path


@dataclass(frozen=True)
class RuntimePaths:
    """Runtime filesystem addresses for configuration, inputs and session resources."""

    home: Path
    workspaces: tuple[WorkspaceInput, ...]
    state_dir: Path
    builtin_plugins: Path
    output_root: Path
    user_id: str = "default"
    agent_id: str | None = None
    sandbox_enabled: bool = False
    private_files: tuple[Path, ...] = ()
    build_plugin_ids: frozenset[str] = frozenset()

    @property
    def instance_home(self) -> Path:
        """Root for session state and default outputs. Home still supplies extensions."""
        return self.state_dir.parent if self.agent_id is not None else self.home

    @property
    def checkpoint_db(self) -> Path:
        return self.state_dir / "checkpoints.sqlite"

    def for_instance(self, agent_id: str) -> "RuntimePaths":
        """Scope session resources while retaining the host configuration and plugins."""
        if self.agent_id is not None:
            if self.agent_id == agent_id:
                return self
            raise ValueError("Scope an instance from the host runtime paths")
        instance = _instance_root(self.home, agent_id)
        if instance.resolve() != instance:
            raise ValueError("Instance home must not contain symlinks")
        output_root = (
            instance / "outputs"
            if self.output_root == self.home / "outputs"
            else self.output_root / agent_id
        )
        return replace(
            self, state_dir=instance / "runtime", output_root=output_root, agent_id=agent_id
        )

    def prepare_state_dir(self) -> None:
        """Create private state before opening this instance's checkpoint saver."""
        _check_sqlite_path(self.checkpoint_db)
        ensure_private_dir(self.state_dir)

    @property
    def sessions_db(self) -> Path:
        """Shared file; bootstrap owns bindings, serve owns its session index."""
        if self.agent_id is not None:
            return multi_agent_state_dir(self.home) / "sessions.sqlite"
        return self.home / "runtime" / "sessions.sqlite"

    def for_session(self, thread_id: str) -> SessionPaths:
        """Resolve saved outputs without creating directories or database records."""
        session = self._session_paths(thread_id)
        binding = find_session_binding(
            session.root, check_inputs=False, host_home=self.home, agent_id=self.agent_id
        )
        return replace(session, outputs=binding.outputs) if binding else session

    def _session_paths(self, thread_id: str) -> SessionPaths:
        root = session_root(
            self.instance_home, self.user_id, thread_id, scoped=self.agent_id is not None
        )
        return SessionPaths(
            root,
            self.output_root / self.user_id / thread_id,
            root / "traces",
            self.home if self.agent_id is not None else None,
            self.agent_id,
        )

    def open_session(
        self,
        thread_id: str,
        *,
        create: bool,
        output_dir: str | Path | None = None,
        input_workspaces: tuple[WorkspaceInput, ...] | None = None,
    ) -> tuple[SessionPaths, tuple[WorkspaceInput, ...]] | None:
        """Open a saved binding read-only, or register a missing one when create=True."""
        session = self._session_paths(thread_id)
        default_outputs = session.outputs
        binding = find_session_binding(session.root, host_home=self.home, agent_id=self.agent_id)
        if binding is not None:
            validate_workspace_binding(binding, input_workspaces)
            session = replace(session, outputs=binding.outputs)
        if output_dir is not None:
            outputs = output_directory(output_dir)
            if binding and path_key(outputs) != path_key(binding.outputs):
                raise ValueError("Session is already bound to a different output directory")
            if not binding:
                session = replace(session, outputs=outputs)
        if not binding and not create:
            return None
        workspaces = (
            binding.workspaces
            if binding
            else self.workspaces
            if input_workspaces is None
            else input_workspaces
        )
        if not binding:
            _write_session_binding(
                session,
                self.user_id,
                thread_id,
                workspaces,
                instance_home=self.instance_home,
                adopt=output_dir is not None,
                sandbox=self if self.sandbox_enabled else None,
            )
            # A concurrent opener may have established the binding first.
            binding = read_session_binding(session)
            validate_workspace_binding(binding, input_workspaces)
            session = replace(session, outputs=binding.outputs)
            workspaces = binding.workspaces
        else:
            validate_outputs(session, workspaces)
            if self.sandbox_enabled:
                with closing(
                    sqlite3.connect(self.sessions_db.as_uri() + "?mode=ro", uri=True)
                ) as db:
                    self._validate_sandbox_binding(session, workspaces, db)
                    # A plain instance can be reopened with sandboxing enabled.
                    inputs = {item.path.resolve() for item in workspaces}
                    missing = (
                        inputs - _reserved_mounts(db, (self.user_id, thread_id))
                        if inputs
                        else set()
                    )
                if missing:
                    self.register_sandbox_mounts(session, tuple(missing))
            ensure_session(self.instance_home, session)
            if (
                output_dir is None
                and session.outputs != default_outputs
                and logger.isEnabledFor(logging.INFO)
            ):
                _log_saved_output_directory(session, default_outputs)
        return session, workspaces

    @property
    def private_mount_paths(self) -> tuple[Path, ...]:
        """Shared inputs and Skills must never expose host or sibling instance data."""
        return (
            *self.private_files,
            self.home / "instances",
            self.home / "runtime",
            self.home / "outputs",
        )

    def validate_sandbox_mounts(self, roots: Iterable[Path]) -> None:
        for source in roots:
            if any(
                paths_overlap(source, path)
                for path in (self.state_dir, self.output_root, *self.private_mount_paths)
            ):
                raise ValueError(
                    f"Shared directory overlaps private session storage or configuration: {source}"
                )

    def register_sandbox_mounts(self, session: SessionPaths, roots: tuple[Path, ...]) -> None:
        """Reserve additional read-only mounts against concurrent output registrations."""
        if not roots:
            return
        self.validate_sandbox_mounts(roots)
        with (
            sqlite_write_lock(self.sessions_db),
            closing(sqlite3.connect(self.sessions_db, timeout=30)) as db,
            db,
        ):
            db.execute("BEGIN IMMEDIATE")
            # Resolve aliases once per check. Repeating filesystem walks for every
            # (Skill, output) pair can hold the shared writer lock for seconds.
            resolved = tuple(_binding_parts(root) for root in roots)
            for (output,) in db.execute("SELECT output_dir FROM session_bindings"):
                target = _binding_parts(output)
                if any(_parts_overlap(root, target) for root in resolved):
                    raise ValueError("Shared directory overlaps a session's output directory")
            _reserve_mounts(db, self.user_id, session.root.name, roots)

    def _validate_sandbox_binding(
        self,
        session: SessionPaths,
        workspaces: tuple[WorkspaceInput, ...],
        db: sqlite3.Connection,
        *,
        registering: bool = False,
    ) -> None:
        """Check the effective SDK or saved binding, including externally located outputs."""
        self.validate_sandbox_mounts(item.path for item in workspaces)
        if any(paths_overlap(session.outputs, path) for path in self.private_files):
            raise ValueError("Output directory overlaps private configuration")
        current = _binding_parts(session.outputs)
        if any(_parts_overlap(current, _binding_parts(root)) for root in readonly_roots()):
            raise ValueError("Output directory overlaps a read-only program mount")
        sources = tuple(_binding_parts(item.path) for item in workspaces)
        checked_inputs = set()
        for user, thread, output, inputs in db.execute(
            "SELECT user_id, thread_id, output_dir, workspaces FROM session_bindings"
        ):
            if (user, thread) == (self.user_id, session.root.name):
                continue
            target = _binding_parts(output)
            if any(_parts_overlap(source, target) for source in sources):
                raise ValueError("Input workspace overlaps another session's output directory")
            if _parts_overlap(current, target):
                raise ValueError("Output directory overlaps another session's binding")
            if registering and inputs not in checked_inputs:
                checked_inputs.add(inputs)
                if any(
                    _parts_overlap(current, _binding_parts(item["path"]))
                    for item in json.loads(inputs)
                ):
                    raise ValueError("Output directory overlaps another session's binding")

    @classmethod
    def resolve(
        cls,
        home: Path,
        workspaces: tuple[WorkspaceInput, ...],
        *,
        user_id: str = "default",
        output_root: Path | None = None,
        sandbox_enabled: bool = False,
    ):
        """Validate read-only inputs and derive addresses; never create directories."""
        user_id = opaque_id(user_id, "user id")
        names, seen = set(), set()
        checked = []
        for item in workspaces:
            name = opaque_id(item.name, "workspace name")
            path = directory(item.path, required=True)
            if not os.access(path, os.R_OK | os.X_OK):
                raise ValueError(f"Workspace is not readable: {path}")
            if name in names:
                raise ValueError(f"Duplicate workspace name: {name}")
            if path in seen:
                raise ValueError(f"Duplicate workspace path: {path}")
            names.add(name)
            seen.add(path)
            checked.append(WorkspaceInput(name, path))
        return cls(
            home=home,
            workspaces=tuple(checked),
            sandbox_enabled=sandbox_enabled,
            state_dir=directory(home / "runtime"),
            builtin_plugins=builtin_plugins_path(),
            user_id=user_id,
            output_root=output_directory(
                output_root if output_root is not None else home / "outputs"
            ),
        )


def home_path(cwd: Path) -> Path:
    """Resolve DATAAGENT_HOME or ~/.dataagent; relative values are anchored to cwd."""
    value = os.environ.get("DATAAGENT_HOME", "")
    if not value.strip():
        try:
            value = str(Path.home() / ".dataagent")
        except RuntimeError:
            raise ValueError("Cannot determine user home; set DATAAGENT_HOME") from None
    return directory(absolute(value, cwd, expand_home=True))


def session_root(home: Path, user_id: str, thread_id: str, *, scoped: bool = False) -> Path:
    """Address private session state, independent of the session's output location."""
    user_id = opaque_id(user_id, "user id")
    thread_id = opaque_id(thread_id, "thread id")
    sessions = home / "runtime" / "users" / user_id / "sessions"
    if scoped:
        # Check the original path before resolving any redirected parent.
        _check_private_path(sessions / thread_id / "traces")
        return sessions / thread_id
    parent = sessions.resolve()
    root = (parent / thread_id).resolve()
    if root == parent or not root.is_relative_to(parent):
        raise ValueError("Session path escapes its parent directory")
    return root


def _check_private_path(path: Path) -> None:
    if path.resolve() != path:
        raise ValueError(f"Instance state must not follow symlinks: {path}")


def _check_sqlite_path(path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        _check_private_path(path.with_name(path.name + suffix))


def multi_agent_state_dir(home: Path) -> Path:
    """Address the multi-agent host index without following symlinks."""
    root = home / "runtime" / "multi-agent"
    _check_sqlite_path(root / "sessions.sqlite")
    return root


def _instance_root(home: Path, agent_id: str) -> Path:
    return home / "instances" / opaque_id(agent_id, "agent id")


def instance_checkpoint_path(home: Path, agent_id: str) -> Path:
    """Locate an instance's checkpoint database without preparing its runtime."""
    path = _instance_root(home, agent_id) / "runtime" / "checkpoints.sqlite"
    _check_sqlite_path(path)
    return path


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)
    if not path.is_dir():
        raise ValueError(f"Expected a directory: {path}")


def ensure_session(home: Path, session: SessionPaths) -> None:
    """Keep state and Home output parents private; leave business directory modes alone."""
    user_root = session.root.parent.parent
    for path in (
        home / "runtime",
        home / "runtime" / "users",
        user_root,
        session.root.parent,
        session.root,
        session.traces,
    ):
        ensure_private_dir(path)
    default_outputs = (home / "outputs").resolve()
    if session.outputs.is_relative_to(default_outputs):
        ensure_private_dir(default_outputs)
        relative = session.outputs.relative_to(default_outputs)
        if relative.parts:
            ensure_private_dir(default_outputs / relative.parts[0])
    for path in (session.outputs, session.artifacts):
        path.mkdir(parents=True, exist_ok=True)
        if not path.is_dir():
            raise ValueError(f"Expected a directory: {path}")


def path_key(path: Path) -> str:
    """Resolve aliases; conservatively reject case-only overlaps on macOS and Windows."""
    value = os.path.normcase(str(path.resolve()))
    return value.casefold() if sys.platform == "darwin" else value


@lru_cache(maxsize=256)
def _log_saved_output_directory(session: SessionPaths, default_outputs: Path) -> None:
    """Report a differing default once while this session and path pair is cached."""
    try:
        if path_key(session.outputs) == path_key(default_outputs):
            return
    except (OSError, RuntimeError):
        # Resolving an unused default must never prevent resuming a valid binding.
        pass
    logger.info(
        "Session %s/%s keeps its saved output directory %r. The current dataagent.output_root "
        "would derive %r for this session. Start a new session to use the current root.",
        session.root.parent.parent.name,
        session.root.name,
        str(session.outputs),
        str(default_outputs),
        extra={"threadId": session.root.name},
    )


def paths_overlap(left: Path, right: Path) -> bool:
    a, b = Path(path_key(left)), Path(path_key(right))
    return a.is_relative_to(b) or b.is_relative_to(a)


def _binding_parts(path: Path | str) -> tuple[str, ...]:
    return Path(path_key(Path(path))).parts


def _parts_overlap(left: tuple[str, ...], right: tuple[str, ...]) -> bool:
    """One canonical path contains the other if all components of the shorter one match."""
    length = min(len(left), len(right))
    return left[:length] == right[:length]


def validate_outputs(session: SessionPaths, workspaces: tuple[WorkspaceInput, ...]) -> None:
    validate_output_location(
        session.outputs,
        host_home=session.host_home or session.root.parents[4],
        agent_id=session.agent_id,
        workspaces=workspaces,
    )


def validate_output_location(
    outputs: Path,
    *,
    host_home: Path,
    agent_id: str | None,
    workspaces: tuple[WorkspaceInput, ...],
) -> None:
    """Check a directory against the instance's private Home paths and read-only inputs."""
    host = Path(path_key(host_home))
    output = Path(path_key(outputs))
    output_area = host / "outputs"
    if agent_id is not None:
        output_area = _instance_root(host, agent_id) / "outputs"
        output_area = Path(os.path.normcase(str(output_area)))
        if sys.platform == "darwin":
            output_area = Path(str(output_area).casefold())
    # Compare against the literal outputs area under the canonical Home. Resolving
    # that exception too would let an outputs -> plugins symlink bypass the rule.
    if paths_overlap(output, host) and not output.is_relative_to(output_area):
        raise ValueError("Output directory overlaps Home outside its outputs area")
    if any(paths_overlap(outputs, item.path) for item in workspaces):
        raise ValueError("Output directory overlaps an input workspace")


def validate_workspace_binding(
    binding: SessionBinding,
    requested: tuple[WorkspaceInput, ...] | None,
) -> None:
    """Omitted inputs resume the saved list; explicit paths must match it in order."""
    if requested is not None and tuple(
        directory(item.path, required=True) for item in requested
    ) != (tuple(directory(item.path, required=True) for item in binding.workspaces)):
        raise ValueError(
            f"Session {binding.thread_id} is bound to a different workspace list. "
            "Start a new session to use different inputs."
        )


def _binding_db(root: Path, host_home: Path | None = None, agent_id: str | None = None) -> Path:
    if agent_id is not None:
        if host_home is None:
            raise ValueError("Agent bindings require a host home")
        return multi_agent_state_dir(host_home) / "sessions.sqlite"
    return root.parents[3] / "sessions.sqlite"


def _database_payload(
    root: Path,
    connection: sqlite3.Connection | None = None,
    host_home: Path | None = None,
    agent_id: str | None = None,
) -> dict | None:
    database = _binding_db(root, host_home, agent_id)
    if connection is None and not database.is_file():
        return None
    manager = (
        nullcontext(connection)
        if connection is not None
        else closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True))
    )
    with manager as connection:
        if agent_id is not None:
            for table in ("sessions", "session_bindings"):
                if not connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                ).fetchone():
                    continue
                owner = connection.execute(
                    f"SELECT user_id, agent_id FROM {table} WHERE thread_id=?", (root.name,)
                ).fetchone()
                if owner and owner != (root.parent.parent.name, agent_id):
                    raise ValueError("Thread belongs to a different user or agent")
        if not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_bindings'"
        ).fetchone():
            return None
        row = connection.execute(
            "SELECT user_id, thread_id, workspaces, output_dir FROM session_bindings "
            "WHERE user_id=? AND thread_id=?",
            (root.parent.parent.name, root.name),
        ).fetchone()
    if row is None:
        return None
    return dict(user_id=row[0], thread_id=row[1], workspaces=json.loads(row[2]), outputs=row[3])


def find_session_binding(
    root: Path,
    *,
    check_inputs: bool = True,
    host_home: Path | None = None,
    agent_id: str | None = None,
    _connection: sqlite3.Connection | None = None,
) -> SessionBinding | None:
    payload = _database_payload(root, _connection, host_home, agent_id)
    if payload is None:
        return None
    binding = _parse_session_binding(
        root, payload, check_inputs=check_inputs, database=_binding_db(root, host_home, agent_id)
    )
    if (binding.user_id, binding.thread_id) != (root.parent.parent.name, root.name):
        raise ValueError("Session binding does not match this user")
    return binding


def _reserved_mounts(db: sqlite3.Connection, owner: tuple[str, str] | None = None) -> set[Path]:
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sandbox_mounts'"
    ).fetchone():
        return set()
    query = (
        "SELECT DISTINCT path FROM sandbox_mounts JOIN session_bindings USING (user_id, thread_id)"
    )
    if owner:
        query += " WHERE user_id=? AND thread_id=?"
    return {Path(row[0]) for row in db.execute(query, owner or ())}


def _reserve_mounts(
    db: sqlite3.Connection, user_id: str, thread_id: str, roots: Iterable[Path]
) -> None:
    # Old graphs can still run after a refresh. Retain their inputs and Skills
    # for the lifetime of the binding, in the same transaction as the conflict check.
    paths = {str(root.resolve()) for root in roots}
    if not paths:
        return
    db.execute("""
        CREATE TABLE IF NOT EXISTS sandbox_mounts (
            user_id TEXT NOT NULL, thread_id TEXT NOT NULL, path TEXT NOT NULL,
            PRIMARY KEY (user_id, thread_id, path)
        )
    """)
    db.executemany(
        "INSERT OR IGNORE INTO sandbox_mounts VALUES (?, ?, ?)",
        ((user_id, thread_id, path) for path in paths),
    )


def _write_session_binding(
    session: SessionPaths,
    user_id: str,
    thread_id: str,
    workspaces: tuple[WorkspaceInput, ...],
    *,
    instance_home: Path,
    adopt: bool = False,
    sandbox: RuntimePaths | None = None,
) -> None:
    """Atomically check and register ownership within one Home's binding table."""
    if (user_id, thread_id) != (session.root.parent.parent.name, session.root.name):
        raise ValueError("Session binding does not match this user")
    database = _binding_db(session.root, session.host_home, session.agent_id)
    ensure_private_dir(database.parent)
    # First turns from different Agent instances can bind output directories
    # concurrently. Other Runtime connections also write the shared session DB,
    # so wait for their short transactions instead of failing at SQLite's
    # default five-second lock window.
    with sqlite_write_lock(database):
        with closing(sqlite3.connect(database, timeout=30)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            extra = "agent_id TEXT NOT NULL, UNIQUE(thread_id)," if session.agent_id else ""
            connection.execute(f"""
                CREATE TABLE IF NOT EXISTS session_bindings (
                    user_id TEXT NOT NULL, thread_id TEXT NOT NULL,
                    output_dir TEXT NOT NULL UNIQUE, workspaces TEXT NOT NULL,
                    {extra} PRIMARY KEY (user_id, thread_id)
                )
            """)
            # Resolve again under the write lock, including aliases in stored paths.
            session = replace(session, outputs=output_directory(session.outputs))
            existing = find_session_binding(
                session.root,
                _connection=connection,
                host_home=session.host_home,
                agent_id=session.agent_id,
            )
            if existing:
                if path_key(existing.outputs) != path_key(session.outputs):
                    raise ValueError("Session is already bound to a different output directory")
                workspaces = existing.workspaces
            validate_outputs(session, workspaces)
            if not existing:
                current = _binding_parts(session.outputs)
                if any(
                    _parts_overlap(current, _binding_parts(root))
                    for root in _reserved_mounts(connection)
                ):
                    raise ValueError("Output directory overlaps a sandbox input or Skill directory")
            if sandbox:
                sandbox._validate_sandbox_binding(
                    session, workspaces, connection, registering=not existing
                )
                _reserve_mounts(connection, user_id, thread_id, (item.path for item in workspaces))
            else:
                for owner_user, owner_thread, output in connection.execute(
                    "SELECT user_id, thread_id, output_dir FROM session_bindings"
                ):
                    if (owner_user, owner_thread) != (user_id, thread_id) and paths_overlap(
                        session.outputs, Path(output)
                    ):
                        raise ValueError(
                            f"Output directory is used by session {owner_user}/{owner_thread}"
                        )
            if (
                not existing
                and not adopt
                and session.outputs.exists()
                and any(
                    item.name != "artifacts" or not item.is_dir() or any(item.iterdir())
                    for item in session.outputs.iterdir()
                )
            ):
                raise ValueError(
                    f"Output directory {session.outputs} already contains files that no session owns. "
                    "Pass it explicitly as the SDK output_dir to adopt it, or empty it."
                )
            ensure_session(instance_home, session)
            columns = "user_id, thread_id, output_dir, workspaces"
            values = (
                user_id,
                thread_id,
                str(session.outputs),
                json.dumps([{"name": item.name, "path": str(item.path)} for item in workspaces]),
            )
            if session.agent_id is not None:
                columns += ", agent_id"
                values += (session.agent_id,)
            placeholders = ", ".join("?" for _ in values)
            connection.execute(
                f"INSERT INTO session_bindings ({columns}) VALUES ({placeholders}) "
                "ON CONFLICT(user_id, thread_id) DO NOTHING",
                values,
            )


def read_session_binding(session: SessionPaths, *, check_inputs: bool = True) -> SessionBinding:
    """Read the session's authoritative database binding."""
    binding = find_session_binding(
        session.root,
        check_inputs=check_inputs,
        host_home=session.host_home,
        agent_id=session.agent_id,
    )
    if binding is None:
        raise ValueError(f"Session binding is unreadable: {session.root}")
    return binding


def _parse_session_binding(
    root: Path,
    payload: dict,
    *,
    check_inputs: bool,
    database: Path,
) -> SessionBinding:
    target = f"{database} ({root.parent.parent.name}/{root.name})"
    try:
        user_id = opaque_id(payload["user_id"], "user id")
        thread_id = opaque_id(payload["thread_id"], "thread id")
        entries = payload["workspaces"]
        outputs = Path(payload["outputs"])
        if not outputs.is_absolute():
            raise ValueError("Session output directory must be absolute")
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise ValueError(f"Session binding is unreadable: {target}") from error
    if not isinstance(entries, list):
        raise ValueError(f"Session binding is unreadable: {target}")
    workspaces = []
    for item in entries:
        try:
            name = opaque_id(item["name"], "workspace name")
            path = Path(item["path"])
            if check_inputs:
                path = directory(path, required=True)
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(f"Session binding is unreadable: {target}") from error
        if check_inputs and not os.access(path, os.R_OK | os.X_OK):
            raise ValueError(f"Workspace is not readable: {path}")
        workspaces.append(WorkspaceInput(name, path))
    return SessionBinding(user_id, thread_id, tuple(workspaces), outputs)


def read_home_template(name: str) -> str:
    return files("dataagent.bootstrap").joinpath("templates", name).read_text("utf-8")


def initialize_home(home: Path, *, initialize_config: bool = True) -> None:
    """Create private Home resources; an explicit product file skips the Home config entirely."""
    for path in (home, *(home / name for name in ("skills", "hooks", "plugins", "runtime"))):
        missing = []
        candidate = path
        while not candidate.exists():
            missing.append(candidate)
            candidate = candidate.parent
        for candidate in reversed(missing):
            candidate.mkdir(mode=0o700, exist_ok=True)
        if not path.is_dir():
            raise ValueError(f"Expected a directory: {path}")
    for name, template in TEMPLATES:
        if name == "config.yaml" and not initialize_config:
            continue
        destination = home / name
        try:
            descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            if not destination.is_file():
                raise ValueError(f"Expected a file: {destination}") from None
            continue
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(read_home_template(template))


def builtin_plugins_path() -> Path:
    """Read-only builtin resources, at the same location in source and wheel installs."""
    return Path(__file__).resolve().parents[1] / "plugins"


def absolute(value: str | Path, cwd: Path, *, expand_home: bool = False) -> Path:
    """Make a lexical absolute path against cwd, without resolving symlinks or checking existence.

    Expand a leading ~ only when requested; directory() performs real-path validation.
    """
    text = str(value)
    if expand_home and (text == "~" or text.startswith("~/")):
        text = str(Path.home()) + text[1:]
    path = Path(text)
    path = Path(os.path.abspath(path if path.is_absolute() else cwd / path))
    if "~" in path.parts:
        raise ValueError(f"Literal '~' path segments are unsupported: {path}")
    return path


def directory(path: Path, *, required: bool = False) -> Path:
    """Validate and resolve a directory path without creating it.

    Missing paths are allowed unless required=True; files and dangling symlinks are rejected.
    """
    if path.exists() or path.is_symlink():
        if not path.is_dir():
            raise ValueError(f"Expected a directory: {path}")
    elif required:
        raise ValueError(f"Directory does not exist: {path}")
    resolved = path.resolve()
    if "~" in resolved.parts:
        raise ValueError(f"Literal '~' path segments are unsupported: {resolved}")
    return resolved


def output_directory(value: str | Path) -> Path:
    """Accept an explicit output location, independent of cwd or config location."""
    text = str(value)
    if not (text.startswith("~/") or Path(text).is_absolute()):
        raise ValueError("Output directory must be an absolute path or start with ~/")
    return directory(absolute(text, Path("/"), expand_home=True))
