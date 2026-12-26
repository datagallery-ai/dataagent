"""MCP server exposing semantic-service metadata tools.

Server name: ``metadata``.  These seven tools are the only ones that need the
semantic service; they write raw evidence to ``<workspace>/metadata`` so the
``checks`` server can reason over the same facts without calling the service.
"""

from __future__ import annotations

import re
import sys
from functools import lru_cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcp.server.fastmcp import FastMCP

from servers.common.config import PluginConfig, load_config
from servers.common.semantic_client import SemanticServiceClient, SemanticServiceError
from servers.common.session_paths import ensure_task_workspace, save_evidence

mcp = FastMCP("metadata")

_TABLE_NAME = re.compile(r"[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*")
_UDF_DSL_ATTRIBUTES = frozenset(
    {"name", "function_description", "prototype", "category", "description", "type"}
)


@lru_cache(maxsize=1)
def _config() -> PluginConfig:
    return load_config()


def _client() -> SemanticServiceClient:
    semantic = _config().semantic
    return SemanticServiceClient(
        semantic.base_url,
        auth=semantic.auth,
        timeout=semantic.timeout,
        verify=semantic.verify_tls,
    )


def _workspace() -> Path:
    return ensure_task_workspace(_config())


def _require_table_name(value: str) -> str:
    if not isinstance(value, str) or _TABLE_NAME.fullmatch(value) is None:
        raise ValueError("Table name must use lowercase db.table identifiers")
    return value


def _failure(kind: str, exc: Exception) -> dict:
    return {"ok": False, "error": str(exc), "error_kind": kind}


def _table_schema(table_name: str) -> dict:
    _require_table_name(table_name)
    data = _client().get_table_columns_info(table_name, limit=1000)
    if not data:
        # The service returns an empty payload for an unknown table.  Do not
        # persist it as schema evidence: an empty record would make later
        # checks look like they had been verified against a real schema.
        return {
            "ok": True,
            "data": {},
            "exists": False,
            "warning": "semantic service returned no columns; do not assume the table exists",
        }
    saved = save_evidence(_workspace(), "schema", table_name, data)
    return {"ok": True, "exists": True, **saved}


@mcp.tool()
def get_table_schema(table_name: str) -> dict:
    """Retrieve all columns of a db.table, preserving its database prefix."""
    try:
        return _table_schema(table_name)
    except ValueError as exc:
        return _failure("invalid_argument", exc)
    except SemanticServiceError as exc:
        return _failure(exc.kind, exc)


@mcp.tool()
def get_join_relations(table_names: list[str]) -> dict:
    """Retrieve known join relationships for fully qualified table names."""
    try:
        for name in table_names:
            _require_table_name(name)
        data = _client().get_joinable_tables(table_names)
        return {"ok": True, **save_evidence(_workspace(), "joins", table_names, data)}
    except ValueError as exc:
        return _failure("invalid_argument", exc)
    except SemanticServiceError as exc:
        return _failure(exc.kind, exc)


@mcp.tool()
def search_udf_function_by_name_keyword(keyword: str) -> dict:
    """Search UDF names and descriptions, retaining prototypes and examples."""
    try:
        criterion = [
            {
                "attributeName": attribute,
                "operator": "CONTAINS_LIKE",
                "attributeValue": keyword,
            }
            for attribute in ("name", "function_description", "prototype", "category")
        ]
        data = _client().search_basic(
            {
                "typeName": "udf_function",
                "offset": 0,
                "limit": 25,
                "entityFilters": {"condition": "OR", "criterion": criterion},
                "attributes": [
                    "qualified_name",
                    "prototype",
                    "args",
                    "function_description",
                    "examples",
                ],
            }
        )
        return {"ok": True, **save_evidence(_workspace(), "udf", keyword, data)}
    except SemanticServiceError as exc:
        return _failure(exc.kind, exc)


@mcp.tool()
def search_udf_function_by_dsl(attribute_name: str, attribute_value: str) -> dict:
    """Search UDF metadata by one known attribute and fetch each entity's details."""
    if attribute_name not in _UDF_DSL_ATTRIBUTES:
        return _failure("invalid_argument", ValueError("Unsupported UDF search attribute"))
    try:
        value = attribute_value.replace("\\", "\\\\").replace('"', '\\"')
        client = _client()
        raw = client.search_dsl(f'udf_function where {attribute_name} like "*{value}*"')
        entities = []
        for entity in raw.get("entities", []):
            guid = entity.get("guid")
            entities.append(client.get_entity_by_guid(guid) if guid else entity)
        payload = {"entities": entities}
        return {
            "ok": True,
            **save_evidence(_workspace(), "udf", {attribute_name: attribute_value}, payload),
        }
    except SemanticServiceError as exc:
        return _failure(exc.kind, exc)


@mcp.tool()
def validate_table_name(table_name: str) -> dict:
    """Validate a user-specified db.table against configured allowed databases."""
    try:
        _require_table_name(table_name)
        allowed = _config().allowed_databases
        if allowed and table_name.split(".", 1)[0] not in allowed:
            raise ValueError(f"Database is not in allowed_databases: {list(allowed)}")
    except ValueError as exc:
        return {"ok": True, "valid": False, "error": str(exc)}
    return {"ok": True, "valid": True, "error": None}


@mcp.tool()
def check_table_existence(table_name: str) -> dict:
    """Check metadata existence; service errors never mean 'table absent'."""
    try:
        result = _table_schema(table_name)
    except ValueError as exc:
        return _failure("invalid_argument", exc)
    except SemanticServiceError as exc:
        return _failure(exc.kind, exc)
    return {**result, "exists": bool(result.get("data"))}


@mcp.tool()
def query_sql_process(target_table: str) -> dict:
    """Retrieve an existing table's INSERT expression for an incremental column task."""
    try:
        _require_table_name(target_table)
        result = _client().get_entity_by_unique_attribute(
            "sql_process", "target_table", target_table
        )
    except ValueError as exc:
        return _failure("invalid_argument", exc)
    except SemanticServiceError as exc:
        return _failure(exc.kind, exc)
    expression = result.get("entity", {}).get("attributes", {}).get("expression", "")
    saved = save_evidence(_workspace(), "sql_process", target_table, result)
    return {"ok": True, **saved, "expression": expression, "target_table": target_table}


if __name__ == "__main__":
    mcp.run(transport="stdio")
