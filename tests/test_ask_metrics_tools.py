# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# ============================================================================
"""Tests for the ask-metrics step-by-step tools (understand, compile, execute).

The tools are loaded the way the host loads them (``PythonLoader``) and
called with a minimal runtime context, so every reply below is what the main
agent receives. The semantic layer is an ``httpx.MockTransport`` and the
business database the seeded SQLite file of ``test_ask_metrics_plugin``, whose
helpers these tests share. One test runs all three tools through
``create_agent`` with a scripted main model.
"""

import csv
import json
import sqlite3
import sys
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from conftest import ScriptedModel, call
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from plugin_fixtures import prepare_plugin_runtime
from test_ask_metrics_plugin import (
    DEPARTMENT_SQL,
    DEPARTMENTS,
    INLINED_DEPARTMENT_SQL,
    PLUGIN_ROOT,
    QUESTION,
    SEMANTIC_URL,
    _compile,
    _connect,
    _employee_count,
    _plugin_params,
    _sqlite_fixture,
    _unexpected,
)

from dataagent import SemanticServiceClient
from dataagent.bootstrap import LaunchOptions
from dataagent.client import create_agent
from dataagent.extensions.loading import PythonLoader

UNDERSTAND = "understand_metrics"
COMPILE = "compile_metrics"
EXECUTE = "execute_metrics"
TOOLS = [f"ask-metrics__{name}" for name in (UNDERSTAND, COMPILE, EXECUTE)]
UNDERSTAND_PATH = "/api/semantic/v1/metrics/query/understand"
COMPILE_PATH = "/api/semantic/v1/metrics/query/compile"
REQUEST = {"metrics": ["headcount"], "dimensions": ["employees.department"]}
INCONSISTENT = "QueryRequest 的 dataSource.dialect 是 'mysql'，与 ask-metrics 配置的数据库方言 'sqlite' 不一致；请删去这个字段，或改为配置的方言"
NEEDS_SERVICE = "ask-metrics 需要语义层服务：请在 Agent 配置中设置根级 semantic 段（base_url 等）"

if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))


def _timed_out(request):
    raise httpx.ReadTimeout("timed out", request=request)


# ------------------------------------------------------------------------ loading


def test_the_plugin_declares_the_three_tools_beside_its_subagent(tmp_path):
    extensions = _compile(
        _plugin_params(_sqlite_fixture(tmp_path)),
        semantic_client=SemanticServiceClient(SEMANTIC_URL),
    )
    tools = {tool.name: tool for tool in extensions["tools"]}

    assert sorted(tools) == sorted(TOOLS)
    assert [child["name"] for child in extensions["subagents"]] == ["ask-metrics"]
    # Each tool names the step that follows it, and the runtime is not an argument.
    assert f"ask-metrics__{COMPILE}" in tools[f"ask-metrics__{UNDERSTAND}"].description
    assert f"ask-metrics__{EXECUTE}" in tools[f"ask-metrics__{COMPILE}"].description
    assert "Nothing is executed" in tools[f"ask-metrics__{COMPILE}"].description
    for name in (COMPILE, EXECUTE):
        schema = tools[f"ask-metrics__{name}"].tool_call_schema.model_json_schema()
        assert list(schema["properties"]) == ["queries"]
        assert schema["properties"]["queries"]["minItems"] == 1
    assert list(
        tools[f"ask-metrics__{UNDERSTAND}"].tool_call_schema.model_json_schema()["properties"]
    ) == ["question"]


def test_the_routing_prompt_keeps_the_subagent_the_default(tmp_path):
    prompt = _compile(
        _plugin_params(_sqlite_fixture(tmp_path)),
        semantic_client=SemanticServiceClient(SEMANTIC_URL),
    )["system_prompt"]

    assert "For such a question, call `ask-metrics` first" in prompt
    assert "Go step by step only when you must inspect or change the query conditions" in prompt
    # the three tools are named in the order the main agent calls them
    positions = [prompt.index(name) for name in TOOLS]
    assert positions == sorted(positions)
    assert "hand over the compiled SQL unchanged, and tell the user when you change it" in prompt


