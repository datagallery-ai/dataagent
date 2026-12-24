"""Plugin state helpers and private, checkpointed fields on the root graph."""

import inspect
import re
from collections.abc import Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from typing import Annotated, Any, NotRequired, Required, get_args, get_origin, get_type_hints

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import PrivateStateAttr
from langgraph.runtime import get_runtime
from langgraph.types import Command, Overwrite
from pydantic import ConfigDict, JsonValue, TypeAdapter, ValidationError
from typing_extensions import TypedDict, is_typeddict

from dataagent.config.declarations import NAME_PATTERN, PluginSpec
from dataagent.extensions.loading import PythonLoader

_JSON_OBJECT = TypeAdapter(dict[str, JsonValue], config=ConfigDict(allow_inf_nan=False))


def _state_key(plugin_id: str) -> str:
    # Both '-' and '_' are valid in IDs. Keep the original spelling in the channel.
    return f"plugin_{plugin_id}"


def _registered_key(plugin_id: str) -> str:
    if not re.fullmatch(NAME_PATTERN, plugin_id):
        raise ValueError("Invalid plugin ID")
    # LangGraph drops unknown channels. Check declarations during execution
    # while allowing standalone construction of update dictionaries.
    try:
        runtime = get_runtime()
    except RuntimeError:
        runtime = None
    if runtime is not None:
        registered = getattr(runtime.context, "_plugin_state_ids", None)
        if registered is not None and plugin_id not in registered:
            raise ValueError(f"Plugin {plugin_id!r} has no registered state.schema")
    return _state_key(plugin_id)


def _json_state(plugin_id: str, value: Any) -> dict[str, JsonValue]:
    """Validate even untyped nested values and return an independent JSON tree."""
    try:
        return _JSON_OBJECT.validate_python(value, strict=True)
    except ValidationError:
        raise ValueError(f"Plugin {plugin_id!r} state must be a finite JSON object") from None


def _check_patch(patch: dict) -> None:
    # LangGraph interprets these wire formats as Overwrite before the reducer.
    if patch.keys() == {"__overwrite__"} or (
        patch.get("type") == "__overwrite__" and "value" in patch
    ):
        raise ValueError("Reserved Overwrite update, use reset_plugin_state() to clear state")


def read_plugin_state(state: Mapping[str, Any], plugin_id: str) -> dict[str, Any]:
    """Read a detached snapshot from a Hook's state or a tool's runtime.state."""
    return deepcopy(state.get(_registered_key(plugin_id), {}))


