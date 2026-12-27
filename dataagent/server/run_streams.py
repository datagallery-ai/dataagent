"""Runtime-owned execution with bounded, persistent event replay.

Opt-in for browser hosts. Disconnecting a subscriber never cancels the producer.
The existing request-owned stream contract remains available to other clients.
"""

import asyncio
import hashlib
import json
import logging
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime

import anyio
from fastapi import HTTPException
from fastapi.responses import StreamingResponse

MAX_EVENTS = 10000
MAX_REPLAY_BYTES = 32 * 1024 * 1024
MAX_FINISHED_RUNS = 256
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Terminal:
    status: str = "interrupted"
    frame: tuple[int, str, int] | None = None
    checkpoint: str | None = None
    error_code: str | None = None


def _terminal_status(data):
    for line in data.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if not line.startswith("data:"):
            continue
        event = json.loads(line[5:])
        if event.get("subagentRunId"):
            continue
        if event["type"] == "RUN_FINISHED":
            return (event.get("metadata") or {}).get("status", "completed"), None
        if event["type"] == "RUN_ERROR":
            code = event.get("code")
            return ("cancelled" if code == "CANCELLED" else "error"), code
    return None


def _replay_error(code, message):
    return "data: " + json.dumps({"type": "RUN_ERROR", "code": code, "message": message}) + "\n\n"


_EXPIRED = "Event window expired; reload the session snapshot"