async def test_the_tools_load_without_plain_plugin_module_names(tmp_path):
    """The loader drops plain ``ask_metrics`` names after assembly; nothing may import lazily."""
    saved_path = list(sys.path)
    saved_modules = {
        key: module
        for key, module in sys.modules.items()
        if key == "ask_metrics" or key.startswith("ask_metrics.")
    }
    sys.path[:] = [entry for entry in sys.path if entry != str(PLUGIN_ROOT)]
    for key in saved_modules:
        sys.modules.pop(key, None)
    try:
        tools = _load()
        client, _requests = _service({"compile": _compiled_response()})
        reply = await tools.compile.coroutine(
            _runtime(tmp_path, client), queries=[tools.QueryToCompile(request=REQUEST)]
        )
    finally:
        sys.path[:] = saved_path
        sys.modules.update(saved_modules)

    assert reply["error"] is None and reply["compiled"][0]["sql"] == INLINED_DEPARTMENT_SQL


# ---------------------------------------------------------------------- understand


async def test_understand_returns_one_request_per_sub_question_and_what_was_missed(tmp_path):
    client, requests = _service(
        {
            "understand": httpx.Response(
                200,
                json={
                    "query": "q",
                    "queries": [
                        {
                            "question": "各部门人数",
                            "note": "按部门分组",
                            "request": {"metrics": ["headcount"], "dataSource": {"db": "staff"}},
                        }
                    ],
                    "missedQueries": [
                        {"question": "离职率", "stage": "INTENT", "reason": "no such metric"}
                    ],
                },
            )
        }
    )

    reply = await _load().understand.coroutine(
        _runtime(tmp_path, client, business_context="  口径说明  "), question=f"  {QUESTION}  "
    )

    assert reply == {
        "question": QUESTION,
        "queries": [
            {
                "question": "各部门人数",
                "note": "按部门分组",
                "request": {"metrics": ["headcount"], "dataSource": {"db": "staff"}},
            }
        ],
        "missed": [{"question": "离职率", "stage": "INTENT", "reason": "no such metric"}],
        "error": None,
    }
    # the question is sent stripped, with the plugin's business context and nothing else
    (request,) = requests
    assert request.url.path == UNDERSTAND_PATH
    assert json.loads(request.content) == {"query": QUESTION, "business_context": "口径说明"}


@pytest.mark.parametrize("question", ["", "   "])
async def test_a_blank_question_is_reported_and_nothing_is_requested(tmp_path, question):
    client = SemanticServiceClient(SEMANTIC_URL, transport=httpx.MockTransport(_unexpected))

    reply = await _load().understand.coroutine(_runtime(tmp_path, client), question=question)

    assert reply == {
        "question": "",
        "queries": [],
        "missed": [],
        "error": "question 不能为空",
        "source": "tool",
        "component": "ask-metrics",
    }


@pytest.mark.parametrize(
    "respond,error",
    [
        (
            lambda _request: httpx.Response(
                400,
                json={
                    "error": "bad request",
                    "errorCode": "METAVISOR-400-00-002",
                    "errorMessage": "query must not exceed 2000 characters",
                },
            ),
            "语义层意图理解失败：HTTP 400 METAVISOR-400-00-002：query must not exceed 2000 characters",
        ),
        (
            lambda _request: httpx.Response(502, text="<html>bad gateway</html>"),
            "语义层意图理解失败：HTTP 502",
        ),
        (
            _timed_out,
            "语义层意图理解超时：POST metrics/query/understand",
        ),
    ],
)
async def test_a_failed_understand_request_is_reported_and_nothing_is_raised(
    tmp_path, respond, error
):
    client = SemanticServiceClient(SEMANTIC_URL, transport=httpx.MockTransport(respond))

    reply = await _load().understand.coroutine(_runtime(tmp_path, client), question=QUESTION)

    assert (reply["queries"], reply["missed"]) == ([], [])
    assert (reply["error"], reply["source"], reply["component"]) == (
        error,
        "tool",
        "semantic-service",
    )


