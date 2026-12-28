"""A small durable session index. Conversation state belongs to LangGraph."""

import asyncio
import os
import sqlite3
import sys
from contextlib import asynccontextmanager, contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite
import anyio
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from dataagent.host import async_sqlite_write_lock, checkpoint_messages, instance_checkpoint_path

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


def _acquire_workspace_lock(handle, occupied: str) -> None:
    if sys.platform == "win32":
        # msvcrt locks a byte range from the current offset.
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise RuntimeError(occupied) from None
        return
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise RuntimeError(occupied) from None


def _release_workspace_lock(handle) -> None:
    if sys.platform == "win32":
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        return
    fcntl.flock(handle, fcntl.LOCK_UN)


@contextmanager
def workspace_lock(state_dir: Path, *, allow_linked_dir: bool = False):
    occupied = f"DataAgent Home {state_dir.parent} is occupied. Another DataAgent backend owns this workspace"
    # Match RuntimePaths.resolve for single-agent hosts. Check backend.lock separately.
    if allow_linked_dir and state_dir.is_dir():
        state_dir = state_dir.resolve(strict=True)
    lock_path = state_dir / "backend.lock"
    if lock_path.resolve() != lock_path.absolute():
        raise ValueError(f"Backend lock must not follow symlinks: {lock_path}")
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "r+b") as handle:
        # Windows byte-range locks need an existing byte. Never truncate a lockfile.
        if sys.platform == "win32" and os.fstat(fd).st_size == 0:
            try:
                handle.write(b"\0")
                handle.flush()
            except PermissionError:
                raise RuntimeError(occupied) from None
        _acquire_workspace_lock(handle, occupied)
        try:
            yield
        finally:
            _release_workspace_lock(handle)


def home_lock(home: Path, *, already_locked: bool = False, multi_agent: bool = False):
    """Take the Home lock unless the CLI (including the reload supervisor) owns it."""
    if already_locked:
        return nullcontext()
    home = home.resolve()
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    return workspace_lock(home / "runtime", allow_linked_dir=not multi_agent)


def pending_hitl_interrupts(snapshot):
    for task in snapshot.tasks:
        # A completed parallel task retains its earlier interrupt write until
        # the whole superstep commits. A resume-only write yields {}, so it is
        # not a completed result (e.g. an invalid answer that interrupts again).
        if task.result:
            continue
        for item in task.interrupts:
            value = item.value
            if not isinstance(value, dict) or value.get("type") != "human_feedback":
                continue
            if not isinstance(value.get("message"), str):
                continue
            yield item


def pending_interactions(snapshot):
    pending = []
    for item in pending_hitl_interrupts(snapshot):
        value = item.value
        entry = {"type": "human_feedback", "interruptId": item.id, "message": value["message"]}
        if value.get("options"):
            entry["options"] = value["options"]
        if value.get("validation_error"):
            entry["validationError"] = value["validation_error"]
        pending.append(entry)
    return pending