class RunStreams:
    def __init__(self, sessions):
        self.sessions = sessions
        self.tasks = set()
        self._admissions = {}
        self._unpersisted = {}

    @asynccontextmanager
    async def admission(self, run_id):
        entry = self._admissions.setdefault(run_id, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            async with entry[0]:
                yield
        finally:
            entry[1] -= 1
            if entry[1] == 0:
                self._admissions.pop(run_id)

    async def open(self):
        db = self.sessions.db
        await db.execute(
            "CREATE TABLE IF NOT EXISTS browser_runs (id TEXT PRIMARY KEY, owner TEXT, agent TEXT, "
            "thread TEXT, digest TEXT, status TEXT, last_event_seq INTEGER NOT NULL DEFAULT 0)"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS browser_events (run TEXT, seq INTEGER, data TEXT, PRIMARY KEY(run,seq))"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS browser_completions (seq INTEGER PRIMARY KEY AUTOINCREMENT, run TEXT UNIQUE)"
        )
        async with db.execute("PRAGMA table_info(browser_runs)") as rows:
            columns = {row[1] for row in await rows.fetchall()}
        if "last_event_seq" not in columns:
            await db.execute(
                "ALTER TABLE browser_runs ADD COLUMN last_event_seq INTEGER NOT NULL DEFAULT 0"
            )
            await db.execute(
                "UPDATE browser_runs SET last_event_seq=COALESCE("
                "(SELECT MAX(seq) FROM browser_events WHERE run=browser_runs.id), 0)"
            )
        await db.execute("UPDATE browser_runs SET status='interrupted' WHERE status='running'")
        await db.execute(
            "INSERT OR IGNORE INTO browser_completions(run) SELECT id FROM browser_runs WHERE status!='running' ORDER BY rowid"
        )
        await db.commit()
        return self

    async def close(self):
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def row(self, run, owner, agent):
        rows = await self.sessions.committed_rows("SELECT * FROM browser_runs WHERE id=?", (run,))
        row = rows[0] if rows else None
        if row is None:
            return None
        row = dict(row)
        if row["owner"] != owner or row["agent"] != (agent or ""):
            raise HTTPException(404, "Run not found")
        # A failed producer is never reported as running even if storage is
        # still unavailable. Polling also retries persistence after recovery.
        terminal = self._unpersisted.get(run)
        if terminal is not None and row["status"] == "running":
            try:
                await self._commit_terminal(run, terminal)
            except Exception:
                row["status"] = "interrupted"
            else:
                row["status"] = terminal.status
                if terminal.frame is not None:
                    row["last_event_seq"] = terminal.frame[0]
        elif terminal is not None:
            self._unpersisted.pop(run, None)
        return row

    async def persist_terminal(self, run, status):
        await self._commit_terminal(run, _Terminal(status))

    async def _write_frame(self, db, run, frame):
        seq, data, through = frame
        await db.execute("INSERT INTO browser_events VALUES (?,?,?)", (run, seq, data))
        await db.execute("DELETE FROM browser_events WHERE run=? AND seq<=?", (run, through))
        await db.execute("UPDATE browser_runs SET last_event_seq=? WHERE id=?", (seq, run))

    async def _commit_terminal(self, run, terminal):
        status = terminal.status
        async with self.sessions.transaction() as db:
            updated = await db.execute(
                "UPDATE browser_runs SET status=? WHERE id=? AND status='running'", (status, run)
            )
            if updated.rowcount:
                if terminal.frame is not None:
                    await self._write_frame(db, run, terminal.frame)
                else:
                    await db.execute(
                        "UPDATE browser_runs SET last_event_seq=MAX(last_event_seq, COALESCE("
                        "(SELECT MAX(seq) FROM browser_events WHERE run=?),0)) WHERE id=?",
                        (run, run),
                    )
                # The run and session have different cancellation enums. Only
                # settle this run, even when a failed write is retried later.
                await db.execute(
                    "UPDATE sessions SET status=?, updated_at=?, "
                    "last_checkpoint_id=COALESCE(?,last_checkpoint_id), last_error_code=? "
                    "WHERE status='running' AND last_run_id=? AND (user_id,thread_id) IN "
                    "(SELECT owner,thread FROM browser_runs WHERE id=?)",
                    (
                        "interrupted" if status == "cancelled" else status,
                        datetime.now(UTC).isoformat(),
                        terminal.checkpoint,
                        "CANCELLED" if status == "cancelled" else terminal.error_code,
                        run,
                        run,
                    ),
                )
                await db.execute("INSERT OR IGNORE INTO browser_completions(run) VALUES(?)", (run,))
                await db.execute(
                    "DELETE FROM browser_events WHERE run IN (SELECT run FROM browser_completions "
                    "ORDER BY seq DESC LIMIT -1 OFFSET ?)",
                    (MAX_FINISHED_RUNS,),
                )
        self._unpersisted.pop(run, None)

    @staticmethod
    def digest(body):
        return hashlib.sha256(
            json.dumps(
                body.model_dump(mode="json", by_alias=True), sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest()

    async def register(self, body, owner, agent):
        async with self.sessions.transaction():
            await self.sessions.db.execute(
                "INSERT INTO browser_runs(id,owner,agent,thread,digest,status) VALUES (?,?,?,?,?,?)",
                (body.run_id, owner, agent or "", body.thread_id, self.digest(body), "running"),
            )

    async def start(self, body, owner, agent, events, release, *, registered=False, turn=None):
        if not registered:
            await self.register(body, owner, agent)
        task = asyncio.create_task(self.produce(body.run_id, events, release, turn=turn))
        self.tasks.add(task)
        task.add_done_callback(self.finished)

    def finished(self, task):
        self.tasks.discard(task)
        if not task.cancelled() and task.exception():
            logger.error("Background run producer failed", exc_info=task.exception())

    async def produce(self, run, events, release, *, turn=None):
        seq = 0
        terminal = None
        committed = False
        sizes = deque()
        total = 0
        try:
            async for data in events:
                seq += 1
                size = len(data.encode("utf-8"))
                sizes.append((seq, size))
                total += size
                while len(sizes) > 1 and (len(sizes) > MAX_EVENTS or total > MAX_REPLAY_BYTES):
                    _, expired = sizes.popleft()
                    total -= expired
                frame = (seq, data, sizes[0][0] - 1)
                result = _terminal_status(data)
                if result is not None:
                    status, error_code = result
                    terminal = _Terminal(
                        status, frame, getattr(turn, "checkpoint_id", None), error_code
                    )
                    await self._commit_terminal(run, terminal)
                    committed = True
                    break
                async with self.sessions.transaction() as db:
                    await self._write_frame(db, run, frame)
        finally:
            # Neither closing the generator nor releasing its session may skip
            # terminalization. Shield cleanup from a disconnected/shutting-down
            # host's cancellation scope, while still releasing the busy lock.
            with anyio.CancelScope(shield=True):
                try:
                    try:
                        await events.aclose()
                    finally:
                        if not committed:
                            terminal = terminal or _Terminal(
                                checkpoint=getattr(turn, "checkpoint_id", None),
                                error_code=getattr(turn, "error_code", None),
                            )
                            self._unpersisted[run] = terminal
                            try:
                                await self._commit_terminal(run, terminal)
                            except Exception:
                                logger.exception(
                                    "Could not persist terminal run status; retained in memory"
                                )
                finally:
                    await release()

    async def response(self, run, owner, agent, after=0):
        row = await self.row(run, owner, agent)
        if row is None:
            raise HTTPException(404, "Run not found")
        [(first, last, last_written, status)] = await self.sessions.committed_rows(
            "SELECT MIN(e.seq),MAX(e.seq),r.last_event_seq,r.status "
            "FROM browser_runs r LEFT JOIN browser_events e ON e.run=r.id WHERE r.id=?",
            (run,),
        )
        if after > max(last_written, last or 0):
            raise HTTPException(409, "Event cursor is ahead of this run")
        if (first is not None and after < first - 1) or (
            first is None and (last_written or status not in ("running", "interrupted"))
        ):
            raise HTTPException(410, _EXPIRED)

        async def subscribe():
            cursor = after
            while True:
                rows = await self.sessions.committed_rows(
                    "SELECT seq,data FROM browser_events WHERE run=? AND seq>? ORDER BY seq LIMIT 128",
                    (run, cursor),
                )
                for seq, data in rows:
                    if seq != cursor + 1:
                        yield _replay_error("EVENT_WINDOW_EXPIRED", _EXPIRED)
                        return
                    cursor = seq
                    yield f"id: {seq}\n{data}"
                row = await self.row(run, owner, agent)
                if not rows and row["status"] != "running":
                    # The two reads can straddle the terminal transaction.
                    terminal_rows = await self.sessions.committed_rows(
                        "SELECT seq,data FROM browser_events WHERE run=? AND seq>? ORDER BY seq LIMIT 128",
                        (run, cursor),
                    )
                    if terminal_rows:
                        continue
                    if cursor < row["last_event_seq"]:
                        yield _replay_error("EVENT_WINDOW_EXPIRED", _EXPIRED)
                    elif row["status"] == "interrupted":
                        yield _replay_error(
                            "RUN_INTERRUPTED", "Run interrupted; reload the saved conversation"
                        )
                    return
                if not rows:
                    yield ": keepalive\n\n"
                    await asyncio.sleep(0.25)

        return StreamingResponse(
            subscribe(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