@pytest.mark.parametrize(
    "bundle,message",
    [
        (
            {"query": "q", "queries": [{"question": "x", "request": REQUEST}]},
            "missedQueries 缺失，无法确认没有遗漏的子问题",
        ),
        (
            {"query": "q", "queries": [], "missedQueries": []},
            "queries 与 missedQueries 同时为空，语义层没有返回任何子问题",
        ),
        (
            {"query": "q", "queries": [{"question": "x"}], "missedQueries": []},
            "queries[0].request 必须是 JSON 对象",
        ),
        (
            {
                "query": "q",
                "queries": [{"question": "x", "request": "SELECT 1"}],
                "missedQueries": [],
            },
            "queries[0].request 必须是 JSON 对象",
        ),
        ({"query": "q", "missedQueries": {}}, "missedQueries 必须是数组"),
        ([], "响应必须是 JSON 对象"),
    ],
)
async def test_an_understand_response_that_breaks_the_contract_is_a_failure(
    tmp_path, bundle, message
):
    client, _requests = _service({"understand": httpx.Response(200, json=bundle)})

    reply = await _load().understand.coroutine(_runtime(tmp_path, client), question=QUESTION)

    assert (reply["queries"], reply["missed"]) == ([], [])
    assert reply["error"] == f"语义层意图理解的响应不符合约定：{message}"
    assert (reply["source"], reply["component"]) == ("tool", "semantic-service")


async def test_queries_may_be_omitted_when_every_sub_question_was_missed(tmp_path):
    client, _requests = _service(
        {
            "understand": httpx.Response(
                200, json={"query": "q", "missedQueries": [_missed("离职率")]}
            )
        }
    )

    reply = await _load().understand.coroutine(_runtime(tmp_path, client), question=QUESTION)

    assert reply["error"] is None
    assert reply["queries"] == []
    assert reply["missed"] == [
        {"question": "离职率", "stage": "INTENT", "reason": "no such metric"}
    ]


# ------------------------------------------------------------------------ compile


async def test_compile_fills_in_the_dialect_and_returns_sql_that_carries_its_parameters(tmp_path):
    lineage = {"cnt": ["staff.employees.id"]}
    client, requests = _service(
        {"compile": _compiled_response(lineage=lineage, warnings=["未声明粒度"])}
    )
    tools = _load()

    reply = await tools.compile.coroutine(
        _runtime(tmp_path, client),
        queries=[
            tools.QueryToCompile(
                request={**REQUEST, "dataSource": {"db": "staff"}},
                question="各部门人数",
                note="按部门分组",
            )
        ],
    )

    assert reply == {
        "dialect": "sqlite",
        "compiled": [
            {
                "question": "各部门人数",
                "sql": INLINED_DEPARTMENT_SQL,
                "error": None,
                "bind_params": [6, 0],
                "column_lineage": lineage,
                "warnings": ["未声明粒度"],
            }
        ],
        "error": None,
    }
    # The understand output names no dialect: the request carries the dialect
    # of the database this plugin executes on, and keeps what else it said.
    (request,) = requests
    assert request.url.path == COMPILE_PATH
    assert json.loads(request.content) == {
        **REQUEST,
        "dataSource": {"db": "staff", "dialect": "SQLITE"},
    }


@pytest.mark.parametrize("declared", ["sqlite", " SQLite ", "SQLITE"])
async def test_a_request_naming_the_configured_dialect_is_accepted(tmp_path, declared):
    client, requests = _service({"compile": _compiled_response()})
    tools = _load()

    reply = await tools.compile.coroutine(
        _runtime(tmp_path, client),
        queries=[tools.QueryToCompile(request={**REQUEST, "dataSource": {"dialect": declared}})],
    )

    assert reply["compiled"][0]["error"] is None
    assert json.loads(requests[0].content)["dataSource"] == {"dialect": "SQLITE"}


async def test_a_request_naming_another_dialect_fails_on_its_own_and_the_others_compile(tmp_path):
    client, requests = _service({"compile": _compiled_response()})
    tools = _load()

    reply = await tools.compile.coroutine(
        _runtime(tmp_path, client),
        queries=[
            tools.QueryToCompile(
                request={**REQUEST, "dataSource": {"dialect": "mysql"}}, question="另一个库的"
            ),
            tools.QueryToCompile(request=REQUEST, question="正常的"),
        ],
    )

    first, second = reply["compiled"]
    assert (first["question"], first["sql"], first["error"]) == ("另一个库的", None, INCONSISTENT)
    assert (first["source"], first["component"]) == ("tool", "ask-metrics")
    assert (second["question"], second["sql"], second["error"]) == (
        "正常的",
        INLINED_DEPARTMENT_SQL,
        None,
    )
    assert reply["error"] is None
    # only the request that can be compiled for this database was sent
    assert [json.loads(request.content)["dataSource"]["dialect"] for request in requests] == [
        "SQLITE"
    ]


