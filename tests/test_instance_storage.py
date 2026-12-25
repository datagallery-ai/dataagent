import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest

from dataagent.bootstrap.paths import RuntimePaths, multi_agent_state_dir, read_session_binding
from dataagent.server.sessions import Sessions, SessionTurn, public_session


def test_scoped_paths_and_global_bindings(tmp_path):
    home = tmp_path / "home"
    host = RuntimePaths.resolve(home, (), output_root=tmp_path / "exports")
    first = host.for_instance("dataagent")
    other = host.for_instance("third")
    path, _ = first.open_session("one", create=True)
    assert first.home == host.home
    assert first.sessions_db == other.sessions_db == home / "runtime/multi-agent/sessions.sqlite"
    assert not host.sessions_db.exists()
    assert path.root == home / "instances/dataagent/runtime/users/default/sessions/one"
    assert path.outputs == tmp_path / "exports/dataagent/default/one"
    assert read_session_binding(path).outputs == path.outputs
    with pytest.raises(ValueError):
        other.open_session("two", create=True, output_dir=path.outputs / "nested")
    with pytest.raises(ValueError):
        replace(other, user_id="bob").open_session("one", create=True)
    with pytest.raises(ValueError):
        other.open_session("two", create=True, output_dir=home / "plugins")
    default_root = RuntimePaths.resolve(home, ()).for_instance("third")
    assert default_root.for_session("new").outputs == home / "instances/third/outputs/default/new"


def test_standalone_and_multi_are_independent(tmp_path):
    host = RuntimePaths.resolve(tmp_path, ())
    old, _ = host.open_session("t", create=True)
    (old.traces / "log").write_text("standalone")
    legacy_checkpoint = host.state_dir / "checkpoints.sqlite"
    legacy_checkpoint.write_bytes(b"existing")
    before = host.sessions_db.read_bytes()
    scoped = host.for_instance("dataagent")
    scoped.prepare_state_dir()
    assert scoped.open_session("t", create=False) is None
    new, _ = scoped.open_session("t", create=True)
    assert not (scoped.state_dir / legacy_checkpoint.name).exists()
    assert new != old and not (new.traces / "log").exists()
    assert scoped.open_session("t", create=True)[0] == new
    assert host.open_session("t", create=True)[0] == old
    assert host.sessions_db.read_bytes() == before


def test_instance_filesystem_does_not_initialize_standalone_users(runtime):
    from dataagent.extensions.filesystem_backend import build_filesystem_backend

    host = runtime.paths
    scoped = host.for_instance("worker")
    session, _ = scoped.open_session("thread", create=True)
    build_filesystem_backend(replace(runtime, paths=scoped), session)
    assert session.traces.is_dir() and session.artifacts.is_dir()
    assert not (host.state_dir / "users").exists()
    assert not (host.home / "outputs").exists()


@pytest.mark.asyncio
async def test_session_index_binds_agent_and_filters(tmp_path):
    async with Sessions(tmp_path / "sessions.sqlite", multi_agent=True) as sessions:
        await SessionTurn(sessions, "alice", "one", agent_id="third").start("r1", "q")
        with pytest.raises(ValueError):
            await sessions.start("alice", "one", "r2", "q", agent_id="dataagent")
        await sessions.start("alice", "one", "r2", "q", agent_id="third")
        await sessions.start("alice", "two", "r3", "q")
        rows = await sessions.list("alice", 5, agent_id="third")
        assert [public_session(row)["agentId"] for row in rows] == ["third"]


