"""Read-only authoring contract for independent clients of Runtime.

Validation uses the same preparation as registration, without activating an agent,
importing plugin Python, invoking a model or writing instance state.
"""

import asyncio

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from dataagent.host import (
    authoring_catalog,
    authoring_plugin_tree,
    read_authoring_plugin_file,
    resolve_authoring_models,
    validate_authoring_config,
    validate_plugin_package,
)
from dataagent.server.envelopes import success
from dataagent.server.instances import get_instances

router = APIRouter(prefix="/api/v1/runtime")


class ValidationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    yaml: str = Field(max_length=2_000_000)
    instance_manifests: dict[str, str] = Field(default_factory=dict, max_length=128)
    plugin_manifests: dict[str, str] = Field(default_factory=dict, max_length=128)


@router.post("/resolve-models")
async def resolve_models(body: ValidationInput, request: Request):
    """Resolve model aliases from a submitted config without exposing credentials."""
    instances = get_instances(request.app)

    try:
        return success(
            await asyncio.to_thread(
                resolve_authoring_models,
                body.yaml,
                instance_manifests=body.instance_manifests,
                home=instances.home,
                user_id=instances.user_id,
                env_file=instances.env_file,
            )
        )
    except (ValueError, OSError, TypeError):
        # Configuration can contain secrets and host paths; keep errors generic.
        raise HTTPException(422, "Unable to resolve models from Runtime configuration") from None


@router.get("/resources")
async def resources(request: Request):
    instances = get_instances(request.app)
    try:
        return success(
            await asyncio.to_thread(authoring_catalog, instances.home, env_file=instances.env_file)
        )
    except (ValueError, OSError):
        raise HTTPException(422, "Invalid preinstalled plugin catalog") from None


@router.get("/plugin-tree")
async def plugin_tree(request: Request, plugin_id: str | None = None, include_files: bool = True):
    instances = get_instances(request.app)
    try:
        return success(
            await asyncio.to_thread(
                authoring_plugin_tree, instances.home, plugin_id, include_files=include_files
            )
        )
    except NotImplementedError:
        raise HTTPException(
            501, "Plugin browsing is unavailable on this filesystem platform"
        ) from None
    except ValueError:
        raise HTTPException(400, "Invalid plugin ID") from None


@router.get("/plugin-file")
async def plugin_file(request: Request, plugin_id: str, path: str):
    instances = get_instances(request.app)
    try:
        return success(
            await asyncio.to_thread(read_authoring_plugin_file, instances.home, plugin_id, path)
        )
    except NotImplementedError:
        raise HTTPException(
            501, "Plugin browsing is unavailable on this filesystem platform"
        ) from None
    except ValueError:
        raise HTTPException(400, "Invalid plugin path") from None
    except OSError:
        raise HTTPException(404, "Plugin file not found") from None
    except OverflowError:
        raise HTTPException(413, "Plugin file exceeds the 100 MiB preview limit") from None


@router.post("/validate")
async def validate_config(body: ValidationInput, request: Request):
    instances = get_instances(request.app)
    return success(
        await asyncio.to_thread(
            validate_authoring_config,
            body.yaml,
            body.plugin_manifests,
            instance_manifests=body.instance_manifests,
            home=instances.home,
            user_id=instances.user_id,
            env_file=instances.env_file,
        )
    )


class PluginValidationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    files: dict[str, str | None] = Field(max_length=20000)


@router.post("/validate-plugin")
async def validate_plugin(body: PluginValidationInput, request: Request):
    instances = get_instances(request.app)
    if (
        sum(len(value.encode("utf-8")) for value in body.files.values() if value is not None)
        > 32 * 1024 * 1024
    ):
        raise HTTPException(413, "Plugin validation text exceeds 32 MiB")
    return success(
        await asyncio.to_thread(
            validate_plugin_package, body.files, home=instances.home, env_file=instances.env_file
        )
    )