@pytest.mark.parametrize(
    "source,message",
    [
        (
            {"dialect": "oracle"},
            "QueryRequest 的 dataSource.dialect 无效：Unsupported database.dialect 'oracle'",
        ),
        (
            {"dialect": "  "},
            "QueryRequest 的 dataSource.dialect 无效：database.dialect is required",
        ),
        ("staff", "QueryRequest 的 dataSource 必须是 JSON 对象"),
    ],
)
async def test_a_request_whose_data_source_cannot_be_read_fails_on_its_own(
    tmp_path, source, message
):
    client, requests = _service({"compile": _compiled_response()})
    tools = _load()

    reply = await tools.compile.coroutine(
        _runtime(tmp_path, client),
        queries=[
            tools.QueryToCompile(request={**REQUEST, "dataSource": source}),
            tools.QueryToCompile(request=REQUEST),
        ],
    )

    first, second = reply["compiled"]
    assert first["sql"] is None and first["error"].startswith(message)
    assert second["error"] is None
    assert len(requests) == 1


@pytest.mark.parametrize(
    "respond,error",
    [
        (
            lambda _request: httpx.Response(
                400,
                json={
                    "error": "compile failed",
                    "errorCode": "METAVISOR-400-00-605",
                    "errorMessage": "unknown metric",
                },
            ),
            "语义层查询编译失败：HTTP 400 METAVISOR-400-00-605：unknown metric",
        ),
        (
            lambda _request: httpx.Response(200, json={"sql": "  ", "bindParams": []}),
            "语义层查询编译的响应不符合约定：sql 必须是非空字符串",
        ),
        (
            lambda _request: httpx.Response(200, json={"sql": "SELECT ?", "bindParams": []}),
            "语义层查询编译的绑定参数无法写入 SQL：SQL 中有 1 个 ? 占位符，语义层返回了 0 个绑定参数",
        ),
        (
            lambda _request: httpx.Response(
                200, json={"sql": "SELECT ? AS v", "bindParams": [{"a": 1}]}
            ),
            "语义层查询编译的绑定参数无法写入 SQL：不支持的绑定参数类型：dict",
        ),
    ],
)
async def test_a_query_request_that_yields_no_sql_fails_on_its_own(tmp_path, respond, error):
    # the first request fails as given; the second, for the other QueryRequest, succeeds
    calls = []

    def handler(request):
        calls.append(request)
        return respond(request) if len(calls) == 1 else _compiled_response()

    client = SemanticServiceClient(SEMANTIC_URL, transport=httpx.MockTransport(handler))
    tools = _load()

    reply = await tools.compile.coroutine(
        _runtime(tmp_path, client),
        queries=[
            tools.QueryToCompile(request=REQUEST, question="报错的"),
            tools.QueryToCompile(request=REQUEST, question="正常的"),
        ],
    )

    first, second = reply["compiled"]
    assert (first["sql"], first["error"]) == (None, error)
    assert (first["source"], first["component"]) == ("tool", "semantic-service")
    assert second["sql"] == INLINED_DEPARTMENT_SQL and second["error"] is None
    assert reply["error"] is None


async def test_a_string_parameter_is_written_into_the_sql_as_one_literal(tmp_path):
    client, _requests = _service(
        {
            "compile": _compiled_response(
                sql="SELECT ? AS name, COUNT(*) AS cnt FROM employees GROUP BY name",
                bind=["O'Brien"],
            )
        }
    )
    tools = _load()

    reply = await tools.compile.coroutine(
        _runtime(tmp_path, client), queries=[tools.QueryToCompile(request=REQUEST)]
    )

    (entry,) = reply["compiled"]
    assert entry["sql"] == "SELECT 'O''Brien' AS name, COUNT(*) AS cnt FROM employees GROUP BY name"
    assert entry["bind_params"] == ["O'Brien"]