class Sessions:
    def __init__(self, path: Path, *, multi_agent: bool = False):
        self.multi_agent = multi_agent
        self.path = path
        self._transaction_owner = None

    async def __aenter__(self):
        self.db = await aiosqlite.connect(self.path)
        self.db.row_factory = aiosqlite.Row
        try:
            await self.db.execute("PRAGMA journal_mode=WAL")
            # Checkpoint persistence uses another SQLite connection and cannot
            # participate in the in-process session lock above. Give short
            # checkpoint writes time to release the shared file writer slot.
            await self.db.execute("PRAGMA busy_timeout=30000")
            agent_column = "agent_id TEXT NOT NULL," if self.multi_agent else ""
            await self.db.execute(f"""
                CREATE TABLE IF NOT EXISTS sessions (
                    user_id TEXT NOT NULL, thread_id TEXT NOT NULL, title TEXT NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, status TEXT NOT NULL,
                    last_checkpoint_id TEXT, last_run_id TEXT NOT NULL,
                    {agent_column} last_error_code TEXT,
                    PRIMARY KEY (user_id, thread_id), UNIQUE (thread_id)
                )
            """)
            columns = {
                row[1]
                for row in await (await self.db.execute("PRAGMA table_info(sessions)")).fetchall()
            }
            if "last_error_code" not in columns:
                await self.db.execute("ALTER TABLE sessions ADD COLUMN last_error_code TEXT")
            await self.db.execute(
                "CREATE TABLE IF NOT EXISTS submitted_runs (thread_id TEXT, run_id TEXT, PRIMARY KEY(thread_id, run_id))"
            )
            await self.db.execute(
                "CREATE INDEX IF NOT EXISTS submitted_runs_by_id ON submitted_runs(run_id)"
            )
            await self.db.execute(
                "CREATE TABLE IF NOT EXISTS turn_origins ("
                "user_id TEXT, thread_id TEXT, run_id TEXT, message_id TEXT, checkpoint_id TEXT, "
                "PRIMARY KEY(user_id, thread_id, run_id))"
            )
            await self.db.execute(
                "CREATE INDEX IF NOT EXISTS turn_origins_by_message "
                "ON turn_origins(user_id,thread_id,message_id)"
            )
            await self.db.execute(
                "CREATE TABLE IF NOT EXISTS replaced_turn_messages ("
                "user_id TEXT, thread_id TEXT, message_id TEXT, "
                "PRIMARY KEY(user_id,thread_id,message_id))"
            )
            await self.db.execute(
                "CREATE TABLE IF NOT EXISTS session_choices (user_id TEXT, thread_id TEXT, "
                "model_alias TEXT, selection TEXT, PRIMARY KEY(user_id,thread_id))"
            )
            await self.db.execute("UPDATE sessions SET status='interrupted' WHERE status='running'")
            # Rows written before the status was renamed; one value, one meaning.
            await self.db.execute("UPDATE sessions SET status='completed' WHERE status='complete'")
            await self.db.commit()
        except BaseException:
            await self.db.close()
            raise
        return self

    async def __aexit__(self, *args):
        await self.db.close()

    @asynccontextmanager
    async def transaction(self):
        """Serialize writes and release SQLite locks even on failure/cancellation.

        Acquire the write reservation before reading: session bindings also use
        this database through a separate connection. A deferred read transaction
        cannot safely upgrade after that connection has committed.
        """
        task = asyncio.current_task()
        if self._transaction_owner is task:
            yield self.db
            return
        async with async_sqlite_write_lock(self.path):
            self._transaction_owner = task
            try:
                await self.db.execute("BEGIN IMMEDIATE")
                yield self.db
                await self.db.commit()
            except BaseException:
                with anyio.CancelScope(shield=True):
                    await self.db.rollback()
                raise
            finally:
                self._transaction_owner = None

    async def committed_rows(self, sql, parameters=()):
        """Never expose another task's uncommitted changes on the shared connection."""

        async def read():
            async with self.db.execute(sql, parameters) as cursor:
                return await cursor.fetchall()

        if self._transaction_owner is asyncio.current_task():
            return await read()
        async with async_sqlite_write_lock(self.path):
            return await read()

    async def get(self, user_id: str, thread_id: str) -> dict | None:
        rows = await self.committed_rows(
            "SELECT * FROM sessions WHERE user_id=? AND thread_id=?", (user_id, thread_id)
        )
        return dict(rows[0]) if rows else None

    async def choice(self, user_id, thread_id):
        rows = await self.committed_rows(
            "SELECT model_alias,selection FROM session_choices WHERE user_id=? AND thread_id=?",
            (user_id, thread_id),
        )
        return dict(rows[0]) if rows else {}

    async def save_choice(self, user_id, thread_id, model_alias, selection):
        async with self.transaction():
            await self.db.execute(
                "INSERT INTO session_choices VALUES(?,?,?,?) ON CONFLICT(user_id,thread_id) "
                "DO UPDATE SET model_alias=excluded.model_alias,selection=excluded.selection",
                (user_id, thread_id, model_alias, selection),
            )

    async def save_turn_origin(self, user_id, thread_id, run_id, message_id, checkpoint_id):
        async with self.transaction():
            await self.db.execute(
                "INSERT INTO turn_origins VALUES (?, ?, ?, ?, ?)",
                (user_id, thread_id, run_id, message_id, checkpoint_id),
            )

    async def turn_origin(self, user_id, thread_id, message_id):
        rows = await self.committed_rows(
            "SELECT checkpoint_id FROM turn_origins "
            "WHERE user_id=? AND thread_id=? AND message_id=? ORDER BY rowid DESC LIMIT 1",
            (user_id, thread_id, message_id),
        )
        return rows[0][0] if rows else None

    async def latest_turn_origin(self, user_id, thread_id):
        rows = await self.committed_rows(
            "SELECT message_id,checkpoint_id FROM turn_origins "
            "WHERE user_id=? AND thread_id=? ORDER BY rowid DESC LIMIT 1",
            (user_id, thread_id),
        )
        return tuple(rows[0]) if rows else (None, None)

    async def mark_replaced(self, user_id, thread_id, message_id):
        async with self.transaction():
            await self.db.execute(
                "INSERT OR IGNORE INTO replaced_turn_messages VALUES(?,?,?)",
                (user_id, thread_id, message_id),
            )

    async def was_replaced(self, user_id, thread_id, message_id):
        return bool(
            await self.committed_rows(
                "SELECT 1 FROM replaced_turn_messages WHERE user_id=? AND thread_id=? AND message_id=?",
                (user_id, thread_id, message_id),
            )
        )

    async def was_submitted(self, run_id):
        return bool(
            await self.committed_rows(
                "SELECT 1 FROM submitted_runs WHERE run_id=? LIMIT 1", (run_id,)
            )
        )

    async def owner(self, thread_id: str) -> str | None:
        rows = await self.committed_rows(
            "SELECT user_id FROM sessions WHERE thread_id=?", (thread_id,)
        )
        return rows[0]["user_id"] if rows else None

    async def binding_agent(self, user_id: str, thread_id: str) -> str | None:
        """Resolve an instance binding created before its first indexed turn."""
        async with self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_bindings'"
        ) as tables:
            if not await tables.fetchone():
                return None
        async with self.db.execute(
            "SELECT agent_id FROM session_bindings WHERE user_id=? AND thread_id=?",
            (user_id, thread_id),
        ) as cursor:
            row = await cursor.fetchone()
        return row["agent_id"] if row else None

    async def bound_output(self, user_id: str, thread_id: str, agent_id: str) -> Path | None:
        async with self.db.execute(
            "SELECT output_dir FROM session_bindings WHERE user_id=? AND thread_id=? AND agent_id=?",
            (user_id, thread_id, agent_id),
        ) as cursor:
            row = await cursor.fetchone()
            return Path(row["output_dir"]) if row else None

    async def list(self, user_id: str, limit: int, *, agent_id: str | None = None) -> list[dict]:
        where = "user_id=?"
        params = [user_id]
        if agent_id is not None and self.multi_agent:
            where += " AND agent_id=?"
            params.append(agent_id)
        rows = await self.committed_rows(
            f"SELECT * FROM sessions WHERE {where} ORDER BY updated_at DESC, thread_id DESC LIMIT ?",
            (*params, limit),
        )
        return [dict(row) for row in rows]

    async def start(
        self, user_id: str, thread_id: str, run_id: str, text: str, *, agent_id: str = "dataagent"
    ):
        now = datetime.now(UTC).isoformat()
        try:
            async with self.transaction():
                await self.db.execute(
                    "INSERT INTO submitted_runs VALUES (?, ?)", (thread_id, run_id)
                )
                extra_value = ""
                owner_check = ""
                params = (user_id, thread_id, " ".join(text.split())[:100], now, now, run_id)
                if self.multi_agent:
                    async with self.db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_bindings'"
                    ) as tables:
                        has_bindings = await tables.fetchone()
                    if has_bindings:
                        async with self.db.execute(
                            "SELECT user_id, agent_id FROM session_bindings WHERE thread_id=?",
                            (thread_id,),
                        ) as cursor:
                            binding = await cursor.fetchone()
                        if binding and tuple(binding) != (user_id, agent_id):
                            raise ValueError(
                                f"Session {thread_id} belongs to a different user or agent"
                            )
                    extra_value = ", ?"
                    owner_check = "WHERE sessions.agent_id=excluded.agent_id"
                    params += (agent_id,)
                cursor = await self.db.execute(
                    f"""
                    INSERT INTO sessions VALUES (?, ?, ?, ?, ?, 'running', NULL, ?{extra_value}, NULL)
                    ON CONFLICT(user_id, thread_id) DO UPDATE SET
                        updated_at=excluded.updated_at, status='running',
                        last_run_id=excluded.last_run_id, last_error_code=NULL
                    {owner_check}
                    """,
                    params,
                )
                if not cursor.rowcount:
                    raise ValueError(f"Session {thread_id} belongs to a different agent")
        except sqlite3.IntegrityError:
            raise ValueError(
                f"Run was already submitted or session {thread_id} does not belong to user {user_id}. "
                "Choose one of this user's sessions or start a new one."
            ) from None

    async def finish(
        self,
        user_id: str,
        thread_id: str,
        status: str,
        checkpoint_id: str | None = None,
        error_code: str | None = None,
    ):
        async with self.transaction():
            await self.db.execute(
                """
                UPDATE sessions SET status=?, updated_at=?,
                    last_checkpoint_id=COALESCE(?, last_checkpoint_id),
                    last_error_code=COALESCE(?, last_error_code)
                WHERE user_id=? AND thread_id=?
            """,
                (
                    status,
                    datetime.now(UTC).isoformat(),
                    checkpoint_id,
                    error_code,
                    user_id,
                    thread_id,
                ),
            )

    async def interrupt_waiting(self, user_id: str, thread_id: str, run_id: str) -> None:
        """Mark a waiting turn as interrupted if it is still current."""
        async with self.transaction():
            await self.db.execute(
                """
                UPDATE sessions SET status='interrupted', updated_at=?, last_error_code='CANCELLED'
                WHERE user_id=? AND thread_id=? AND status='waiting' AND last_run_id=?
            """,
                (datetime.now(UTC).isoformat(), user_id, thread_id, run_id),
            )


