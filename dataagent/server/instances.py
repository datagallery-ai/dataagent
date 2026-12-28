"""Agent instances and their lifetimes within a single product backend."""

import asyncio
import logging
import os
import shutil
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, NamedTuple
from uuid import uuid4

import aiosqlite
import anyio
from fastapi import FastAPI, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from dataagent.host import (
    AGENT_ID_PATTERN,
    InstanceConfigError,
    async_sqlite_write_lock,
    multi_agent_state_dir,
    parse_instance_config,
)
from dataagent.server.agents import SessionAgents, open_session_agents
from dataagent.server.envelopes import error, success
from dataagent.server.sessions import Sessions, home_lock

DEFAULT_AGENT = "dataagent"
logger = logging.getLogger("dataagent.api")


def _save_config(path: Path, body: bytes) -> None:
    # NamedTemporaryFile creates the file with owner-only permissions.
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(temporary, path)
        finally:
            stream.close()
            temporary.unlink(missing_ok=True)


def _read_saved_config(path: Path):
    if path.resolve(strict=True) != path or not path.is_file():
        raise OSError("Expected a regular instance configuration file")
    return parse_instance_config(path.read_text(encoding="utf-8"))


async def _finish_storage_change(operation):
    """Keep a started mutation consistent if its request is cancelled."""
    with anyio.CancelScope(shield=True):
        task = asyncio.create_task(operation)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise


class ActiveInstance:
    """Gate runs and readers while the instance is being deleted."""

    def __init__(self, agents, resources):
        self.agents = agents
        self.resources = resources
        self.lock = asyncio.Lock()
        self.running = 0
        self.reading = 0
        self.readers_done = asyncio.Event()
        self.readers_done.set()
        self.deleted = False

    def release_run(self) -> None:
        self.running -= 1

    async def close(self) -> None:
        await self.readers_done.wait()
        await self.resources.aclose()


BUNDLE_MEDIA_TYPE = "application/vnd.datagallery.agent-bundle+json"


class RegistrationBundle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    yaml: str = Field(max_length=2_000_000)
    instance_manifests: dict[str, str] = Field(max_length=128)


class LoadInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_config_digest: str | None = Field(
        default=None, alias="expectedConfigDigest", pattern=r"^[0-9a-f]{64}$"
    )


class _InstanceRecord(NamedTuple):
    digest: str | None
    plugin_id: str | None
    deleted_at: str | None
    entry_kind: str | None


