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

import anyio
from fastapi import HTTPException
from fastapi.responses import StreamingResponse

MAX_EVENTS = 10000
MAX_REPLAY_BYTES = 32 * 1024 * 1024
MAX_FINISHED_RUNS = 256
logger = logging.getLogger(__name__)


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
            "CREATE TABLE IF NOT EXISTS browser_runs (id TEXT PRIMARY KEY, owner TEXT, agent TEXT, thread TEXT, digest TEXT, status TEXT)"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS browser_events (run TEXT, seq INTEGER, data TEXT, PRIMARY KEY(run,seq))"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS browser_completions (seq INTEGER PRIMARY KEY AUTOINCREMENT, run TEXT UNIQUE)"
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
        if run in self._unpersisted:
            row["status"] = self._unpersisted[run]
            try:
                await self.persist_terminal(run, row["status"])
            except Exception:
                pass  # The producer logged the failure; retain the terminal state.
        return row

    async def persist_terminal(self, run, status):
        async with self.sessions.transaction() as db:
            await db.execute("UPDATE browser_runs SET status=? WHERE id=?", (status, run))
            # Cleanup may itself have failed. Repair only this turn, never a
            # newer run or an already-settled checkpoint/status.
            await db.execute(
                "UPDATE sessions SET status=? WHERE status='running' AND last_run_id=? "
                "AND (user_id,thread_id) IN "
                "(SELECT owner,thread FROM browser_runs WHERE id=?)",
                (status, run, run),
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
                "INSERT INTO browser_runs VALUES (?,?,?,?,?,?)",
                (body.run_id, owner, agent or "", body.thread_id, self.digest(body), "running"),
            )

    async def start(self, body, owner, agent, events, release, *, registered=False):
        if not registered:
            await self.register(body, owner, agent)
        task = asyncio.create_task(self.produce(body.run_id, events, release))
        self.tasks.add(task)
        task.add_done_callback(self.finished)

    def finished(self, task):
        self.tasks.discard(task)
        if not task.cancelled() and task.exception():
            logger.error("Background run producer failed", exc_info=task.exception())

    async def produce(self, run, events, release):
        seq = 0
        status = "interrupted"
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
                async with self.sessions.transaction():
                    await self.sessions.db.execute(
                        "INSERT INTO browser_events VALUES (?,?,?)", (run, seq, data)
                    )
                    await self.sessions.db.execute(
                        "DELETE FROM browser_events WHERE run=? AND seq<=?", (run, sizes[0][0] - 1)
                    )
                for line in data.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
                    if line.startswith("data:"):
                        event = json.loads(line[5:])
                        if not event.get("subagentRunId") and event.get("type") in (
                            "RUN_FINISHED",
                            "RUN_ERROR",
                        ):
                            status = (
                                event.get("metadata", {}).get("status", "completed")
                                if event["type"] == "RUN_FINISHED"
                                else ("cancelled" if event.get("code") == "CANCELLED" else "error")
                            )
        finally:
            # Neither closing the generator nor releasing its session may skip
            # terminalization. Shield cleanup from a disconnected/shutting-down
            # host's cancellation scope, while still releasing the busy lock.
            with anyio.CancelScope(shield=True):
                try:
                    try:
                        await events.aclose()
                    finally:
                        await release()
                finally:
                    self._unpersisted[run] = status
                    try:
                        await self.persist_terminal(run, status)
                    except Exception:
                        logger.exception(
                            "Could not persist terminal run status; retained in memory"
                        )

    async def response(self, run, owner, agent, after=0):
        row = await self.row(run, owner, agent)
        if row is None:
            raise HTTPException(404, "Run not found")
        [(first, last)] = await self.sessions.committed_rows(
            "SELECT MIN(seq),MAX(seq) FROM browser_events WHERE run=?", (run,)
        )
        if (first and after < first - 1) or (
            first is None and row["status"] not in ("running", "interrupted")
        ):
            raise HTTPException(410, "Event window expired; reload the session snapshot")
        if after > (last or 0):
            raise HTTPException(409, "Event cursor is ahead of this run")

        async def subscribe():
            cursor = after
            while True:
                rows = await self.sessions.committed_rows(
                    "SELECT seq,data FROM browser_events WHERE run=? AND seq>? ORDER BY seq LIMIT 128",
                    (run, cursor),
                )
                for seq, data in rows:
                    if seq != cursor + 1:
                        yield (
                            "data: "
                            + json.dumps(
                                {
                                    "type": "RUN_ERROR",
                                    "code": "EVENT_WINDOW_EXPIRED",
                                    "message": "Reload the session snapshot",
                                }
                            )
                            + "\n\n"
                        )
                        return
                    cursor = seq
                    yield f"id: {seq}\n{data}"
                row = await self.row(run, owner, agent)
                if not rows and row["status"] != "running":
                    # The terminal event and status are committed in order, but
                    # this poll can read the event table just before that commit
                    # and the status just after it. Re-read once after observing
                    # the terminal status so the final event is not skipped.
                    terminal_rows = await self.sessions.committed_rows(
                        "SELECT seq,data FROM browser_events WHERE run=? AND seq>? ORDER BY seq LIMIT 128",
                        (run, cursor),
                    )
                    if terminal_rows:
                        continue
                    if row["status"] == "interrupted":
                        yield (
                            "data: "
                            + json.dumps(
                                {
                                    "type": "RUN_ERROR",
                                    "code": "RUN_INTERRUPTED",
                                    "message": "Run interrupted; reload the saved conversation",
                                }
                            )
                            + "\n\n"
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