class SessionTurn:
    """One GUI or TUI turn against the shared session index.

    Cancellation leaves ``status`` as ``interrupted`` so ``release`` matches the
    terminal route. A successful checkpoint is written only through ``complete``.
    A stop or a model error stores the checkpoint the graph actually reached,
    so the next turn reads the same messages the transcript shows.
    """

    def __init__(
        self,
        sessions: Sessions,
        user_id: str,
        thread_id: str,
        *,
        agent_id: str = "dataagent",
        defer_finish: bool = False,
    ):
        self.agent_id = agent_id
        self.sessions = sessions
        self.user_id = user_id
        self.thread_id = thread_id
        self.status = "interrupted"
        self.error_code: str | None = None
        self.checkpoint_id: str | None = None
        self.defer_finish = defer_finish

    async def start(self, run_id: str, text: str) -> None:
        await self.sessions.start(
            self.user_id, self.thread_id, run_id, text, agent_id=self.agent_id
        )

    async def complete(self, checkpoint_id: str) -> None:
        self.status = "completed"
        self.error_code = None
        await self._finish(checkpoint_id)

    async def _finish(self, checkpoint_id: str) -> None:
        self.checkpoint_id = checkpoint_id
        if not self.defer_finish:
            await self.sessions.finish(
                self.user_id, self.thread_id, self.status, checkpoint_id, error_code=self.error_code
            )

    async def release(self) -> None:
        if not self.defer_finish and self.status != "completed":
            await self.sessions.finish(
                self.user_id, self.thread_id, self.status, error_code=self.error_code
            )

    async def settle(self, graph, *, complete: bool = False):
        """Point the session row at the checkpoint this turn reached.

        ``complete`` accepts a completed graph or a supported HITL pause.
        Other pending work is an error.
        A turn that stored no messages leaves the previous checkpoint in place.
        """
        latest = await graph.aget_state({"configurable": {"thread_id": self.thread_id}})
        configurable = (latest.config or {}).get("configurable") or {}
        checkpoint_id = configurable.get("checkpoint_id")
        if complete:
            if pending_interactions(latest):
                self.status = "waiting_for_input"
                await self._finish(checkpoint_id)
                return latest
            if latest.next:
                raise RuntimeError("Agent stopped with unfinished work or an unsupported interrupt")
            await self.complete(latest.config["configurable"]["checkpoint_id"])
            return latest
        if checkpoint_id and (latest.values or {}).get("messages"):
            await self._finish(checkpoint_id)
        return latest


