"""Runtime extension catalog and HTTP routes for plugin tools and Skills.

The compiled configuration from the current instance runtime and the already
loaded MCP tools are the authority for the catalog; Skill metadata is read with
the same extension-owned parser as SkillsMiddleware. Imported extensions become
visible here only after a build enables them in the target instance.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from dataagent import load_mcp_tools, safe_error
from dataagent.host import (
    AGENT_ID_PATTERN,
    ExtensionCatalog,
    build_extension_catalog,
    extension_revision,
    is_directly_invocable,
    read_skill_document,
    refresh_extensions,
)
from dataagent.server.envelopes import error, success
from dataagent.server.instances import implicit_agent_id, read_agents

logger = logging.getLogger("dataagent.extensions")

# Plugin and tool IDs share the declared-name pattern.
_NAME_RE = re.compile(f"^{AGENT_ID_PATTERN}$")


def valid_extension_name(name: str, *, skill: bool) -> bool:
    """Keep existing identifiers and allow digit-leading Skill names from the catalog."""
    if _NAME_RE.fullmatch(name):
        return True
    return (
        skill
        and len(name) <= 64
        and re.fullmatch(r"[0-9][a-z0-9]*(?:-[a-z0-9]+)*", name) is not None
    )


class _ExtensionState:
    """Revision-scoped catalog cache for the current SessionAgents runtime."""

    def __init__(self, agents):
        self.agents = agents
        self._runtime = None
        self._mcp_tools: tuple = ()
        self._revision: str | None = None
        self.catalog: ExtensionCatalog | None = None
        self.lock = asyncio.Lock()

    def _snapshot(self):
        runtime = self.agents.runtime
        mcp_tools = tuple(getattr(self.agents, "mcp_tools", ()) or ())
        return runtime, mcp_tools, extension_revision(runtime)

    def _fresh(self, runtime, mcp_tools, revision) -> bool:
        return (
            self.catalog is not None
            and self._runtime is runtime
            and self._revision == revision
            and len(self._mcp_tools) == len(mcp_tools)
            and all(current is cached for current, cached in zip(mcp_tools, self._mcp_tools))
        )

    async def get(self) -> ExtensionCatalog:
        runtime, mcp_tools, revision = self._snapshot()
        if self._fresh(runtime, mcp_tools, revision):
            return self.catalog
        async with self.lock:
            runtime, mcp_tools, revision = self._snapshot()
            if self._fresh(runtime, mcp_tools, revision):
                return self.catalog
            # A catalog read may precede the first run after a plugin edit. Compile
            # a private candidate; leave session graph publication to SessionAgents.
            candidate, tools = runtime, mcp_tools
            if revision != self.agents.revision:
                candidate = await asyncio.to_thread(refresh_extensions, runtime)
                if candidate.extensions.mcp_servers != runtime.extensions.mcp_servers:
                    tools = await load_mcp_tools(candidate)
            catalog = await asyncio.to_thread(build_extension_catalog, candidate, mcp_tools=tools)
            if (
                runtime is not self.agents.runtime
                or revision != extension_revision(runtime)
                or catalog.revision != extension_revision(candidate)
            ):
                raise ValueError("Extensions changed during discovery")
            self.catalog = catalog
            self._runtime = runtime
            self._mcp_tools = mcp_tools
            self._revision = revision
            return catalog


def extension_state(agents) -> _ExtensionState:
    """Return (and lazily attach) the catalog cache owned by SessionAgents."""
    state = getattr(agents, "_extension_state", None)
    if state is None:
        state = _ExtensionState(agents)
        try:
            agents._extension_state = state
        except (AttributeError, TypeError):
            pass
    return state


def _unavailable() -> JSONResponse:
    return error("CONVERSATION_UNAVAILABLE", "Conversation engine is not ready.", 503)


async def _catalog_for(
    app: FastAPI, _agent_id: str | None
) -> tuple[ExtensionCatalog | None, JSONResponse | None]:
    async with read_agents(app, _agent_id) as agents:
        if agents is None:
            return None, _unavailable()
        try:
            catalog = await extension_state(agents).get()
        except (ValueError, OSError, ImportError, AttributeError, TypeError):
            return None, error(
                "EXTENSION_RELOAD_FAILED",
                "Extension catalog unavailable. Check the installed files and retry.",
                503,
            )
        return catalog, None


async def _invoke_tool(tool: Any, arguments: dict[str, Any]):
    invoke = getattr(tool, "ainvoke", None)
    if callable(invoke):
        return await invoke(arguments)
    return await asyncio.to_thread(tool.invoke, arguments)


def register_extension_routes(app: FastAPI, *, multi_agent: bool = False) -> None:
    """Register /api/v1/extensions/* and /api/v1/skills* on a product or Runtime app."""

    from dataagent.server.instances import require_agent_id

    agent_header = Depends(require_agent_id if multi_agent else implicit_agent_id)

    @app.get("/api/v1/extensions/revision")
    async def extension_revision_route(_agent_id: str | None = agent_header) -> JSONResponse:
        catalog, failure = await _catalog_for(app, _agent_id)
        if failure is not None:
            return failure
        return success(
            {
                "revision": catalog.revision,
                "plugins": [item["id"] for item in catalog.plugins],
            }
        )

    @app.get("/api/v1/extensions/plugins")
    async def list_plugins(_agent_id: str | None = agent_header) -> JSONResponse:
        catalog, failure = await _catalog_for(app, _agent_id)
        if failure is not None:
            return failure
        data: dict[str, Any] = {"revision": catalog.revision, "plugins": catalog.plugins}
        if catalog.diagnostics:
            data["diagnostics"] = catalog.diagnostics
        return success(data)

    @app.post("/api/v1/extensions/plugins/{plugin_id}/tools/{tool_id}/invoke")
    async def invoke_plugin_tool(
        plugin_id: str,
        tool_id: str,
        request: Request,
        _agent_id: str | None = agent_header,
    ) -> JSONResponse:
        if not _NAME_RE.fullmatch(plugin_id) or not _NAME_RE.fullmatch(tool_id):
            return error("BAD_REQUEST", "Invalid plugin or tool ID.", 422)
        try:
            body = await request.json()
        except ValueError:
            return error("BAD_REQUEST", "Request body must be valid JSON.", 400)
        if not isinstance(body, dict):
            return error("BAD_REQUEST", "Request body must be a JSON object.", 422)
        arguments = body.get("arguments", {})
        if not isinstance(arguments, dict):
            return error("BAD_REQUEST", "arguments must be a JSON object.", 422)
        catalog, failure = await _catalog_for(app, _agent_id)
        if failure is not None:
            return failure
        canonical = f"{plugin_id}__{tool_id}"
        tool = catalog.tools.get(canonical)
        if tool is None:
            enabled = any(item["id"] == plugin_id for item in catalog.plugins)
            message = (
                "插件工具未安装或未启用。" if not enabled else "工具不在目标实例的工具清单中。"
            )
            return error("RESOURCE_NOT_FOUND", message, 404)
        if not is_directly_invocable(tool):
            return error(
                "TOOL_REQUIRES_RUNTIME",
                "该工具需要会话运行时上下文，不能直接调用；请在 Agent 运行中通过模型调用。",
                422,
            )
        started = time.perf_counter()
        try:
            result = await _invoke_tool(tool, arguments)
            encoded = jsonable_encoder(result)
        except Exception as exc:
            async with read_agents(app, _agent_id) as agents:
                secrets = agents.runtime.redaction_secrets if agents is not None else ()
            rendered = safe_error(exc, secrets)
            return error(
                "BAD_REQUEST"
                if isinstance(exc, (ValueError, TypeError)) or "ToolException" in type(exc).__name__
                else "INTERNAL_ERROR",
                rendered["message"],
                400 if isinstance(exc, (ValueError, TypeError)) else 500,
            )
        return success(
            {
                "tool": canonical,
                "result": encoded,
                "durationMs": round((time.perf_counter() - started) * 1000, 3),
                "requestId": request.headers.get("x-request-id"),
            }
        )

    @app.get("/api/v1/skills")
    async def list_skills(_agent_id: str | None = agent_header) -> JSONResponse:
        catalog, failure = await _catalog_for(app, _agent_id)
        if failure is not None:
            return failure
        payload: dict[str, Any] = {
            "revision": catalog.revision,
            "skills": [
                {
                    "name": entry.name,
                    "description": entry.description,
                    "allowedTools": entry.allowed_tools,
                    "path": str(entry.path),
                    "source": entry.source,
                }
                for entry in catalog.skills.values()
            ],
        }
        if catalog.diagnostics:
            payload["diagnostics"] = catalog.diagnostics
        return success(payload)

    @app.get("/api/v1/skills/{name}")
    async def read_skill(name: str, _agent_id: str | None = agent_header) -> JSONResponse:
        if not valid_extension_name(name, skill=True):
            return error("RESOURCE_NOT_FOUND", "Skill 未安装或未启用。", 404)
        catalog, failure = await _catalog_for(app, _agent_id)
        if failure is not None:
            return failure
        entry = catalog.skills.get(name)
        if entry is None:
            return error("RESOURCE_NOT_FOUND", "Skill 未安装或未启用。", 404)
        try:
            document = await asyncio.to_thread(read_skill_document, entry.path, root=catalog.home)
        except (OSError, ValueError) as exc:
            async with read_agents(app, _agent_id) as agents:
                secrets = agents.runtime.redaction_secrets if agents is not None else ()
            return error("BAD_REQUEST", safe_error(exc, secrets)["message"], 422)
        return success(
            {
                "name": entry.name,
                "description": document["metadata"]["description"],
                "content": document["content"],
                "path": str(entry.path),
                "source": entry.source,
            }
        )