async def test_the_compiled_sql_fits_the_dialect_of_the_configured_database(tmp_path):
    """The plugin executes on MySQL here: the service is asked for MySQL SQL and the parameters follow its escaping."""
    client, requests = _service(
        {
            "compile": _compiled_response(
                sql="SELECT ? AS v FROM employees WHERE name = ? LIMIT 10",
                bind=["it's a\\path", "x"],
            )
        }
    )
    tools = _load()

    reply = await tools.compile.coroutine(
        _runtime(tmp_path, client, database={"db_id": "staff", "dialect": "mysql"}),
        queries=[tools.QueryToCompile(request=REQUEST)],
    )

    (entry,) = reply["compiled"]
    assert (reply["dialect"], entry["error"]) == ("mysql", None)
    assert entry["sql"] == "SELECT 'it''s a\\\\path' AS v FROM employees WHERE name = 'x' LIMIT 10"
    assert json.loads(requests[0].content)["dataSource"] == {"dialect": "MYSQL"}


# ------------------------------------------------------------------------ execute


@pytest.fixture
def db_path(tmp_path):
    """The seeded business database, at the path the plugin parameters of these tests name."""
    return _sqlite_fixture(tmp_path)


@pytest.fixture
def statements(monkeypatch):
    """Every SQL statement the plugin sends to SQLite, without the PRAGMAs the engine issues itself."""

    def traced_connect(*args, **kwargs):
        connection = _connect(*args, **kwargs)
        connection.set_trace_callback(
            lambda statement: None if statement.startswith("PRAGMA") else trace.append(statement)
        )
        return connection

    trace = []
    monkeypatch.setattr(sqlite3, "connect", traced_connect)
    return trace


async def test_execute_runs_the_sql_as_given_and_writes_one_result_file(
    tmp_path, db_path, statements
):
    client = SemanticServiceClient(SEMANTIC_URL, transport=httpx.MockTransport(_unexpected))
    tools = _load()

    reply = await tools.execute.coroutine(
        _runtime(tmp_path, client),
        queries=[tools.StatementToRun(question="各部门人数", sql=INLINED_DEPARTMENT_SQL)],
    )

    assert (reply["dialect"], reply["error"]) == ("sqlite", None)
    (result,) = reply["results"]
    assert (result["question"], result["sql"]) == ("各部门人数", INLINED_DEPARTMENT_SQL)
    assert result["executed"] is True and result["error"] is None
    assert (result["columns"], result["row_count"], result["truncated"]) == (
        ["department", "cnt"],
        6,
        False,
    )
    assert statements == [INLINED_DEPARTMENT_SQL]  # exactly the SQL it was given
    result_file = Path(result["result_file"])
    assert result_file == tmp_path / "outputs" / "ask-metrics" / f"{result['query_id']}.csv"
    with result_file.open(newline="", encoding="utf-8") as file:
        assert list(csv.reader(file)) == [
            ["department", "cnt"],
            *[list(map(str, row)) for row in DEPARTMENTS],
        ]
    # the meta names the sub-question the label gave and lists no bind parameters: the SQL is final
    meta = json.loads(
        result_file.with_name(f"{result['query_id']}.meta.json").read_text(encoding="utf-8")
    )
    assert (meta["question"], meta["sub_question"], meta["bind_params"]) == ("", "各部门人数", [])
    assert (meta["sql"], meta["dialect"], meta["row_count"]) == (
        INLINED_DEPARTMENT_SQL,
        "sqlite",
        6,
    )


async def test_the_compiled_list_can_be_handed_over_as_it_is(tmp_path, db_path, statements):
    client = SemanticServiceClient(SEMANTIC_URL, transport=httpx.MockTransport(_unexpected))
    tools = _load()

    # what compile_metrics returns for one QueryRequest, unchanged
    entry = tools.StatementToRun.model_validate(
        {
            "question": QUESTION,
            "sql": INLINED_DEPARTMENT_SQL,
            "error": None,
            "bind_params": [6, 0],
            "column_lineage": {"cnt": ["staff.employees.id"]},
            "warnings": ["未声明粒度"],
        }
    )
    reply = await tools.execute.coroutine(_runtime(tmp_path, client), queries=[entry])

    (result,) = reply["results"]
    assert result["executed"] is True
    assert (result["sql"], result["issues"], result["columns"]) == (
        INLINED_DEPARTMENT_SQL,
        [],
        ["department", "cnt"],
    )
    assert statements == [INLINED_DEPARTMENT_SQL]