def continuation_configurable(thread_id: str, row: dict | None) -> dict:
    """Graph address for a load and the next turn. A saved checkpoint wins; otherwise the thread head."""
    configurable = {"thread_id": thread_id}
    checkpoint_id = row.get("last_checkpoint_id") if row else None
    if checkpoint_id:
        configurable["checkpoint_id"] = checkpoint_id
    return configurable


class _ReadOnlyCheckpointSaver(AsyncSqliteSaver):
    async def setup(self) -> None:
        """The existing schema is read-only and does not need WAL or table setup."""


async def archived_session_state(home: Path, agent_id: str, thread_id: str, row: dict):
    path = instance_checkpoint_path(home, agent_id)
    if not path.is_file() and not row["last_checkpoint_id"]:
        return {}
    # Deleted instance checkpoints cannot change. This also avoids creating sidecars
    # when opening a checkpoint database left by a previous WAL-based runtime.
    async with aiosqlite.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True) as db:
        saver = _ReadOnlyCheckpointSaver(db)
        return await saved_session_state(saver, thread_id, row)


async def saved_session_state(saver, thread_id: str, row: dict):
    """Load the transcript without rebuilding the model or plugin graph."""
    configurable = continuation_configurable(thread_id, row)
    saved = await saver.aget_tuple({"configurable": configurable})
    if saved is None:
        return {}
    values = saved.checkpoint["channel_values"]
    return {
        "messages": await checkpoint_messages(saver, configurable, saved=saved),
        "hitl_history": values.get("hitl_history", {}),
        "hitl_feedback": values.get("hitl_feedback", {}),
    }


def public_session(row: dict) -> dict:
    return {
        "threadId": row["thread_id"],
        **({"agentId": row["agent_id"]} if "agent_id" in row else {}),
        "title": row["title"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
        # Preserve the status enum used by the session clients.
        "status": "interrupted" if row["status"] == "waiting" else row["status"],
        "hasCheckpoint": bool(row["last_checkpoint_id"]),
    }