def test_instance_sdk_concurrent_nested_output_claim(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    host = RuntimePaths.resolve(tmp_path / "home", ())
    gate = Barrier(2)
    output = tmp_path / "exports"
    alias = tmp_path / "alias"
    output.mkdir()
    alias.symlink_to(output, target_is_directory=True)

    def claim(agent, requested):
        gate.wait()
        try:
            host.for_instance(agent).open_session(agent, create=True, output_dir=requested)
        except ValueError as error:
            assert "used by session" in str(error)
            return False
        return True

    with ThreadPoolExecutor(2) as pool:
        claims = [pool.submit(claim, "one", output), pool.submit(claim, "two", alias / "nested")]
        assert sorted(claim.result() for claim in claims) == [False, True]


@pytest.mark.asyncio
async def test_binding_lookup_without_index_row(tmp_path):
    host = RuntimePaths.resolve(tmp_path, ())
    third = host.for_instance("third")
    third.sessions_db.parent.mkdir(parents=True)
    async with Sessions(third.sessions_db, multi_agent=True) as index:
        assert await index.binding_agent("default", "t") is None
        third.open_session("new", create=True)
        assert await index.binding_agent("default", "new") == "third"
        with pytest.raises(ValueError):
            await index.start("default", "new", "r1", "q", agent_id="other")
        await index.start("default", "reserved", "r2", "q", agent_id="other")
        with pytest.raises(ValueError):
            third.open_session("reserved", create=True)


@pytest.mark.parametrize("entry", ["checkpoints", "session", "trace"])
def test_scoped_state_refuses_redirected_directories(tmp_path, entry):
    host = RuntimePaths.resolve(tmp_path / "home", ())
    paths = host.for_instance("third")
    outside = tmp_path / "other"
    outside.mkdir()
    redirected = paths.state_dir
    if entry == "trace":
        redirected = paths.for_session("t").traces
    redirected.parent.mkdir(parents=True)
    redirected.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        if entry == "checkpoints":
            paths.prepare_state_dir()
        else:
            paths.open_session("t", create=True)
    assert not list(outside.iterdir())


@pytest.mark.asyncio
async def test_legacy_schema_and_user_local_sdk_threads(tmp_path):
    host = RuntimePaths.resolve(tmp_path, ())
    for user in ("alice", "bob"):
        replace(host, user_id=user).open_session("t", create=True)
    async with Sessions(host.sessions_db) as index:
        await index.start("alice", "t", "run", "hello")
        (row,) = await index.list("alice", 5)
        assert "agent_id" not in row and "agentId" not in public_session(row)
        assert (await index.get("alice", "t")) == row
    with closing(sqlite3.connect(host.sessions_db)) as db:
        assert [col[1] for col in db.execute("pragma table_info(session_bindings)")] == [
            "user_id",
            "thread_id",
            "output_dir",
            "workspaces",
        ]
        assert [col[1] for col in db.execute("pragma table_info(sessions)")] == [
            "user_id",
            "thread_id",
            "title",
            "created_at",
            "updated_at",
            "status",
            "last_checkpoint_id",
            "last_run_id",
            "last_error_code",
        ]


@pytest.mark.parametrize("name", ["sessions.sqlite", "sessions.sqlite-wal"])
def test_host_state_refuses_redirected_files(tmp_path, name):
    home = tmp_path / "home"
    index_dir = multi_agent_state_dir(home)
    index_dir.mkdir(parents=True)
    target = tmp_path / "other"
    target.write_bytes(b"unchanged")
    (index_dir / name).symlink_to(target)
    with pytest.raises(ValueError, match="symlinks"):
        multi_agent_state_dir(home)
    assert target.read_bytes() == b"unchanged"


def test_multi_never_opens_standalone_sqlite(tmp_path):
    host = RuntimePaths.resolve(tmp_path, ())
    host.state_dir.mkdir()
    host.sessions_db.write_bytes(b"standalone index unavailable")
    scoped = host.for_instance("dataagent")
    assert scoped.open_session("t", create=False) is None
    created, _ = scoped.open_session("t", create=True)
    assert created == scoped.open_session("t", create=False)[0]
    assert host.sessions_db.read_bytes() == b"standalone index unavailable"


@pytest.mark.asyncio
async def test_cancelled_start_rolls_back_run_reservation(tmp_path, monkeypatch):
    import asyncio

    async with Sessions(tmp_path / "sessions.sqlite", multi_agent=True) as sessions:
        inserted = asyncio.Event()
        execute = sessions.db.execute

        async def interrupt_after_insert(*args):
            await execute(*args)
            inserted.set()
            await asyncio.Event().wait()

        with monkeypatch.context() as patch:
            patch.setattr(sessions.db, "execute", interrupt_after_insert)
            task = asyncio.create_task(
                sessions.start("alice", "first", "r1", "q", agent_id="third")
            )
            await asyncio.wait_for(inserted.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert not sessions.db.in_transaction
        await sessions.start("alice", "other", "r2", "q", agent_id="third")
        assert await sessions.get("alice", "first") is None
        await sessions.start("alice", "first", "r1", "q", agent_id="third")
