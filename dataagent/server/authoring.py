"""Read-only authoring contract for independent clients of Runtime.

Validation uses the same preparation as registration, without activating an agent,
importing plugin Python, invoking a model or writing instance state.
"""

import asyncio

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from dataagent.host import authoring_catalog, validate_authoring_config, validate_plugin_package
from dataagent.server.envelopes import success
from dataagent.server.instances import get_instances

router = APIRouter(prefix="/api/v1/runtime")


class ValidationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    yaml: str = Field(max_length=2_000_000)
    plugin_manifests: dict[str, str] = Field(default_factory=dict, max_length=128)


@router.post("/resolve-models")
async def resolve_models(body: ValidationInput, request: Request):
    """Resolve model aliases from a submitted config without exposing credentials."""
    instances = get_instances(request.app)

    def resolve():
        from dataagent.host import parse_instance_config

        config = parse_instance_config(body.yaml)
        runtime = config.prepare(
            config.agent_id or "model-preview",
            host_home=instances.home,
            user_id=instances.user_id,
            env_file=instances.env_file,
        )
        models = [
            {"id": alias, "name": settings.name}
            for alias, settings in runtime.settings.models.items()
        ]
        return {
            "selected": runtime.settings.dataagent.model,
            "models": models,
        }

    try:
        return success(await asyncio.to_thread(resolve))
    except (ValueError, OSError, TypeError):
        # Configuration can contain secrets and host paths; keep errors generic.
        raise HTTPException(422, "Unable to resolve models from Runtime configuration") from None


@router.get("/resources")
async def resources(request: Request):
    instances = get_instances(request.app)
    try:
        return success(await asyncio.to_thread(authoring_catalog, instances.home))
    except (ValueError, OSError):
        raise HTTPException(422, "Invalid preinstalled plugin catalog") from None


@router.post("/validate")
async def validate_config(body: ValidationInput, request: Request):
    instances = get_instances(request.app)
    return success(
        await asyncio.to_thread(
            validate_authoring_config,
            body.yaml,
            body.plugin_manifests,
            home=instances.home,
            user_id=instances.user_id,
            env_file=instances.env_file,
        )
    )


class PluginValidationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    files: dict[str, str | None] = Field(max_length=20000)


@router.post("/validate-plugin")
async def validate_plugin(body: PluginValidationInput):
    if (
        sum(len(value.encode("utf-8")) for value in body.files.values() if value is not None)
        > 32 * 1024 * 1024
    ):
        raise HTTPException(413, "Plugin validation text exceeds 32 MiB")
    return success(await asyncio.to_thread(validate_plugin_package, body.files))
