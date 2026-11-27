"""Exercise the interactive example through real configuration, tools and HTTP contracts."""

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from langchain_core.tools import ToolException

from dataagent import AgentContext, LaunchOptions, prepare_runtime
from dataagent.extensions.compiler import compile_extensions
from dataagent.extensions.loading import select_plugins
from dataagent.semantic_client import SemanticServiceClient

ROOT = Path(__file__).resolve().parents[1]
PREFIX = "semantic-service__"


@pytest.fixture
def semantic_example(tmp_path, monkeypatch):
    """Read the checked-in product YAML without a model or a network connection."""
    values = {
        "LLM_MODEL": "unused-example-model",
        "LLM_BASE_URL": "https://model.invalid/v1",
        "LLM_API_KEY": "unused-example-key",
        "SEMANTIC_BASE_URL": "https://semantic.invalid",
        "SEMANTIC_DATABASE": "demo_db",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    env_file = tmp_path / "semantic.env"
    env_file.write_text("", encoding="utf-8")
    runtime = prepare_runtime(
        LaunchOptions(
            cwd=ROOT,
            config=ROOT / "examples/semantic-service.yaml",
            env_file=env_file,
        )
    )
    compiled = compile_extensions(
        select_plugins(runtime.settings.plugins, runtime.extensions.plugin_roots)
    )
    tools = {tool.name.removeprefix(PREFIX): tool for tool in compiled["tools"]}
    return runtime, tools


def tool_runtime(runtime, client):
    return SimpleNamespace(context=AgentContext(runtime, semantic_client=client))


def test_semantic_example_loads_only_its_read_only_tools(semantic_example):
    runtime, tools = semantic_example
    assert runtime.settings.plugins.enabled == ("semantic-service",)
    assert runtime.settings.plugins.config["semantic-service"]["database"] == "demo_db"
    assert runtime.settings.semantic.base_url == "https://semantic.invalid"
    assert set(tools) == {
        "list_semantic_layer_tables",
        "get_semantic_layer_table_schema",
        "list_database_tables",
        "get_table_schema",
        "get_join_relations",
        "semantic_retrieve",
        "search_semantic_entities",
        "search_semantic_dsl",
    }
    for tool in tools.values():
        properties = tool.tool_call_schema.model_json_schema()["properties"]
        assert "runtime" not in properties
        assert "database" not in properties


@pytest.mark.asyncio
async def test_semantic_example_distinguishes_retrieval_and_business_tables(semantic_example):
    runtime, tools = semantic_example
    requests = []
    payloads = {
        "/api/semantic/v1/retrieval/tables": {"tables": ["data_table"], "count": 1},
        "/api/semantic/v1/retrieval/tables/data_table/schema": {"schema": {"columns": []}},
        "/api/semantic/v1/advanced-search/table-list": [{"demo_db.orders": "Orders"}],
        "/api/semantic/v1/advanced-search/table-columns-info": {"columns": ["order_id"]},
        "/api/semantic/v1/advanced-search/joinable-tables": [{"join": "orders.customer_id"}],
    }

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=payloads[request.url.path])

    with SemanticServiceClient(
        "https://semantic.invalid", transport=httpx.MockTransport(respond)
    ) as client:
        injected = tool_runtime(runtime, client)
        assert await tools["list_semantic_layer_tables"].coroutine(runtime=injected)
        assert await tools["get_semantic_layer_table_schema"].coroutine(
            table="data_table", runtime=injected
        )
        assert await tools["list_database_tables"].coroutine(runtime=injected, limit=17)
        assert await tools["get_table_schema"].coroutine(
            table_name="demo_db.orders", runtime=injected, limit=31
        )
        assert await tools["get_join_relations"].coroutine(
            table_names=["demo_db.orders", "demo_db.customers"], runtime=injected
        )
        assert all(request.method == "GET" for request in requests)
        assert requests[0].url.path == "/api/semantic/v1/retrieval/tables"
        assert requests[1].url.path == "/api/semantic/v1/retrieval/tables/data_table/schema"
        assert dict(requests[2].url.params) == {"databaseName": "demo_db", "limit": "17"}
        assert dict(requests[3].url.params) == {"tableName": "demo_db.orders", "limit": "31"}
        assert requests[4].url.params.get_list("dbTableNames") == [
            "demo_db.orders",
            "demo_db.customers",
        ]
        # The example borrows the host connection; every tool must leave it usable.
        assert client.list_retrieval_tables() == payloads[requests[0].url.path]