async def test_statements_that_cannot_run_are_reported_and_the_others_still_run(
    tmp_path, db_path, statements
):
    from ask_metrics.constants import MAX_SQL_LENGTH

    outputs = tmp_path / "outputs"
    client = SemanticServiceClient(SEMANTIC_URL, transport=httpx.MockTransport(_unexpected))
    tools = _load()

    reply = await tools.execute.coroutine(
        _runtime(tmp_path, client),
        queries=[
            tools.StatementToRun(sql=INLINED_DEPARTMENT_SQL),
            tools.StatementToRun(question="空白的", sql=" \n "),
            tools.StatementToRun(question="过长的", sql="SELECT 1" + " " * MAX_SQL_LENGTH),
            tools.StatementToRun(question="仍带占位符的", sql=DEPARTMENT_SQL),
            tools.StatementToRun(question="写入的", sql="DELETE FROM employees"),
            tools.StatementToRun(question="未编译的", sql=None),
            tools.StatementToRun(
                question="字符串里的问号", sql="SELECT '?' AS q FROM employees LIMIT 1"
            ),
        ],
    )

    assert reply["error"] is None
    first, *rest = reply["results"]
    assert first["executed"] is True and first["error"] is None
    assert [(result["question"], result["executed"], result["error"]) for result in rest] == [
        ("空白的", False, "SQL 不能为空"),
        ("过长的", False, f"SQL 超过 {MAX_SQL_LENGTH} 个字符"),
        (
            "仍带占位符的",
            False,
            "SQL 仍含有 ? 占位符，而执行时不传入绑定参数；请使用已写入绑定参数的 SQL",
        ),
        ("写入的", False, "只读检查未通过：SQL-001 Only one read-only SELECT is allowed."),
        ("未编译的", False, "SQL 不能为空"),
        ("字符串里的问号", True, None),
    ]
    assert [(result["columns"], result["row_count"]) for result in rest] == [
        (None, 0),
        (None, 0),
        (None, 0),
        (None, 0),
        (None, 0),
        (["q"], 1),
    ]
    # only the statements that passed every check reached the database, once each
    assert statements == [INLINED_DEPARTMENT_SQL, "SELECT '?' AS q FROM employees LIMIT 1"]
    assert _employee_count(tmp_path / "staff.sqlite") == 7
    written = sorted(path.name for path in (outputs / "ask-metrics").iterdir())
    assert written == sorted(
        f"{result['query_id']}.{suffix}"
        for result in (first, rest[-1])
        for suffix in ("csv", "meta.json")
    )


async def test_sql_that_cannot_be_checked_is_never_executed(tmp_path, statements, monkeypatch):
    import ask_metrics.executor as executor_module

    def broken_check(*args, **kwargs):
        raise RuntimeError("checker unavailable")

    monkeypatch.setattr(executor_module, "check_read_only_sql", broken_check)
    client = SemanticServiceClient(SEMANTIC_URL, transport=httpx.MockTransport(_unexpected))
    tools = _load()

    reply = await tools.execute.coroutine(
        _runtime(tmp_path, client), queries=[tools.StatementToRun(sql=INLINED_DEPARTMENT_SQL)]
    )

    (result,) = reply["results"]
    assert (result["executed"], result["error"]) == (False, "只读检查失败：checker unavailable")
    assert not statements and not (tmp_path / "outputs").exists()


async def test_an_execution_service_failure_is_reported_and_not_raised(tmp_path, monkeypatch):
    import ask_metrics.executor as executor_module

    def broken_service(config):
        raise RuntimeError("gateway unavailable")

    monkeypatch.setattr(executor_module, "build_service", broken_service)
    client = SemanticServiceClient(SEMANTIC_URL, transport=httpx.MockTransport(_unexpected))
    tools = _load()

    reply = await tools.execute.coroutine(
        _runtime(tmp_path, client), queries=[tools.StatementToRun(sql=INLINED_DEPARTMENT_SQL)]
    )

    assert reply == {
        "dialect": None,
        "results": [],
        "error": "ask-metrics tool failed: gateway unavailable",
        "source": "internal",
        "component": "ask-metrics",
    }