def update_plugin_state(plugin_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    """Return a field delta for a state Hook or Command.update."""
    key = _registered_key(plugin_id)
    data = _json_state(plugin_id, patch)
    _check_patch(data)
    return {key: data}


def reset_plugin_state(plugin_id: str) -> dict[str, Any]:
    """Clear one plugin's current state without modifying other fields or past checkpoints."""
    return {_registered_key(plugin_id): Overwrite(value={})}


def _validate_reducer(label, reducer):
    for target in (reducer, reducer.__call__):
        if (
            inspect.iscoroutinefunction(target)
            or inspect.isgeneratorfunction(target)
            or inspect.isasyncgenfunction(target)
        ):
            raise TypeError(f"{label} reducer must be synchronous and return a value")
    try:
        parameters = inspect.signature(reducer).parameters.values()
    except (TypeError, ValueError):
        raise TypeError(f"{label} reducer signature is unavailable") from None
    if len(parameters) != 2 or any(
        param.kind
        not in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        for param in parameters
    ):
        raise TypeError(f"{label} reducer must accept two positional arguments")


def _field_reducers(plugin_id: str, schema: type):
    reducers = {}
    for field, annotation in get_type_hints(schema, include_extras=True).items():
        # Required and NotRequired may wrap Annotated or be wrapped by it.
        while get_origin(annotation) in (Required, NotRequired, Annotated):
            annotation, *metadata = get_args(annotation)
            for reducer in metadata:
                if not callable(reducer):
                    continue  # Preserve unrelated metadata such as Pydantic constraints.
                label = f"Plugin {plugin_id!r} field {field!r}"
                if field in reducers:
                    raise TypeError(f"{label} has multiple reducers")
                _validate_reducer(label, reducer)
                reducers[field] = reducer
    return reducers


def _make_reducer(plugin_id: str, schema: type):
    reducers = _field_reducers(plugin_id, schema)
    adapter = TypeAdapter(schema)
    if not adapter.pydantic_complete:
        adapter.rebuild()

    def validate(data):
        try:
            merged = adapter.validate_python(data, strict=True, extra="forbid")
        except ValidationError as error:
            # Report the field and reason without echoing business data.
            issue = error.errors(include_input=False)[0]
            field = ".".join(map(str, issue["loc"]))
            raise ValueError(
                f"Invalid plugin {plugin_id!r} state field {field!r}: {issue['type']}"
            ) from None
        return _json_state(plugin_id, merged)

    def merge(current, patch):
        if not isinstance(patch, dict):
            raise TypeError(f"Plugin {plugin_id!r} state update must be a dictionary")
        _check_patch(patch)
        # Validate deltas before invoking plugin code. Existing fields satisfy required keys.
        result = validate({**current, **patch})
        reduced = False
        for field, reducer in reducers.items():
            if field not in patch or field not in current:
                continue
            try:
                result[field] = reducer(deepcopy(current[field]), result[field])
            except Exception:
                raise ValueError(
                    f"Plugin {plugin_id!r} reducer failed for field {field!r}"
                ) from None
            reduced = True
        return validate(result) if reduced else result

    return merge


class PluginStateMiddleware(AgentMiddleware):
    """Declare private channels and validate writes before LangGraph checkpoints them."""

    def __init__(self, schemas: dict[str, type]):
        self._reducers = {}
        fields = {}
        for plugin_id, schema in schemas.items():
            key = _state_key(plugin_id)
            reducer = _make_reducer(plugin_id, schema)
            self._reducers[key] = reducer
            # LangGraph takes the last Annotated metadata item as the binary reducer.
            fields[key] = Annotated[schema, PrivateStateAttr, reducer]
        self.state_schema = TypedDict("PluginStates", fields, total=False)

    def validate_update(self, state, result) -> None:
        # Pending writes are saved before channels run their reducers. Preview each
        # merge here, but return the original deltas so parallel tools compose.
        pending = {}
        for item in result if isinstance(result, (list, tuple)) else (result,):
            if isinstance(item, Command) and item.graph != Command.PARENT:
                # Use the same ordered writes as StateGraph, including repeated keys.
                writes = item._update_as_tuples()
            elif isinstance(item, dict):
                writes = item.items()
            else:
                continue
            for key, patch in writes:
                if key not in self._reducers:
                    continue
                current = pending.get(key, state.get(key, {}))
                if isinstance(current, Overwrite) or (
                    isinstance(patch, Overwrite) and (patch.value != {} or key in pending)
                ):
                    raise ValueError("Plugin state reset must be a single Overwrite({})")
                pending[key] = (
                    patch if isinstance(patch, Overwrite) else self._reducers[key](current, patch)
                )

    def wrap_tool_call(self, request, handler):
        result = handler(request)
        self.validate_update(request.state, result)
        return result

    async def awrap_tool_call(self, request, handler):
        result = await handler(request)
        self.validate_update(request.state, result)
        return result


def compile_plugin_state(
    selected_plugins: Sequence[tuple[Path, PluginSpec]],
    loader: PythonLoader,
) -> PluginStateMiddleware | None:
    schemas = {}
    for root, spec in selected_plugins:
        if spec.state is None:
            continue
        key = _state_key(spec.id)
        if spec.id in schemas:
            raise ValueError(f"Conflicting plugin state field: {key}")
        schema = loader.load(root, spec.state.schema_ref)
        if not is_typeddict(schema):
            raise TypeError(f"Plugin {spec.id!r} state.schema must reference a TypedDict")
        schemas[spec.id] = schema
    return PluginStateMiddleware(schemas) if schemas else None