class Instances:
    def __init__(self, home, user_id, env_file, db, database, resources, model):
        self.home = home
        self.user_id = user_id
        self.env_file = env_file
        self.db = db
        self.database = database
        self.resources = resources
        self.model = model
        self.active: dict[str, ActiveInstance] = {}
        self.lock = asyncio.Lock()

    async def lookup(self, agent_id):
        async with self.db.execute(
            "SELECT digest, plugin_id, deleted_at, entry_kind FROM agent_instances WHERE agent_id=?",
            (agent_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return _InstanceRecord(*row) if row is not None else None

    async def record(self, agent_id, *, include_deleted=False):
        record = await self.lookup(agent_id)
        if record is None or (record.deleted_at is not None and not include_deleted):
            raise HTTPException(404, "Agent instance not found")
        return record

    async def describe(self, agent_id):
        record = await self.record(agent_id)
        return self.metadata(agent_id, record.plugin_id)

    async def load(self, agent_id, expected_digest=None):
        """Explicitly reload a persisted instance without creating or rebinding it."""
        async with self.lock:
            record = await self.record(agent_id)
            if agent_id in self.active:
                return self.metadata(agent_id, record.plugin_id)
            digest = record.digest
            if digest is None:
                # The caller verifies against its original immutable build, not
                # against this potentially changed on-disk registration file.
                if expected_digest is None:
                    raise HTTPException(
                        409, "Legacy instance requires a verified configuration fingerprint"
                    )
                digest = expected_digest
            return await self._restore(agent_id, digest, record)

    async def _restore(self, agent_id, digest, record, *, automatic_replay=False):
        # Both entry points hold the registry lock through verification and activation.
        path = self.home / "instances" / agent_id / "config.yaml"
        try:
            config = await asyncio.to_thread(_read_saved_config, path)
        except InstanceConfigError:
            if not automatic_replay:
                raise
            raise HTTPException(500, "Saved instance configuration is invalid") from None
        except (OSError, UnicodeError, RuntimeError):
            raise HTTPException(
                500 if automatic_replay else 409, "Saved instance configuration is unavailable"
            ) from None
        if config.digest != digest and not automatic_replay:
            try:
                package_path = path.with_name("registration.v5.json")
                package = await asyncio.to_thread(package_path.read_bytes)
                config = await asyncio.to_thread(config.restore_package, package, digest)
            except (OSError, InstanceConfigError):
                raise HTTPException(
                    409, "Saved instance identity does not match registration"
                ) from None
        valid_ids = (None,) if automatic_replay else (None, agent_id)
        if config.agent_id not in valid_ids or config.digest != digest:
            raise HTTPException(409, "Saved instance identity does not match registration")
        if agent_id in self.active:
            return self.metadata(agent_id, record.plugin_id)
        runtime = await asyncio.to_thread(
            config.prepare,
            agent_id,
            host_home=self.home,
            user_id=self.user_id,
            env_file=self.env_file,
            allow_legacy_tls=True,
        )
        entry = runtime.plugin_entry
        loaded_plugin = entry.manifest.id if entry else None
        loaded_kind = entry.kind if entry else None
        if loaded_plugin != record.plugin_id or (
            record.entry_kind is not None and loaded_kind != record.entry_kind
        ):
            raise HTTPException(409, "Saved instance entry does not match registration")
        # Older registrations only stored the plugin ID. Pin the kind after a verified load.
        confirm_identity = record.digest is None or (
            record.entry_kind is None and loaded_kind is not None
        )
        await _finish_storage_change(
            self._activate(
                runtime,
                agent_id,
                digest=digest,
                plugin_id=record.plugin_id,
                body=None,
                confirm_identity=confirm_identity,
            )
        )
        return self.metadata(agent_id, record.plugin_id)

    def metadata(self, agent_id, plugin_id=None):
        return {
            "agentId": agent_id,
            "pluginId": plugin_id,
            "revision": 1,
            "status": "ready" if agent_id in self.active else "unloaded",
        }

    async def acquire_run(self, agent_id) -> ActiveInstance:
        active = self.active.get(agent_id)
        if active is None:
            await self.record(agent_id)
            raise HTTPException(409, "Agent instance is not loaded")
        async with active.lock:
            if active.deleted:
                raise HTTPException(404, "Agent instance not found")
            active.running += 1
            return active

    @asynccontextmanager
    async def read(self, agent_id):
        active = self.active.get(agent_id)
        if active is not None:
            async with active.lock:
                if active.deleted:
                    active = None
                else:
                    active.reading += 1
                    active.readers_done.clear()
        if active is None:
            record = await self.record(agent_id, include_deleted=True)
            if record.deleted_at is None:
                raise HTTPException(409, "Agent instance is not loaded")
            yield None
            return
        try:
            yield active.agents
        finally:
            active.reading -= 1
            if active.reading == 0:
                active.readers_done.set()

    async def delete(self, agent_id):
        await _finish_storage_change(self._delete(agent_id))

    async def _delete(self, agent_id):
        async with self.lock:
            active = self.active.get(agent_id)
            if active is None:
                await self._mark_deleted(agent_id)
                return
            async with active.lock:
                if active.running:
                    raise HTTPException(409, "Agent instance still has active runs")
                await self._mark_deleted(agent_id)
                active.deleted = True
                del self.active[agent_id]
        try:
            await active.close()
        except Exception:
            logger.error("Could not release resources for agent instance %s", agent_id)

    async def _mark_deleted(self, agent_id):
        try:
            async with async_sqlite_write_lock(self.database):
                async with self.db.execute(
                    "UPDATE agent_instances SET deleted_at=? WHERE agent_id=? AND deleted_at IS NULL",
                    (datetime.now(UTC).isoformat(), agent_id),
                ) as cursor:
                    if not cursor.rowcount:
                        raise HTTPException(404, "Agent instance not found")
        except (aiosqlite.Error, ValueError):
            raise HTTPException(500, "Could not delete the agent instance") from None

    async def ready(self):
        try:
            async with self.db.execute("SELECT agent_id FROM agent_instances LIMIT 1") as cursor:
                await cursor.fetchone()
        except (aiosqlite.Error, ValueError):
            return False
        return True

    async def register(self, config, body: bytes):
        agent_id, digest = config.agent_id, config.digest
        if agent_id == DEFAULT_AGENT:
            raise HTTPException(409, "The agentId 'dataagent' is reserved")
        async with self.lock:
            if agent_id is None:
                agent_id = f"agent-{uuid4().hex}"
                while (
                    await self.lookup(agent_id) is not None
                    or (self.home / "instances" / agent_id).exists()
                ):
                    agent_id = f"agent-{uuid4().hex}"
                record = None
            else:
                record = await self.lookup(agent_id)
            if record is not None:
                if record.deleted_at is not None:
                    raise HTTPException(409, "This agentId has been deleted")
                if record.digest != digest or record.plugin_id is not None:
                    automatic_digest = config.automatic_digest
                    if config.package is not None or (
                        record.digest is not None and record.digest != automatic_digest
                    ):
                        raise HTTPException(
                            409, "A different configuration already owns this agentId"
                        )
                    metadata = await self._restore(
                        agent_id,
                        automatic_digest,
                        record,
                        automatic_replay=True,
                    )
                    return metadata, 200
            if agent_id in self.active:
                return self.metadata(agent_id), 200
            runtime = await asyncio.to_thread(
                config.prepare,
                agent_id,
                host_home=self.home,
                user_id=self.user_id,
                env_file=self.env_file,
                allow_legacy_tls=record is not None,
            )
            plugin_id = (
                runtime.plugin_entry.manifest.id if runtime.plugin_entry is not None else None
            )
            await _finish_storage_change(
                self._activate(
                    runtime,
                    agent_id,
                    digest=digest,
                    plugin_id=plugin_id,
                    body=body if record is None else None,
                    package=config.package if record is None else None,
                )
            )
            return self.metadata(agent_id, plugin_id), 201 if record is None else 200

    async def _activate(
        self, runtime, agent_id, *, digest, plugin_id, body, package=None, confirm_identity=False
    ):
        instance_dir = runtime.paths.instance_home
        entry_kind = runtime.plugin_entry.kind if runtime.plugin_entry else None
        created = False
        try:
            if body is not None:
                instance_dir.mkdir(parents=True, mode=0o700)
                created = True
            async with AsyncExitStack() as candidate:
                agents = await candidate.enter_async_context(
                    open_session_agents(runtime, model=self.model, for_registration=True)
                )
                if body is not None:
                    if package is not None:
                        await asyncio.to_thread(
                            _save_config, instance_dir / "registration.v5.json", package
                        )
                    await asyncio.to_thread(_save_config, instance_dir / "config.yaml", body)
                    async with async_sqlite_write_lock(self.database):
                        await self.db.execute(
                            "INSERT INTO agent_instances(agent_id, digest, plugin_id, entry_kind) "
                            "VALUES (?, ?, ?, ?)",
                            (agent_id, digest, plugin_id, entry_kind),
                        )
                elif confirm_identity:
                    async with async_sqlite_write_lock(self.database):
                        await self.db.execute(
                            "UPDATE agent_instances SET digest=COALESCE(digest, ?), "
                            "entry_kind=COALESCE(entry_kind, ?) WHERE agent_id=?",
                            (digest, entry_kind, agent_id),
                        )
                self.publish(agent_id, agents, candidate.pop_all())
        except BaseException as exc:
            if created:
                try:
                    await asyncio.to_thread(shutil.rmtree, instance_dir)
                except OSError:
                    logger.error("Could not clean up staging files for agent instance %s", agent_id)
                    raise HTTPException(500, "Could not save the agent instance") from None
            if not isinstance(exc, Exception) or isinstance(exc, InstanceConfigError):
                raise
            raise HTTPException(500, "Could not save the agent instance") from None

    def publish(self, agent_id, agents, resources):
        self.resources.push_async_callback(resources.aclose)
        self.active[agent_id] = ActiveInstance(agents, resources)


@asynccontextmanager
async def instance_lifespan(app, home, user_id, env_file, model, *, home_locked=False):
    with home_lock(home, already_locked=home_locked, multi_agent=True):
        state_dir = multi_agent_state_dir(home)
        state_dir.mkdir(mode=0o700, exist_ok=True)
        for name in ("skills", "plugins"):
            (home / name).mkdir(mode=0o700, exist_ok=True)
        async with AsyncExitStack() as resources:
            path = state_dir / "sessions.sqlite"
            sessions = await resources.enter_async_context(Sessions(path, multi_agent=True))
            db = await resources.enter_async_context(aiosqlite.connect(path, isolation_level=None))
            await db.execute("PRAGMA busy_timeout=30000")
            await db.execute(
                "CREATE TABLE IF NOT EXISTS agent_instances "
                "(agent_id TEXT PRIMARY KEY, digest TEXT, plugin_id TEXT, deleted_at TEXT, "
                "entry_kind TEXT)"
            )
            async with db.execute("PRAGMA table_info(agent_instances)") as cursor:
                columns = {row[1] for row in await cursor.fetchall()}
            if "plugin_id" not in columns:
                await db.execute("ALTER TABLE agent_instances ADD COLUMN plugin_id TEXT")
            if "deleted_at" not in columns:
                await db.execute("ALTER TABLE agent_instances ADD COLUMN deleted_at TEXT")
            if "entry_kind" not in columns:
                await db.execute("ALTER TABLE agent_instances ADD COLUMN entry_kind TEXT")
            instances = Instances(home, user_id, env_file, db, path, resources, model)
            app.state.sessions = sessions
            app.state.instances = instances
            try:
                yield
            finally:
                app.state.instances = None
                app.state.sessions = None


async def require_agent_id(
    request: Request,
    agent_id: Annotated[str, Header(alias="X-Agent-Id", pattern=f"^{AGENT_ID_PATTERN}$")],
) -> str:
    if len(request.headers.getlist("x-agent-id")) != 1:
        raise HTTPException(422, "Send exactly one X-Agent-Id header")
    return agent_id


async def implicit_agent_id() -> None:
    """Ordinary serve has one instance and accepts its original requests."""


def get_instances(app: FastAPI) -> Instances:
    instances = getattr(app.state, "instances", None)
    if instances is None:
        raise HTTPException(503, "Agent runtime is not ready")
    return instances


def active_agents(app: FastAPI, agent_id: str | None = None) -> SessionAgents | None:
    """Look up the Agent selected by a serve or Runtime request without taking a lease."""
    if agent_id is None:
        return getattr(app.state, "agents", None)
    instances = getattr(app.state, "instances", None)
    active = instances.active.get(agent_id) if instances is not None else None
    return active.agents if active is not None else None


@asynccontextmanager
async def read_agents(app: FastAPI, agent_id: str | None):
    """Protect Runtime reads from deletion. An archived Runtime instance yields None."""
    if agent_id is None:
        yield active_agents(app)
        return
    async with get_instances(app).read(agent_id) as agents:
        yield agents


def register_instance_routes(app: FastAPI):
    @app.get("/api/v1/runtime/ready")
    @app.head("/api/v1/runtime/ready")
    async def runtime_ready():
        instances = getattr(app.state, "instances", None)
        if instances is None or not await instances.ready():
            return error("CONVERSATION_UNAVAILABLE", "Agent runtime is not ready.", 503)
        return success({"status": "ready"})

    @app.get("/api/v1/agents")
    async def list_agents():
        instances = get_instances(app)
        async with instances.db.execute(
            "SELECT agent_id, plugin_id FROM agent_instances WHERE deleted_at IS NULL ORDER BY agent_id"
        ) as cursor:
            return success(
                {"agents": [instances.metadata(*row) for row in await cursor.fetchall()]}
            )

    @app.get("/api/v1/agents/{agent_id}")
    async def get_agent(agent_id: str):
        return success(await get_instances(app).describe(agent_id))

    @app.post("/api/v1/agents/{agent_id}/load")
    async def load_agent(agent_id: str, body: LoadInput | None = None):
        try:
            return success(
                await get_instances(app).load(
                    agent_id, body.expected_config_digest if body else None
                )
            )
        except InstanceConfigError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.delete("/api/v1/agents/{agent_id}", status_code=204)
    async def delete_agent(agent_id: str):
        await get_instances(app).delete(agent_id)
        return Response(status_code=204)

    @app.post(
        "/api/v1/agents",
        responses={201: {"description": "Agent instance created"}},
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/yaml": {"schema": {"type": "string"}},
                    BUNDLE_MEDIA_TYPE: {"schema": RegistrationBundle.model_json_schema()},
                },
            }
        },
    )
    async def register_agent(request: Request):
        instances = get_instances(app)
        media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if media_type not in {"", "application/yaml", BUNDLE_MEDIA_TYPE}:
            raise HTTPException(415, "Send the instance configuration as application/yaml")
        body = await request.body()
        try:
            yaml_text = body.decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(422, "Configuration must be UTF-8 YAML") from None
        try:
            bundle = None
            if media_type == BUNDLE_MEDIA_TYPE:
                try:
                    bundle = RegistrationBundle.model_validate_json(yaml_text)
                except ValueError:
                    raise HTTPException(422, "Invalid instance package") from None
                yaml_text = bundle.yaml
                body = yaml_text.encode()
            config = await asyncio.to_thread(parse_instance_config, yaml_text)
            if bundle is not None:
                config = config.bind_package(yaml_text, bundle.instance_manifests)
            if not media_type and config.agent_id is None:
                raise HTTPException(415, "Send the instance configuration as application/yaml")
            metadata, status = await instances.register(config, body)
        except InstanceConfigError as exc:
            raise HTTPException(422, str(exc)) from None
        return success(metadata, status_code=status)
