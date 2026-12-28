"""Read-only example tools borrowing the host's SemanticLayer client."""

import asyncio

import httpx
from langchain.tools import ToolRuntime
from langchain_core.tools import ToolException, tool

from dataagent import AgentContext


def _semantic_tool(function):
    native = tool(function)
    native.handle_tool_error = True
    return native


def _database(runtime: ToolRuntime[AgentContext]) -> str:
    value = runtime.context.get_plugin_config("semantic-service").get("database")
    if not isinstance(value, str) or not value.strip():
        raise ToolException("Configure a nonblank semantic-service/.plugin.yaml params.database.")
    return value.strip()


async def _request(runtime: ToolRuntime[AgentContext], method: str, *args, **kwargs):
    client = runtime.context.semantic_client
    if client is None:
        raise ToolException("Configure semantic before using the SemanticLayer example.")
    try:
        return await asyncio.to_thread(getattr(client, method), *args, **kwargs)
    except (httpx.HTTPError, ValueError) as exc:
        # Service errors can contain response bodies, URLs or credentials.
        raise ToolException(
            f"SemanticLayer {method} failed ({type(exc).__name__}). "
            "Check the service, authentication and arguments. "
            "This does not mean the requested metadata is absent."
        ) from None


@_semantic_tool
async def list_semantic_layer_tables(runtime: ToolRuntime[AgentContext]) -> dict:
    """List SemanticLayer's retrieval tables, not the business database's tables."""
    return await _request(runtime, "list_retrieval_tables")


@_semantic_tool
async def get_semantic_layer_table_schema(table: str, runtime: ToolRuntime[AgentContext]) -> dict:
    """Inspect the schema of a retrieval table returned by list_semantic_layer_tables."""
    return await _request(runtime, "get_retrieval_table_schema", table)


@_semantic_tool
async def list_database_tables(runtime: ToolRuntime[AgentContext], limit: int = 25) -> list:
    """List business tables in the configured database, using its fixed database name."""
    return await _request(runtime, "get_table_list", _database(runtime), limit=limit)


@_semantic_tool
async def get_table_schema(
    table_name: str, runtime: ToolRuntime[AgentContext], limit: int = 1000
) -> dict:
    """Get a business table's columns using an evidenced fully qualified db.table name."""
    return await _request(runtime, "get_table_columns_info", table_name, limit=limit)


@_semantic_tool
async def get_join_relations(table_names: list[str], runtime: ToolRuntime[AgentContext]) -> list:
    """Get known join relationships for fully qualified business table names."""
    return await _request(runtime, "get_joinable_tables", table_names)


@_semantic_tool
async def semantic_retrieve(query: str, runtime: ToolRuntime[AgentContext]) -> dict:
    """Retrieve semantic evidence for a natural-language question in the configured database."""
    return await _request(runtime, "semantic_retrieve", query, db_name=_database(runtime))


@_semantic_tool
async def search_semantic_entities(
    type_name: str,
    runtime: ToolRuntime[AgentContext],
    keyword: str = "",
    limit: int = 25,
    offset: int = 0,
) -> dict:
    """List a known entity type or search it by keyword, e.g. metric_instance or udf_function."""
    if not 1 <= limit <= 200 or offset < 0:
        raise ToolException("Use limit in [1, 200] and offset >= 0.")
    if keyword.strip():
        return await _request(
            runtime, "search_fulltext", keyword, type_name=type_name, limit=limit, offset=offset
        )
    entities = await _request(runtime, "search_entities", type_name, limit=limit, offset=offset)
    return {"entities": entities}


@_semantic_tool
async def search_semantic_dsl(query: str, runtime: ToolRuntime[AgentContext]) -> dict:
    """Run a SemanticLayer DSL metadata query using known entity types and attributes."""
    return await _request(runtime, "search_dsl", query)