async def test_no_result_file_is_written_when_result_files_are_disabled(
    tmp_path, db_path, statements
):
    client = SemanticServiceClient(SEMANTIC_URL, transport=httpx.MockTransport(_unexpected))
    tools = _load()

    reply = await tools.execute.coroutine(
        _runtime(tmp_path, client, result_files=False),
        queries=[tools.StatementToRun(sql=INLINED_DEPARTMENT_SQL)],
    )

    (result,) = reply["results"]
    assert result["executed"] is True and result["row_count"] == 6
    assert "result_file" not in result and "query_id" not in result
    assert not (tmp_path / "outputs").exists()


# ------------------------------------------------------------------ configuration


async def test_every_tool_reports_a_missing_semantic_service(tmp_path):
    tools = _load()
    context = _runtime(tmp_path, None)

    replies = [
        await tools.understand.coroutine(context, question=QUESTION),
        await tools.compile.coroutine(context, queries=[tools.QueryToCompile(request=REQUEST)]),
        await tools.execute.coroutine(
            context, queries=[tools.StatementToRun(sql=INLINED_DEPARTMENT_SQL)]
        ),
    ]

    for reply in replies:
        assert (reply["error"], reply["source"], reply["component"]) == (
            NEEDS_SERVICE,
            "config",
            "ask-metrics",
        )


@pytest.mark.parametrize(
    "params,message",
    [
        ({"model": "primary"}, "unknown ask-metrics parameter(s) ['model']"),
        ({"database": "staff"}, "ask-metrics requires 'database'"),
        (
            {"database": {"dialect": "sqlite"}, "limit": 1.5},
            "limit must be -1 or a non-negative integer",
        ),
    ],
)
async def test_every_tool_reports_invalid_plugin_parameters(tmp_path, params, message):
    tools = _load()
    context = _runtime(tmp_path, SemanticServiceClient(SEMANTIC_URL), **params)

    replies = [
        await tools.understand.coroutine(context, question=QUESTION),
        await tools.compile.coroutine(context, queries=[tools.QueryToCompile(request=REQUEST)]),
        await tools.execute.coroutine(
            context, queries=[tools.StatementToRun(sql=INLINED_DEPARTMENT_SQL)]
        ),
    ]

    for reply in replies:
        assert reply["error"].startswith("ask-metrics 的插件参数无效：")
        assert message in reply["error"]
        assert (reply["source"], reply["component"]) == ("config", "ask-metrics")


async def test_the_tools_use_the_parameters_of_the_plugin_and_not_its_run_hooks(tmp_path):
    """The host hands a tool the plugin's whole section; ``run_hooks`` configures the sub-agent only."""
    client, _requests = _service({"compile": _compiled_response()})
    tools = _load()
    runtime = _runtime(tmp_path, client)
    section = runtime.context.get_plugin_config

    assert section("ask-metrics")["run_hooks"] == [
        {"event": "after_run", "module": "hooks.py", "attribute": "note"}
    ]
    reply = await tools.compile.coroutine(runtime, queries=[tools.QueryToCompile(request=REQUEST)])

    assert reply["error"] is None
    # the section is read afresh: nothing the tool dropped is gone for the next call
    assert "run_hooks" in section("ask-metrics")


# ----------------------------------------------------------------- the host pipeline


