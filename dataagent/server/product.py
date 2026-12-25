"""Product routes mounted on the same process as the conversation engine."""

from __future__ import annotations

from typing import Literal

from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict
from starlette.types import ASGIApp, Receive, Scope, Send

from dataagent.server.a2a.request_context import audit
from dataagent.server.envelopes import error, success
from dataagent.server.instances import active_agents, implicit_agent_id, require_agent_id


def is_conversation_path(path: str) -> bool:
    """True for agent routes that require a live engine.

    The Agent Card is static discovery data, so it stays available while the engine starts.
    """
    if path in {
        "/api/v1/runs",
        "/api/v1/sessions",
        "/api/v1/extensions/plugins",
        "/api/v1/extensions/revision",
        "/api/v1/skills",
        "/a2a/jsonrpc",
    }:
        return True
    return path.startswith(
        (
            "/api/v1/runs/",
            "/api/v1/sessions/",
            "/api/v1/extensions/plugins/",
            "/api/v1/skills/",
        )
    )


class CancelRunRequest(BaseModel):
    """Optional body for the cancel route. The values mirror what the Web sends."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    reason: (
        Literal[
            "user-requested",
            "user-requested-takeover",
            "stale-active-run-unlock",
        ]
        | None
    ) = None


def conversation_status(app: FastAPI, agent_id: str | None = None) -> dict:
    """Report whether the selected in-process engine is ready."""
    instance_id = getattr(app.state, "conversation_instance_id", "")
    agents = active_agents(app, agent_id)
    if agents is None:
        return {"ready": False, **({"instanceId": instance_id} if agent_id is not None else {})}
    from dataagent.server.app import agentkit_health_body

    return {"ready": True, **agentkit_health_body(agents.runtime, instance_id, agents.model)}


def register_product_routes(app: FastAPI, *, multi_agent: bool = False) -> None:
    """Register /healthz, /ready, and /api/v1 routes. Conversation routes stay separate."""

    agent_header = Depends(require_agent_id if multi_agent else implicit_agent_id)

    @app.get("/healthz")
    @app.head("/healthz", include_in_schema=multi_agent)
    async def healthz(agent_id: str | None = agent_header) -> JSONResponse:
        return success({"status": "ok", "conversation": conversation_status(app, agent_id)})

    @app.get("/ready")
    @app.head("/ready", include_in_schema=multi_agent)
    async def ready(agent_id: str | None = agent_header) -> JSONResponse:
        if agent_id is not None:
            instances = getattr(app.state, "instances", None)
            if instances is not None:
                await instances.describe(agent_id)
        conversation = conversation_status(app, agent_id)
        if not conversation["ready"]:
            return error("CONVERSATION_UNAVAILABLE", "Conversation engine is not ready.", 503)
        return success({"status": "ready", "conversation": conversation})

    @app.get("/api/v1/capabilities")
    async def capabilities(_agent_id: str | None = agent_header) -> JSONResponse:
        return success(
            {
                "interaction.resume": True,
                "conversation.memory": True,
                "artifact.export": False,
                "artifact.list": True,
            }
        )

    @app.get("/api/v1/me")
    async def me(_agent_id: str | None = agent_header) -> JSONResponse:
        user_id = _local_user_id(app)
        return success(
            {
                "user": {"id": user_id, "displayName": user_id},
                "workspace": {"id": "local", "name": "Local"},
            }
        )

    @app.post("/api/v1/runs/{run_id}/cancel")
    async def cancel_run(
        run_id: str, agent_id: str | None = agent_header, body: CancelRunRequest | None = None
    ) -> Response:
        from dataagent.server.app import cancel_active_run

        reason = body.reason if body is not None else None
        audit(
            "runs.cancel_requested",
            run_id=run_id,
            reason=reason,
        )
        if not cancel_active_run(app, run_id, agent_id):
            return error("RESOURCE_NOT_FOUND", "Run is not active.", 404)
        return Response(status_code=204)


class ConversationReadyGuard:
    """Return 503 for conversation routes until the in-process engine is ready."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and is_conversation_path(scope.get("path") or ""):
            fastapi_app = scope.get("app")
            if fastapi_app is None or active_agents(fastapi_app) is None:
                await error("CONVERSATION_UNAVAILABLE", "Conversation engine is not ready.", 503)(
                    scope, receive, send
                )
                return
        await self.app(scope, receive, send)


def _local_user_id(app: FastAPI) -> str:
    agents = active_agents(app)
    runtime = (
        agents.runtime if agents is not None else getattr(app.state, "conversation_runtime", None)
    )
    return str(
        getattr(getattr(runtime, "paths", None), "user_id", None)
        or getattr(app.state, "local_user_id", "default")
    )