@pytest.mark.asyncio
async def test_semantic_example_retrieval_search_and_dsl_contracts(semantic_example):
    runtime, tools = semantic_example
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"entities": [{"guid": "match-1"}]})

    with SemanticServiceClient(
        "https://semantic.invalid", transport=httpx.MockTransport(respond)
    ) as client:
        injected = tool_runtime(runtime, client)
        await tools["semantic_retrieve"].coroutine(query="查询订单指标", runtime=injected)
        await tools["search_semantic_entities"].coroutine(
            type_name="metric_instance", runtime=injected, limit=7, offset=14
        )
        await tools["search_semantic_entities"].coroutine(
            type_name="udf_function", keyword="IsEmpty", runtime=injected, limit=9, offset=18
        )
        query = 'udf_function where name like "*Empty*"'
        await tools["search_semantic_dsl"].coroutine(query=query, runtime=injected)

    retrieve, enumerate_entities, keyword_search, dsl = requests
    assert retrieve.method == "POST"
    assert retrieve.url.path == "/api/semantic/v1/semantic/retrieve"
    assert json.loads(retrieve.content) == {"query": "查询订单指标", "db_name": "demo_db"}
    assert enumerate_entities.method == "GET"
    assert enumerate_entities.url.path == "/api/semantic/v1/search/basic"
    assert dict(enumerate_entities.url.params) == {
        "typeName": "metric_instance",
        "limit": "7",
        "offset": "14",
    }
    assert keyword_search.method == "GET"
    assert keyword_search.url.path == "/api/semantic/v1/search/fulltext"
    for name, value in {
        "typeName": "udf_function",
        "query": "IsEmpty",
        "limit": "9",
        "offset": "18",
    }.items():
        assert keyword_search.url.params[name] == value
    assert dsl.method == "GET"
    assert dsl.url.path == "/api/semantic/v1/search/dsl"
    assert dsl.url.params["query"] == query


@pytest.mark.asyncio
async def test_semantic_example_reports_missing_client(semantic_example):
    runtime, tools = semantic_example
    with pytest.raises((ToolException, ValueError), match="semantic"):
        await tools["list_semantic_layer_tables"].coroutine(runtime=tool_runtime(runtime, None))


@pytest.mark.asyncio
@pytest.mark.parametrize("limit,offset", [(0, 0), (201, 0), (25, -1)])
async def test_semantic_example_rejects_invalid_paging_before_request(
    semantic_example, limit, offset
):
    runtime, tools = semantic_example
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"entities": []})

    with SemanticServiceClient(
        "https://semantic.invalid", transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(ToolException, match="limit"):
            await tools["search_semantic_entities"].coroutine(
                type_name="metric_instance",
                runtime=tool_runtime(runtime, client),
                limit=limit,
                offset=offset,
            )
    assert requests == []


@pytest.mark.asyncio
async def test_semantic_example_rejects_blank_database_before_request(semantic_example):
    runtime, tools = semantic_example
    plugins = runtime.settings.plugins.model_copy(
        update={"config": {"semantic-service": {"database": "  "}}}
    )
    invalid = replace(runtime, settings=runtime.settings.model_copy(update={"plugins": plugins}))
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=[])

    with SemanticServiceClient(
        "https://semantic.invalid", transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises((ToolException, ValueError), match="database"):
            await tools["list_database_tables"].coroutine(runtime=tool_runtime(invalid, client))
    assert requests == []


@pytest.mark.asyncio
async def test_semantic_example_does_not_expose_http_query_secrets(semantic_example):
    runtime, tools = semantic_example
    secret = "private-query-token-98ba"

    def reject(request):
        return httpx.Response(403, json={"error": f"do not expose {secret}"})

    with SemanticServiceClient(
        "https://semantic.invalid", transport=httpx.MockTransport(reject)
    ) as client:
        with pytest.raises(ToolException) as caught:
            await tools["search_semantic_dsl"].coroutine(
                query=f'udf_function where name="{secret}"', runtime=tool_runtime(runtime, client)
            )
    assert secret not in str(caught.value)
    assert "search_dsl" in str(caught.value)