async def test_the_main_agent_runs_the_three_steps_through_the_host(tmp_path):
    db_path = _sqlite_fixture(tmp_path)
    config = tmp_path / "config.yaml"
    config.write_text(
        json.dumps(
            {
                "models": {
                    "primary": {
                        "name": "test-model",
                        "base_url": "https://example.invalid/v1",
                        "api_key": "test-secret",
                    }
                },
                "plugins": {
                    "enabled": ["ask-metrics"],
                },
            }
        )
    )
    runtime = prepare_plugin_runtime(
        LaunchOptions(cwd=tmp_path, config=config),
        plugin_params={"ask-metrics": _plugin_params(db_path)},
    )
    client, requests = _service(
        {
            "understand": httpx.Response(
                200,
                json={
                    "query": QUESTION,
                    "queries": [{"question": QUESTION, "note": "", "request": REQUEST}],
                    "missedQueries": [],
                },
            ),
            "compile": _compiled_response(),
        }
    )
    # what compile_metrics answers: the main agent hands the list over as it is
    compiled = {
        "question": QUESTION,
        "sql": INLINED_DEPARTMENT_SQL,
        "error": None,
        "bind_params": [6, 0],
        "column_lineage": {},
        "warnings": [],
    }
    model = ScriptedModel(
        responses=[
            call(TOOLS[0], {"question": QUESTION}),
            call(TOOLS[1], {"queries": [{"question": QUESTION, "note": "", "request": REQUEST}]}),
            call(TOOLS[2], {"queries": [compiled]}),
            AIMessage(content="按部门统计的员工人数已经给出。"),
        ]
    )

    async with create_agent(
        runtime,
        model=model,
        semantic_client=client,
    ) as agent:
        result = await agent.ainvoke({"messages": [HumanMessage(content=QUESTION)]})

    assert result["messages"][-1].content == "按部门统计的员工人数已经给出。"
    # the tools sit beside the sub-agent's task tool on the main agent
    assert set(TOOLS) | {"task"} <= set(model.tool_schemas[0])
    replies = [
        json.loads(message.content)
        for message in result["messages"]
        if isinstance(message, ToolMessage)
    ]
    assert [reply["error"] for reply in replies] == [None, None, None]
    assert replies[0]["queries"] == [{"question": QUESTION, "note": "", "request": REQUEST}]
    assert replies[1]["compiled"] == [compiled]
    (executed,) = replies[2]["results"]
    assert executed["executed"] is True and executed["row_count"] == 6
    result_file = Path(executed["result_file"])
    assert result_file.is_file()
    assert result_file.parent == runtime.paths.for_session("sdk").outputs / "ask-metrics"
    # the semantic layer was asked to understand once and to compile once; nothing was retrieved
    assert [request.url.path for request in requests] == [UNDERSTAND_PATH, COMPILE_PATH]


# --------------------------------------------------------------------------- helpers


def _load():
    """The three tools and their argument models, loaded the way the host loads them: one file each."""
    loader = PythonLoader()
    return SimpleNamespace(
        understand=loader.load(PLUGIN_ROOT, f"tools/{UNDERSTAND}.py:{UNDERSTAND}"),
        compile=loader.load(PLUGIN_ROOT, f"tools/{COMPILE}.py:{COMPILE}"),
        execute=loader.load(PLUGIN_ROOT, f"tools/{EXECUTE}.py:{EXECUTE}"),
        QueryToCompile=loader.load(PLUGIN_ROOT, f"tools/{COMPILE}.py:QueryToCompile"),
        StatementToRun=loader.load(PLUGIN_ROOT, f"tools/{EXECUTE}.py:StatementToRun"),
    )


def _runtime(tmp_path, client, **params):
    """A tool runtime whose context holds the plugin's section, Hooks included."""
    config = {
        **_plugin_params(tmp_path / "staff.sqlite"),
        "run_hooks": [{"event": "after_run", "module": "hooks.py", "attribute": "note"}],
        **params,
    }
    context = SimpleNamespace(
        get_plugin_config=lambda plugin_id: (
            deepcopy(config) if plugin_id == "ask-metrics" else None
        ),
        semantic_client=client,
        session=SimpleNamespace(outputs=tmp_path / "outputs"),
    )
    return SimpleNamespace(context=context)


def _service(responses):
    """A client of a semantic layer that answers each request by the last segment of its path.

    Returns ``(client, requests)``, the latter growing with every request the client sends.
    """
    requests = []

    def handler(request):
        requests.append(request)
        return responses[request.url.path.rpartition("/")[2]]

    return SemanticServiceClient(SEMANTIC_URL, transport=httpx.MockTransport(handler)), requests


def _missed(question, stage="INTENT", reason="no such metric"):
    return {"question": question, "stage": stage, "reason": reason}


def _compiled_response(sql=DEPARTMENT_SQL, bind=(6, 0), lineage=None, warnings=()):
    """A compile response: the SQL is parameterized, its values are returned separately."""
    return httpx.Response(
        200,
        json={
            "sql": sql,
            "bindParams": list(bind),
            "columnLineage": lineage or {},
            "warnings": list(warnings),
        },
    )
