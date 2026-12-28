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
"""Tests for the ask-metrics builtin plugin (compiled sub-agent).

Runs the full host pipeline without network: ``select_plugins`` +
``compile_extensions`` with plugin parameters, ``create_deep_agent`` with a
scripted parent model that delegates through the native ``task`` tool, then
assertions on the JSON reply the compiled graph returns. The retrieve endpoint
is an ``httpx.MockTransport`` and the business database a seeded SQLite file.
Parameter validation, bind-parameter inlining and the factory's Hook handling
are covered separately.
"""

import csv
import json
import re
import sqlite3
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import mcp
import pytest
from conftest import ScriptedModel, call
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from mcp.client import streamable_http
from plugin_fixtures import prepare_plugin_runtime

from dataagent import DataAgentError, SemanticServiceClient, check_read_only_sql
from dataagent.bootstrap import LaunchOptions, prepare_runtime
from dataagent.client import create_agent
from dataagent.config.settings import Settings
from dataagent.core.graph import create_deep_agent
from dataagent.extensions import compile_extensions, select_plugins
from dataagent.extensions.loading import PythonLoader
from dataagent.extensions.run_hooks import RunHook
from dataagent.extensions.subagents import SubagentServices

PROJECT = Path(__file__).resolve().parents[1]
BUILTIN_ROOT = PROJECT / "dataagent/plugins"
PLUGIN_ROOT = BUILTIN_ROOT / "ask-metrics"
EXAMPLE = PROJECT / "examples/ask-metrics.yaml"

# Direct ``ask_metrics`` imports in the unit tests below need the plugin root
# importable; the compiled-subagent pipeline needs no such global entry.
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

SEMANTIC_URL = "http://semantic.test"
RETRIEVE_PATH = "/api/semantic/v1/metrics/query/retrieve"
QUESTION = "每个部门的员工人数"
DEPARTMENT_SQL = (
    "SELECT department, COUNT(*) AS cnt FROM employees "
    "GROUP BY department ORDER BY cnt DESC, department LIMIT ? OFFSET ?"
)
# DEPARTMENT_SQL with its bind parameters (6, 0) written in
INLINED_DEPARTMENT_SQL = DEPARTMENT_SQL.replace("?", "6", 1).replace("?", "0")
DEPARTMENTS = [
    ["Engineering", 2],
    ["Finance", 1],
    ["HR", 1],
    ["Legal", 1],
    ["Marketing", 1],
    ["Sales", 1],
]
MCP_DATABASE = {"engine": "mcp", "dialect": "mysql", "path": "http://mcp.invalid/mcp"}
MCP_CONNECTION = {"engine": "mcp", "path": "http://mcp.invalid/mcp"}
NOT_A_REPLY = (
    "after_run must return an ask-metrics reply: boolean hit, "
    "and results entries with a boolean executed"
)

_connect = sqlite3.connect  # the ``statements`` fixture patches ``sqlite3.connect``


# --------------------------------------------------------------------------- hits


async def test_hit_executes_the_compiled_sql_and_reports_the_result(tmp_path, statements):
    payload, requests = await _run_task(tmp_path)

    assert payload["hit"] is True and payload["error"] is None
    assert (payload["question"], payload["dialect"]) == (QUESTION, "sqlite")
    (result,) = payload["results"]
    assert result["question"] == QUESTION
    # the placeholders were replaced by the bind parameters, in order
    assert result["sql"] == INLINED_DEPARTMENT_SQL
    assert result["columns"] == ["department", "cnt"]
    assert (result["row_count"], result["total_known"], result["truncated"]) == (6, True, False)
    assert result["executed"] is True and result["error"] is None and result["issues"] == []
    assert result["rows_preview"] == DEPARTMENTS[:5]
    assert "The result has 6 rows" in result["rows_note"]
    assert "rows_preview holds the first 5" in result["rows_note"]
    assert "result_file" not in result  # no session output directory → no snapshot

    # exactly one retrieve request, carrying the question and the dialect
    (request,) = requests
    assert request.method == "POST" and request.url.path == RETRIEVE_PATH
    assert request.headers["content-type"] == "application/json"
    assert json.loads(request.content) == {"query": QUESTION, "dialect": "SQLITE"}
    # and exactly one statement reached the business database
    assert statements == [INLINED_DEPARTMENT_SQL]


async def test_hit_runs_every_compiled_query_in_order_and_writes_one_file_each(
    tmp_path, statements
):
    outputs = tmp_path / "outputs"
    payload, _ = await _run_task(
        tmp_path,
        outputs_dir=outputs,
        respond=lambda _request: _ok(
            _compiled(question="各部门人数", sql=DEPARTMENT_SQL, bind=[2, 0]),
            _compiled(
                question="薪资合计",
                sql="SELECT SUM(salary) AS total FROM employees WHERE department = ?",
                bind=["Engineering"],
            ),
        ),
    )

    assert payload["hit"] is True
    first, second = payload["results"]
    assert (first["question"], second["question"]) == ("各部门人数", "薪资合计")
    assert first["rows_preview"] == [["Engineering", 2], ["Finance", 1]]
    assert second["sql"] == (
        "SELECT SUM(salary) AS total FROM employees WHERE department = 'Engineering'"
    )
    assert second["rows_preview"] == [[230.0]]
    statements.remove(DEPARTMENT_SQL.replace("?", "2", 1).replace("?", "0"))
    assert statements == [second["sql"]]  # in order, nothing else
    assert first["query_id"] != second["query_id"]
    directory = outputs / "ask-metrics"
    assert sorted(path.name for path in directory.iterdir()) == sorted(
        f"{result['query_id']}{suffix}"
        for result in (first, second)
        for suffix in (".csv", ".meta.json")
    )
    for result in (first, second):
        assert result["result_file"] == str(directory / f"{result['query_id']}.csv")
        assert "rows_note" not in result  # each preview holds its whole two-row result


async def test_hit_writes_the_session_result_file_and_its_meta(tmp_path):
    outputs = tmp_path / "outputs"
    payload, _ = await _run_task(tmp_path, outputs_dir=outputs)
    (result,) = payload["results"]
    # the preview is shorter than the result, so the reply says where the rest is
    assert result["rows_note"] == (
        "The result has 6 rows; rows_preview holds the first 5. "
        "All 6 fetched rows are in result_file (CSV). "
        "Read that file for the full data; do not dispatch the question again."
    )

    result_file = Path(result["result_file"])
    assert result_file == outputs / "ask-metrics" / f"{result['query_id']}.csv"
    with result_file.open(encoding="utf-8", newline="") as file:
        header, *rows = list(csv.reader(file))
    # every fetched row with raw values, not only the five-row preview
    assert header == ["department", "cnt"]
    assert rows == [[department, str(count)] for department, count in DEPARTMENTS]

    meta = json.loads(result_file.with_name(f"{result['query_id']}.meta.json").read_text("utf-8"))
    assert (meta["query_id"], meta["file"]) == (result["query_id"], result_file.name)
    assert (meta["question"], meta["sub_question"]) == (QUESTION, QUESTION)
    assert (meta["sql"], meta["bind_params"]) == (INLINED_DEPARTMENT_SQL, [6, 0])
    assert (meta["db_id"], meta["dialect"], meta["engine"]) == ("staff", "sqlite", "sqlite")
    assert (meta["row_count"], meta["total_known"], meta["truncated"]) == (6, True, False)
    assert "staff.sqlite" not in json.dumps(meta)  # no connection parameters


async def test_business_context_is_sent_stripped_with_the_question(tmp_path):
    payload, requests = await _run_task(
        tmp_path, params={"business_context": " 销量 = 已支付订单数 "}
    )

    assert payload["hit"] is True
    assert json.loads(requests[0].content) == {
        "query": QUESTION,
        "business_context": "销量 = 已支付订单数",
        "dialect": "SQLITE",
    }


async def test_a_blank_business_context_is_not_sent(tmp_path):
    payload, requests = await _run_task(tmp_path, params={"business_context": "   "})

    assert payload["hit"] is True
    assert json.loads(requests[0].content) == {"query": QUESTION, "dialect": "SQLITE"}


@pytest.mark.parametrize(
    "dialect, reported, service",
    [
        ("sqlite", "sqlite", "SQLITE"),
        ("MySQL", "mysql", "MYSQL"),
        ("pg", "postgres", "POSTGRESQL"),
        ("dws", "gaussdb", "GAUSSDB"),
    ],
)
async def test_the_request_names_the_dialect_of_the_configured_database(
    tmp_path, mcp_backend, dialect, reported, service
):
    mcp_backend.call_tool.return_value = _mcp_result({"columns": ["cnt"], "rows": [{"cnt": 7}]})
    payload, requests = await _run_task(
        tmp_path,
        params={"database": {**MCP_DATABASE, "dialect": dialect}},
        respond=lambda _request: _ok(
            _compiled(sql="SELECT COUNT(*) AS cnt FROM employees", bind=[])
        ),
    )

    assert payload["hit"] is True and payload["dialect"] == reported
    assert json.loads(requests[0].content)["dialect"] == service


# -------------------------------------------------------------------------- misses


async def test_nothing_compiled_is_a_miss_and_executes_nothing(tmp_path, statements):
    outputs = tmp_path / "outputs"
    payload, _ = await _run_task(
        tmp_path,
        outputs_dir=outputs,
        respond=lambda _request: _ok(missed=[_missed(stage="INTENT", reason="Schema 无对应指标")]),
    )

    assert payload == {
        "hit": False,
        "question": QUESTION,
        "compiled": [],
        "missed": [{"question": QUESTION, "stage": "INTENT", "reason": "Schema 无对应指标"}],
        "error": None,
    }
    assert not statements and not outputs.exists()


async def test_partial_compilation_is_a_miss_that_reports_both_halves(tmp_path, statements):
    outputs = tmp_path / "outputs"
    payload, _ = await _run_task(
        tmp_path,
        outputs_dir=outputs,
        respond=lambda _request: _ok(
            _compiled(question="各部门人数"),
            missed=[
                _missed(question="人均薪资", stage="COMPILE", reason="unknown metric: avg_salary")
            ],
        ),
    )

    assert payload == {
        "hit": False,
        "question": QUESTION,
        "compiled": ["各部门人数"],
        "missed": [
            {"question": "人均薪资", "stage": "COMPILE", "reason": "unknown metric: avg_salary"}
        ],
        "error": None,
    }
    # a miss never executes SQL, not even the part that was compiled
    assert not statements and not outputs.exists()


# ----------------------------------------------------------------- request failures


async def test_http_error_reports_the_status_and_the_service_error_code(tmp_path, statements):
    payload, _ = await _run_task(
        tmp_path,
        respond=lambda _request: httpx.Response(
            400, json={"errorCode": "METAVISOR-400-00-022", "errorMessage": "search failed"}
        ),
    )

    assert payload["hit"] is False and payload["question"] == QUESTION
    assert payload["error"] == "语义层指标检索失败：HTTP 400 METAVISOR-400-00-022：search failed"
    assert (payload["source"], payload["component"]) == ("tool", "semantic-service")
    assert payload["compiled"] == [] and payload["missed"] == []
    assert not statements


@pytest.mark.parametrize("status", [400, 401, 500, 503])
async def test_http_error_without_a_json_body_reports_the_status(tmp_path, status):
    payload, _ = await _run_task(
        tmp_path, respond=lambda _request: httpx.Response(status, text="<html>gateway</html>")
    )

    assert payload["hit"] is False
    assert payload["error"] == f"语义层指标检索失败：HTTP {status}"


async def test_an_upstream_error_message_is_redacted_before_it_reaches_the_model(tmp_path):
    payload, _ = await _run_task(
        tmp_path,
        respond=lambda _request: httpx.Response(
            500,
            json={
                "errorCode": "METAVISOR-500-00-001",
                "errorMessage": "login with password=hunter2 at http://user:pw@db.invalid/x failed",
            },
        ),
    )

    assert "password=***" in payload["error"] and "user:pw" not in payload["error"]
    assert "hunter2" not in json.dumps(payload)


async def test_timeout_and_connection_errors_are_reported(tmp_path):
    def timed_out(request):
        raise httpx.ReadTimeout("timed out", request=request)

    def refused(request):
        raise httpx.ConnectError("connection refused", request=request)

    payload, _ = await _run_task(tmp_path, respond=timed_out)
    assert payload["hit"] is False
    assert payload["error"] == "语义层指标检索超时：POST metrics/query/retrieve"
    assert (payload["source"], payload["component"]) == ("tool", "semantic-service")

    payload, _ = await _run_task(tmp_path, respond=refused)
    assert payload["hit"] is False
    assert "ConnectError" in payload["error"] and "connection refused" in payload["error"]


@pytest.mark.parametrize(
    "body, message",
    [
        ([{"sql": "SELECT 1"}], "响应必须是 JSON 对象"),
        (None, "响应必须是 JSON 对象"),
        ({}, "missedQueries 缺失，无法确认全部子问题都已编译"),
        (
            {"compiledQueries": [{"sql": "SELECT 1"}], "missedQueries": None},
            "missedQueries 缺失，无法确认全部子问题都已编译",
        ),
        ({"compiledQueries": "SELECT 1", "missedQueries": []}, "compiledQueries 必须是数组"),
        ({"compiledQueries": [], "missedQueries": {}}, "missedQueries 必须是数组"),
        ({"compiledQueries": ["SELECT 1"], "missedQueries": []}, "compiledQueries[0] 必须是对象"),
        (
            {"compiledQueries": [{"question": "q"}], "missedQueries": []},
            "compiledQueries[0].sql 必须是非空字符串",
        ),
        (
            {"compiledQueries": [{"sql": "  "}], "missedQueries": []},
            "compiledQueries[0].sql 必须是非空字符串",
        ),
        (
            {"compiledQueries": [{"sql": "SELECT ?", "bindParams": 5}], "missedQueries": []},
            "compiledQueries[0].bindParams 必须是数组",
        ),
        ({"compiledQueries": [], "missedQueries": ["q"]}, "missedQueries[0] 必须是对象"),
        # Nothing in either array says nothing about any sub-question: the reply
        # must still carry a reason for hit: false.
        (
            {"compiledQueries": [], "missedQueries": []},
            "compiledQueries 与 missedQueries 同时为空，语义层没有返回任何子问题",
        ),
        (
            {"missedQueries": []},
            "compiledQueries 与 missedQueries 同时为空，语义层没有返回任何子问题",
        ),
    ],
)
async def test_a_response_that_breaks_the_contract_executes_nothing(
    tmp_path, statements, body, message
):
    """Only the documented contract makes a hit: an explicit empty ``missedQueries``
    and at least one compiled sub-question. Anything else runs nothing and says why."""
    payload, _ = await _run_task(
        tmp_path,
        respond=lambda _request: httpx.Response(
            200,
            content=b"null" if body is None else json.dumps(body).encode(),
            headers={"content-type": "application/json"},
        ),
    )

    assert payload["hit"] is False
    assert payload["error"].startswith("语义层指标检索的响应不符合约定：")
    assert message in payload["error"]
    assert (payload["source"], payload["component"]) == ("tool", "semantic-service")
    assert payload["compiled"] == [] and payload["missed"] == []
    assert not statements


@pytest.mark.parametrize(
    "respond",
    [
        lambda request: httpx.Response(200, text="not json"),
        lambda request: httpx.Response(
            200, text="42", headers={"content-type": "application/json"}
        ),
        lambda request: httpx.Response(
            200, text="{broken", headers={"content-type": "application/json"}
        ),
    ],
)
async def test_a_response_that_is_not_a_json_object_is_a_request_failure(tmp_path, respond):
    payload, _ = await _run_task(tmp_path, respond=respond)

    assert payload["hit"] is False and payload["error"].startswith("语义服务响应")
    assert (payload["source"], payload["component"]) == ("tool", "semantic-service")
    assert payload["compiled"] == [] and payload["missed"] == []


# -------------------------------------------------------------------- bind inlining

DIALECTS = ["sqlite", "mysql", "postgres", "gaussdb", "clickhouse", "trino", "starrocks"]
SQLGLOT = {"gaussdb": "postgres"}  # SQLGlot 28.1.0 has no GaussDB dialect
TRICKY = "it's a\\path?/*x*/"


@pytest.mark.parametrize("dialect", DIALECTS)
def test_every_dialect_escapes_a_string_parameter_and_stays_one_literal(dialect):
    from ask_metrics.bind import inline_bind_params

    sql = "SELECT ? AS v FROM t WHERE name = ? AND note <> ? -- trailing ?\n AND code = '?'"
    inlined = inline_bind_params(sql, [1, TRICKY, "x"], dialect=SQLGLOT.get(dialect, dialect))

    # SQLGlot's dialects escape a quote by doubling it; MySQL, ClickHouse and
    # StarRocks also escape the backslash.
    escaped = TRICKY.replace("'", "''")
    if dialect in {"mysql", "clickhouse", "starrocks"}:
        escaped = escaped.replace("\\", "\\\\")
    assert inlined == (
        f"SELECT 1 AS v FROM t WHERE name = '{escaped}' AND note <> 'x' -- trailing ?\n"
        " AND code = '?'"
    )
    # a `?` inside a string or a comment is not a placeholder: the statement
    # tokenizes like the original, with one literal in place of each placeholder
    kinds = _token_types(sql, dialect)
    assert kinds.count("PLACEHOLDER") == 3
    replacements = iter(["NUMBER", "STRING", "STRING"])
    assert _token_types(inlined, dialect) == [
        next(replacements) if kind == "PLACEHOLDER" else kind for kind in kinds
    ]
    assert check_read_only_sql(inlined, dialect=SQLGLOT.get(dialect, dialect)).violations == []


@pytest.mark.parametrize("dialect", DIALECTS)
def test_numbers_and_booleans_render_the_same_in_every_dialect(dialect):
    from ask_metrics.bind import inline_bind_params

    sqlglot_dialect = SQLGLOT.get(dialect, dialect)
    inlined = inline_bind_params(
        "SELECT ? AS a, ? AS b, ? AS c, ? AS d, ? AS e, ? AS f, ? AS g FROM t",
        [7, -5, 1000.0, 1e-05, True, False, 12345678901234567890],
        dialect=sqlglot_dialect,
    )
    assert inlined == (
        "SELECT 7 AS a, (-5) AS b, 1000.0 AS c, 1e-05 AS d, TRUE AS e, FALSE AS f, "
        "12345678901234567890 AS g FROM t"
    )
    assert check_read_only_sql(inlined, dialect=sqlglot_dialect).violations == []


def test_inlined_sql_returns_what_parameter_binding_returns_on_sqlite():
    from ask_metrics.bind import inline_bind_params

    sql = "SELECT name FROM employees WHERE name = ? AND salary > ?"
    inlined = inline_bind_params(sql, [TRICKY, 1.5], dialect="sqlite")
    with sqlite3.connect(":memory:") as conn:
        conn.executescript(
            "CREATE TABLE employees (name TEXT, salary REAL);"
            f"INSERT INTO employees VALUES ('{TRICKY.replace(chr(39), chr(39) * 2)}', 100.0), ('x', 100.0);"
        )
        bound = conn.execute(sql, [TRICKY, 1.5]).fetchall()
        literal = conn.execute(inlined).fetchall()

    assert literal == bound == [(TRICKY,)]


@pytest.mark.parametrize(
    "bind, message",
    [
        ([1], "SQL 中有 2 个 ? 占位符，语义层返回了 1 个绑定参数"),
        ([1, 2, 3], "SQL 中有 2 个 ? 占位符，语义层返回了 3 个绑定参数"),
        ([1, None], "NoneType"),
        ([1, ["a"]], "list"),
        ([1, {"a": 1}], "dict"),
        ([1, float("inf")], "不是有限数值"),
        ([1, float("nan")], "不是有限数值"),
    ],
)
def test_parameters_that_cannot_be_written_are_rejected(bind, message):
    from ask_metrics.bind import BindError, inline_bind_params

    with pytest.raises(BindError, match=re.escape(message)):
        inline_bind_params("SELECT ? AS a, ? AS b FROM t", bind, dialect="sqlite")


def test_sql_that_cannot_be_tokenized_is_rejected():
    from ask_metrics.bind import BindError, inline_bind_params

    with pytest.raises(BindError, match="分词失败"):
        inline_bind_params("SELECT ? FROM 'unterminated", [1], dialect="sqlite")


def test_a_literal_that_changes_the_statement_structure_is_rejected(monkeypatch):
    """Only the final check catches a literal that swallows the tokens after it."""
    import ask_metrics.bind as bind_module

    monkeypatch.setattr(bind_module, "render_literal", lambda value, dialect: "'a' --")
    with pytest.raises(bind_module.BindError, match="结构发生了变化"):
        bind_module.inline_bind_params("SELECT ?, 1 FROM t", ["a"], dialect="sqlite")


def test_a_value_that_does_not_escape_as_one_literal_is_rejected(monkeypatch):
    import ask_metrics.bind as bind_module

    monkeypatch.setattr(bind_module, "render_literal", lambda value, dialect: f"'{value}'")
    with pytest.raises(bind_module.BindError, match="单个 SQL 字面量"):
        bind_module.inline_bind_params(
            "SELECT * FROM t WHERE name = ?", ["x' OR '1'='1"], dialect="sqlite"
        )


async def test_a_sub_question_whose_parameters_do_not_fit_its_sql_does_not_run(
    tmp_path, statements
):
    payload, _ = await _run_task(
        tmp_path,
        respond=lambda _request: _ok(
            _compiled(question="参数数量不符", bind=[6]),
            _compiled(question="参数类型不支持", bind=[6, {"offset": 0}]),
            _compiled(
                question="占位符多", sql="SELECT name FROM employees WHERE department = ?", bind=[]
            ),
        ),
    )

    assert payload["hit"] is True
    first, second, third = payload["results"]
    assert [result["executed"] for result in (first, second, third)] == [False, False, False]
    assert "2 个 ? 占位符" in first["error"] and "1 个绑定参数" in first["error"]
    assert "dict" in second["error"]
    assert "1 个 ? 占位符" in third["error"] and "0 个绑定参数" in third["error"]
    # the failed statement is reported with the semantic layer's SQL, unexecuted
    assert first["sql"] == DEPARTMENT_SQL and "bind_params" not in first
    assert not statements


# ------------------------------------------------------------------ read-only check


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM employees",
        "UPDATE employees SET salary = 0",
        "DROP TABLE employees",
        "SELECT 1; DELETE FROM employees",
    ],
)
async def test_a_write_statement_from_the_semantic_layer_is_never_executed(
    tmp_path, statements, sql
):
    outputs = tmp_path / "outputs"
    payload, _ = await _run_task(
        tmp_path, outputs_dir=outputs, respond=lambda _request: _ok(_compiled(sql=sql, bind=[]))
    )

    (result,) = payload["results"]
    assert payload["hit"] is True  # the semantic layer compiled the question
    assert result["executed"] is False
    assert result["error"] == "只读检查未通过：SQL-001 Only one read-only SELECT is allowed."
    assert not statements
    assert not outputs.exists()  # a statement that did not run writes no file
    assert _employee_count(tmp_path / "staff.sqlite") == 7


async def test_sql_that_cannot_be_checked_is_never_executed(tmp_path, statements, monkeypatch):
    import ask_metrics.executor as executor_module

    def broken_check(*args, **kwargs):
        raise RuntimeError("checker unavailable")

    monkeypatch.setattr(executor_module, "check_read_only_sql", broken_check)
    payload, _ = await _run_task(tmp_path)

    (result,) = payload["results"]
    assert result["executed"] is False
    assert result["error"] == "只读检查失败：checker unavailable"
    assert not statements


# ------------------------------------------------------------------------ execution


async def test_a_failing_statement_is_reported_and_the_others_still_run(tmp_path, statements):
    outputs = tmp_path / "outputs"
    failing = "SELECT missing_column FROM employees"
    payload, _ = await _run_task(
        tmp_path,
        outputs_dir=outputs,
        respond=lambda _request: _ok(
            _compiled(question="报错的一条", sql=failing, bind=[]),
            _compiled(question="正常的一条"),
        ),
    )

    first, second = payload["results"]
    assert payload["hit"] is True
    assert first["executed"] is False and first["error"] == "no such column: missing_column"
    assert (first["columns"], first["rows_preview"], first["row_count"]) == (None, [], 0)
    assert "result_file" not in first and "rows_note" not in first
    assert second["executed"] is True and second["row_count"] == 6
    # the database rejected the first statement before it ran; the second still did
    assert statements == [INLINED_DEPARTMENT_SQL]
    assert sorted(path.name for path in (outputs / "ask-metrics").iterdir()) == [
        f"{second['query_id']}.csv",
        f"{second['query_id']}.meta.json",
    ]


async def test_truncation_is_reported_with_a_rows_note(tmp_path):
    payload, _ = await _run_task(
        tmp_path,
        params={"limit": 3, "preview_limit": 2},
        respond=lambda _request: _ok(
            _compiled(sql="SELECT name FROM employees ORDER BY name", bind=[])
        ),
    )
    (result,) = payload["results"]

    # the engine fetched at most limit+1 rows; one extra row flags truncation
    assert (result["row_count"], result["truncated"], result["total_known"]) == (3, True, False)
    assert [row[0] for row in result["rows_preview"]] == ["Alice", "Bob"]
    assert result["rows_note"] == (
        "The result exceeds the fetch limit; fetched only 3 rows; rows_preview holds the first 2. "
        "Dispatching the same question again returns no more rows. "
        "For the full data, narrow the scope or aggregate."
    )


async def test_a_fetch_under_the_limit_knows_it_is_complete(tmp_path):
    payload, _ = await _run_task(tmp_path, params={"limit": 7})

    (result,) = payload["results"]
    assert (result["row_count"], result["total_known"], result["truncated"]) == (6, True, False)


@pytest.mark.parametrize(
    "params",
    [{"preview_limit": 6}, {"preview_limit": -1}, {"limit": -1, "preview_limit": -1}],
)
async def test_a_preview_holding_the_whole_result_has_no_rows_note(tmp_path, params):
    payload, _ = await _run_task(tmp_path, params=params)

    (result,) = payload["results"]
    assert len(result["rows_preview"]) == result["row_count"] == 6
    assert "rows_note" not in result


async def test_no_preview_rows_still_explains_where_the_rows_are(tmp_path):
    outputs = tmp_path / "outputs"
    payload, _ = await _run_task(tmp_path, params={"preview_limit": 0}, outputs_dir=outputs)
    (result,) = payload["results"]

    assert result["rows_preview"] == [] and result["row_count"] == 6
    assert result["rows_note"] == (
        "The result has 6 rows; rows_preview is empty. All 6 fetched rows are in result_file (CSV). "
        "Read that file for the full data; do not dispatch the question again."
    )


async def test_long_cells_are_shortened_in_the_preview_only(tmp_path):
    long_name = "很长的名字" * 200  # 1000 characters
    outputs = tmp_path / "outputs"
    payload, _ = await _run_task(
        tmp_path,
        outputs_dir=outputs,
        respond=lambda _request: _ok(
            _compiled(sql="SELECT ? AS v UNION ALL SELECT ? AS v", bind=[long_name, "short"])
        ),
    )
    (result,) = payload["results"]

    assert result["rows_preview"] == [[long_name[:500] + "..."], ["short"]]
    with Path(result["result_file"]).open(encoding="utf-8", newline="") as file:
        assert list(csv.reader(file)) == [["v"], [long_name], ["short"]]


# -------------------------------------------------------------------- result files


async def test_result_files_can_be_disabled(tmp_path):
    outputs = tmp_path / "outputs"
    payload, _ = await _run_task(tmp_path, params={"result_files": False}, outputs_dir=outputs)
    (result,) = payload["results"]

    assert payload["hit"] is True and result["executed"] is True
    assert "result_file" not in result and "query_id" not in result
    assert not outputs.exists()


async def test_a_result_file_write_failure_is_reported_with_the_rows(tmp_path):
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    (outputs / "ask-metrics").write_text("not a directory", encoding="utf-8")
    payload, _ = await _run_task(tmp_path, outputs_dir=outputs)
    (result,) = payload["results"]

    assert result["executed"] is True and result["error"] is None
    assert result["result_file_error"].startswith("结果文件写入失败")
    assert "result_file" not in result and "query_id" not in result
    assert "Dispatching the same question again returns no more rows." in result["rows_note"]


# ------------------------------------------------------------------------ services


async def test_a_missing_semantic_service_is_a_configuration_error(tmp_path):
    db_path = _sqlite_fixture(tmp_path)

    with pytest.raises(DataAgentError) as error:
        _compile(_plugin_params(db_path), semantic_client=None)
    assert (error.value.source, error.value.component) == ("config", "ask-metrics")
    assert "semantic" in error.value.fact


def test_a_missing_engine_driver_is_reported_at_build_time(monkeypatch):
    monkeypatch.setitem(sys.modules, "pymysql", None)
    params = {
        "database": {
            "db_id": "staff",
            "dialect": "mysql",
            "host": "db.invalid",
            "port": 3306,
            "user": "u",
            "password": "p",
            "database": "staff",
        }
    }

    with pytest.raises(DataAgentError) as error:
        _compile(params, semantic_client=SemanticServiceClient(SEMANTIC_URL))
    assert (error.value.source, error.value.component) == ("config", "ask-metrics")
    assert "pymysql" in error.value.fact and "请在运行环境安装" in error.value.fact


@pytest.mark.parametrize(
    "messages",
    [
        [],
        [AIMessage(content="hi")],
        [HumanMessage(content="   ")],
        [HumanMessage(content=[{"type": "text", "text": ""}])],
    ],
)
async def test_a_task_without_a_question_reports_an_error_and_calls_nothing(tmp_path, messages):
    db_path = _sqlite_fixture(tmp_path)
    built = _build(
        _plugin_params(db_path),
        SemanticServiceClient(SEMANTIC_URL, transport=httpx.MockTransport(_unexpected)),
    )

    result = await built["runnable"].ainvoke({"messages": messages})

    payload = json.loads(result["messages"][-1].content)
    assert payload["hit"] is False and payload["question"] is None
    assert "没有用户消息" in payload["error"]
    assert (payload["source"], payload["component"]) == ("config", "ask-metrics")
    assert set(result) == {"messages"}  # no workflow channel leaks into the parent state


async def test_the_last_human_message_is_the_question(tmp_path):
    db_path = _sqlite_fixture(tmp_path)
    built = _build(
        _plugin_params(db_path),
        SemanticServiceClient(
            SEMANTIC_URL, transport=httpx.MockTransport(lambda request: _ok(_compiled()))
        ),
    )

    result = await built["runnable"].ainvoke(
        {
            "messages": [
                HumanMessage(content="旧的问题"),
                AIMessage(content="ok"),
                HumanMessage(content=[{"type": "text", "text": " 各部门人数 "}]),
            ]
        }
    )

    payload = json.loads(result["messages"][-1].content)
    assert payload["hit"] is True and payload["question"] == "各部门人数"


async def test_the_task_runs_without_plain_plugin_module_names(tmp_path):
    """The loader drops plain ``ask_metrics`` names after assembly; nothing may import lazily."""
    # Reproduce the server's import environment: no plugin root on sys.path
    # and no plain-name ask_metrics modules left in sys.modules.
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
        payload, _ = await _run_task(tmp_path, outputs_dir=tmp_path / "outputs")
    finally:
        sys.path[:] = saved_path
        sys.modules.update(saved_modules)

    (result,) = payload["results"]
    assert payload["hit"] is True and result["executed"] is True
    assert Path(result["result_file"]).is_file()


# ---------------------------------------------------------------------------- MCP


@pytest.fixture
def mcp_backend(monkeypatch):
    session, transport = AsyncMock(), AsyncMock()
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: AsyncMock())
    session.__aenter__.return_value = session
    transport.__aenter__.return_value = (None, None, None)
    session.list_tools.return_value = mcp.types.ListToolsResult(
        tools=[mcp.types.Tool(name="dme_read_query", inputSchema={})]
    )
    monkeypatch.setattr(mcp, "ClientSession", lambda *args, **kwargs: session)
    monkeypatch.setattr(streamable_http, "streamable_http_client", lambda *a, **kw: transport)
    return session


def _mcp_result(payload):
    return mcp.types.CallToolResult(content=[], structuredContent=payload)


async def test_the_mcp_engine_receives_the_inlined_sql(tmp_path, mcp_backend):
    mcp_backend.call_tool.return_value = _mcp_result({"columns": ["cnt"], "rows": [{"cnt": 7}]})
    payload, _ = await _run_task(
        tmp_path,
        params={"database": MCP_DATABASE},
        respond=lambda _request: _ok(
            _compiled(
                sql="SELECT COUNT(*) AS cnt FROM employees WHERE department <> ?", bind=["O'Reilly"]
            )
        ),
    )

    (result,) = payload["results"]
    assert payload["hit"] is True and payload["dialect"] == "mysql"
    assert result["rows_preview"] == [[7]] and result["error"] is None
    queries = [tool_call.args[1]["query"] for tool_call in mcp_backend.call_tool.await_args_list]
    assert queries == ["SELECT COUNT(*) AS cnt FROM employees WHERE department <> 'O''Reilly'"]


async def test_an_mcp_query_error_is_reported_for_its_own_statement(tmp_path, mcp_backend):
    mcp_backend.call_tool.return_value = _mcp_result({"success": False, "error": "SQL rejected"})
    payload, _ = await _run_task(
        tmp_path,
        params={"database": MCP_DATABASE},
        respond=lambda _request: _ok(
            _compiled(sql="SELECT 1", bind=[]),
            _compiled(question="第二条", sql="SELECT 2", bind=[]),
        ),
    )

    first, second = payload["results"]
    assert payload["hit"] is True
    assert first["executed"] is False and first["error"] == "SQL rejected"
    assert second["executed"] is False and second["error"] == "SQL rejected"
    assert mcp_backend.call_tool.await_count == 2  # the second statement still ran


@pytest.mark.parametrize("stage", ["session", "result"])
async def test_an_mcp_infrastructure_failure_fails_the_whole_task(tmp_path, mcp_backend, stage):
    outputs = tmp_path / "outputs"
    if stage == "session":
        mcp_backend.call_tool.side_effect = mcp.shared.exceptions.McpError(
            mcp.types.ErrorData(code=32600, message="Session terminated")
        )
        expected = "Session terminated"
    else:
        mcp_backend.call_tool.return_value = _mcp_result({"columns": ["n"], "rows": [{"N": 1}]})
        expected = "MCP SQL row missing column: 'n'"
    payload, _ = await _run_task(
        tmp_path,
        params={"database": MCP_DATABASE},
        outputs_dir=outputs,
        respond=lambda _request: _ok(
            _compiled(sql="SELECT 1", bind=[]),
            _compiled(question="第二条", sql="SELECT 2", bind=[]),
        ),
    )

    assert payload["hit"] is False and "results" not in payload
    assert expected in payload["error"]
    assert (payload["source"], payload["component"]) == ("tool", "ask-metrics")
    assert not outputs.exists()
    assert mcp_backend.call_tool.await_count == 1  # nothing ran after the failure


def test_an_invalid_connection_configuration_is_reported_when_the_agent_is_built(tmp_path):
    """The engine's own check runs at build time, before any task or request."""
    with pytest.raises(DataAgentError) as error:
        _compile(
            {"database": {"dialect": "sqlite"}}, semantic_client=SemanticServiceClient(SEMANTIC_URL)
        )
    assert (error.value.source, error.value.component) == ("config", "ask-metrics")
    assert "ask-metrics 的 database 连接参数无效" in error.value.fact
    assert "path" in error.value.fact

    with pytest.raises(DataAgentError) as error:
        _compile(
            {"database": {"dialect": "mysql", "host": "db.invalid"}},
            semantic_client=SemanticServiceClient(SEMANTIC_URL),
        )
    assert (error.value.source, error.value.component) == ("config", "ask-metrics")
    assert "ask-metrics 的 database 连接参数无效" in error.value.fact


def test_an_mcp_service_setup_failure_keeps_the_tool_source(tmp_path, monkeypatch):
    """``MCPInfrastructureError`` is a failure of the tool, not of the configuration."""
    import ask_metrics.executor as executor_module

    from dataagent import MCPInfrastructureError

    def unavailable(engine, config):
        raise MCPInfrastructureError("MCP SQL read tool not found: dme_read_query")

    monkeypatch.setattr(executor_module, "build_sql_service", unavailable)
    with pytest.raises(DataAgentError) as error:
        _compile({"database": MCP_DATABASE}, semantic_client=SemanticServiceClient(SEMANTIC_URL))
    assert (error.value.source, error.value.component) == ("tool", "ask-metrics")
    assert "MCP SQL read tool not found" in error.value.fact


# ------------------------------------------------------------------------ loading


async def test_compiled_entry_runs_ask_metrics_and_writes_the_session_file(tmp_path):
    requests = []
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
                "dataagent": {"entry": "ask-metrics"},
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
    transport = httpx.MockTransport(
        lambda request: _ok(_compiled()) if requests.append(request) is None else None
    )
    async with create_agent(
        runtime,
        model=ScriptedModel(responses=[]),
        semantic_client=SemanticServiceClient(SEMANTIC_URL, transport=transport),
    ) as agent:
        # The entry graph is the sub-agent alone: the model is never asked.
        result = await agent.ainvoke({"messages": [HumanMessage(content=QUESTION)]})

    payload = json.loads(result["messages"][-1].content)
    assert payload["hit"] is True and payload["error"] is None
    assert [json.loads(request.content)["query"] for request in requests] == [QUESTION]
    result_file = Path(payload["results"][0]["result_file"])
    assert result_file.is_file()
    assert result_file.parent == runtime.paths.for_session("sdk").outputs / "ask-metrics"


async def test_ask_metrics_and_nl2sql_can_be_enabled_together(tmp_path):
    db_path = _sqlite_fixture(tmp_path)
    extensions = _compile(
        {"plugins": {"enabled": ["ask-metrics", "nl2sql"]}},
        config={
            "ask-metrics": _plugin_params(db_path),
            "nl2sql": {"model": "primary", "database": {"dialect": "sqlite"}},
        },
        model_resolver=lambda alias: ScriptedModel(responses=[]),
        semantic_client=SemanticServiceClient(
            SEMANTIC_URL, transport=httpx.MockTransport(_unexpected)
        ),
    )

    assert sorted(child["name"] for child in extensions["subagents"]) == ["ask-metrics", "nl2sql"]
    # ask-metrics states its own rule; the nl2sql rule yields to it without naming it
    prompt = extensions["system_prompt"]
    assert "For such a question, call `ask-metrics` first" in prompt
    assert (
        "only way to query the configured database**, unless another enabled plugin "
        "provides its own subagent" in prompt
    )


# ------------------------------------------------------------------------ hooks


async def _run_with_hooks(params, hooks, *, respond=None, question=QUESTION):
    """Run one task through the factory with the given Hooks; return (reply payload, requests)."""
    requests = []
    handler = respond or (lambda _request: _ok(_compiled()))
    transport = httpx.MockTransport(lambda request: (requests.append(request), handler(request))[1])
    with SemanticServiceClient(SEMANTIC_URL, transport=transport) as client:
        services = SubagentServices(
            get_model=_no_model, semantic_client=client, run_hooks=tuple(hooks)
        )
        built = _factory()(params, services)
        result = await built["runnable"].ainvoke({"messages": [HumanMessage(content=question)]})
    return json.loads(result["messages"][0].content), requests


def _hook(event, handler):
    return RunHook(event, handler, params={}, context=None)


async def test_before_run_can_replace_the_question_and_the_business_context(tmp_path):
    db_path = _sqlite_fixture(tmp_path)
    seen = []

    def replace(inputs, runtime, *, params):
        seen.append(inputs)
        return {"question": "各部门薪资合计", "business_context": "薪资 = salary"}

    payload, requests = await _run_with_hooks(
        {**_plugin_params(db_path), "business_context": "原始上下文"},
        [_hook("before_run", replace)],
        respond=lambda _request: _ok(
            _compiled(
                question="各部门薪资合计", sql="SELECT SUM(salary) AS total FROM employees", bind=[]
            )
        ),
    )

    assert seen == [{"question": QUESTION, "business_context": "原始上下文"}]
    assert json.loads(requests[0].content) == {
        "query": "各部门薪资合计",
        "business_context": "薪资 = salary",
        "dialect": "SQLITE",
    }
    assert (payload["question"], payload["results"][0]["rows_preview"]) == (
        "各部门薪资合计",
        [[668.0]],
    )


async def test_an_async_before_run_hook_sees_the_runtime_context(tmp_path):
    db_path = _sqlite_fixture(tmp_path)
    calls = []

    async def replace(inputs, runtime, *, params):
        calls.append(runtime.context)
        return {"question": "各部门人数"}

    payload, requests = await _run_with_hooks(
        _plugin_params(db_path), [_hook("before_run", replace)], question="各区域人数"
    )

    assert calls == [None]  # the test bound no context
    assert json.loads(requests[0].content)["query"] == "各部门人数"
    assert payload["hit"] is True


async def test_before_run_hooks_run_in_order_and_may_leave_the_inputs_alone(tmp_path):
    db_path = _sqlite_fixture(tmp_path)
    order = []

    def first(inputs, runtime, *, params):
        order.append("first")
        return {"question": f"{inputs['question']}（第一跳）"}

    def second(inputs, runtime, *, params):
        order.append("second")
        return None  # keep what the earlier Hooks left

    payload, requests = await _run_with_hooks(
        _plugin_params(db_path), [_hook("before_run", first), _hook("before_run", second)]
    )

    assert order == ["first", "second"]
    assert json.loads(requests[0].content)["query"] == f"{QUESTION}（第一跳）"
    assert payload["question"] == f"{QUESTION}（第一跳）"


@pytest.mark.parametrize(
    "replacement, message",
    [
        ({"question": ""}, "must keep a non-empty question"),
        ({"question": 7}, "must keep a non-empty question"),
        ({"business_context": 7}, "business_context must be a string or None"),
        (
            {"schema": "CREATE TABLE t (id INT)"},
            "Unsupported ask-metrics before_run fields: ['schema']",
        ),
    ],
)
async def test_before_run_must_leave_a_valid_question_and_context(
    tmp_path, db_path, replacement, message
):
    payload, requests = await _run_with_hooks(
        _plugin_params(db_path),
        [_hook("before_run", lambda inputs, runtime, *, params: replacement)],
    )

    assert payload["hit"] is False and message in payload["error"]
    assert payload["question"] == QUESTION
    assert (payload["source"], payload["component"]) == ("internal", "ask-metrics")
    assert not requests  # an invalid task never reaches the semantic service


async def test_after_run_can_rewrite_a_hit_reply(tmp_path):
    db_path = _sqlite_fixture(tmp_path)

    def annotate(reply, runtime, *, params):
        return {
            **reply,
            "results": [{**result, "note": "computed by a Hook"} for result in reply["results"]],
            "annotated": True,
        }

    payload, _ = await _run_with_hooks(_plugin_params(db_path), [_hook("after_run", annotate)])

    assert payload["annotated"] is True
    assert payload["results"][0]["note"] == "computed by a Hook"
    assert payload["results"][0]["sql"] == INLINED_DEPARTMENT_SQL


async def test_after_run_hooks_run_in_reverse_order(tmp_path):
    db_path = _sqlite_fixture(tmp_path)
    order = []

    def first(reply, runtime, *, params):
        order.append("first")
        return {**reply, "trace": [*reply.get("trace", []), "first"]}

    def second(reply, runtime, *, params):
        order.append("second")
        return {**reply, "trace": [*reply.get("trace", []), "second"]}

    payload, _ = await _run_with_hooks(
        _plugin_params(db_path), [_hook("after_run", first), _hook("after_run", second)]
    )

    assert order == ["second", "first"]
    assert payload["trace"] == ["second", "first"]


async def test_after_run_cannot_turn_a_miss_into_a_hit(tmp_path):
    db_path = _sqlite_fixture(tmp_path)

    def promote(reply, runtime, *, params):
        return {
            "hit": True,
            "question": reply["question"],
            "dialect": "sqlite",
            "results": [{"executed": True, "sql": "SELECT 1", "error": None}],
            "error": None,
        }

    payload, _ = await _run_with_hooks(
        _plugin_params(db_path),
        [_hook("after_run", promote)],
        respond=lambda _request: _ok(missed=[_missed()]),
    )

    assert payload["hit"] is False
    assert (
        payload["error"]
        == "ask-metrics task failed: after_run cannot replace a failed ask-metrics reply with success"
    )
    assert (payload["source"], payload["component"]) == ("internal", "ask-metrics")


async def test_after_run_cannot_hide_a_failed_request(tmp_path):
    db_path = _sqlite_fixture(tmp_path)

    def promote(reply, runtime, *, params):
        return {"hit": True, "question": reply["question"], "results": [], "error": None}

    payload, _ = await _run_with_hooks(
        _plugin_params(db_path),
        [_hook("after_run", promote)],
        respond=lambda _request: httpx.Response(
            500, json={"errorCode": "METAVISOR-500-00-001", "errorMessage": "down"}
        ),
    )

    assert payload["hit"] is False
    # the host's RunHook refuses it before the plugin sees the replacement
    assert (
        payload["error"]
        == "ask-metrics task failed: after_run cannot replace a failed workflow result with success"
    )


@pytest.mark.parametrize(
    "replacement, message",
    [
        (
            lambda reply: {**reply, "results": reply["results"][:1]},
            "after_run cannot replace a failed ask-metrics reply with success",
        ),
        (
            lambda reply: {**reply, "results": []},
            "after_run cannot replace a failed ask-metrics reply with success",
        ),
        (
            lambda reply: {**reply, "hit": "yes"},
            NOT_A_REPLY,
        ),
        (
            lambda reply: {key: value for key, value in reply.items() if key != "results"},
            "after_run cannot replace a failed ask-metrics reply with success",
        ),
        (
            lambda reply: {**reply, "results": [{"sql": "SELECT 1"}]},
            "after_run cannot replace a failed ask-metrics reply with success",
        ),
    ],
)
async def test_after_run_must_keep_a_reply_that_reports_every_outcome(
    tmp_path, db_path, replacement, message
):
    payload, _ = await _run_with_hooks(
        _plugin_params(db_path),
        [_hook("after_run", lambda reply, runtime, *, params: replacement(reply))],
        respond=lambda _request: _ok(
            _compiled(),
            _compiled(question="报错的一条", sql="SELECT missing FROM employees", bind=[]),
        ),
    )

    assert payload["hit"] is False
    assert payload["error"] == f"ask-metrics task failed: {message}"
    assert (payload["source"], payload["component"]) == ("internal", "ask-metrics")


class _BareHook:
    """A Hook that hands its handler the reply itself: no copy, no type check.

    The host's ``RunHook`` copies the value it is given and refuses a return
    value that is not a mapping. The plugin's own checks must hold without that.
    """

    event = "after_run"

    def __init__(self, handler):
        self._handler = handler

    async def ainvoke(self, value):
        return self._handler(value, None, params={})


@pytest.mark.parametrize(
    "respond, edit",
    [
        # a miss promoted to a hit
        (
            lambda _request: _ok(missed=[_missed()]),
            lambda reply: reply.update(hit=True),
        ),
        # a sub-question that did not run, reported as executed
        (
            lambda _request: _ok(
                _compiled(),
                _compiled(question="报错的一条", sql="SELECT missing FROM employees", bind=[]),
            ),
            lambda reply: [result.update(executed=True, error=None) for result in reply["results"]],
        ),
    ],
)
async def test_after_run_is_compared_with_the_reply_before_the_hook_ran(
    tmp_path, db_path, respond, edit
):
    """A Hook that edits the reply in place is refused like one that returns a new reply."""
    payload, _ = await _run_with_hooks(
        _plugin_params(db_path),
        [_BareHook(lambda reply, runtime, *, params: (edit(reply), reply)[1])],
        respond=respond,
    )

    assert payload["hit"] is False
    assert payload["error"] == (
        "ask-metrics task failed: after_run cannot replace a failed ask-metrics reply with success"
    )


async def test_an_after_run_hook_that_returns_something_else_is_reported(tmp_path, db_path):
    class NotAReply:
        event = "after_run"

        async def ainvoke(self, value):
            return ["not a reply"]

    payload, _ = await _run_with_hooks(_plugin_params(db_path), [NotAReply()])

    assert payload["hit"] is False
    assert payload["error"] == f"ask-metrics task failed: {NOT_A_REPLY}"


async def test_a_hit_reply_keeps_its_results(tmp_path, db_path):
    """No failure is hidden here, but a hit without results is still not a reply."""

    def drop_results(reply, runtime, *, params):
        return {key: value for key, value in reply.items() if key != "results"}

    payload, _ = await _run_with_hooks(_plugin_params(db_path), [_hook("after_run", drop_results)])

    assert payload["hit"] is False
    assert payload["error"] == f"ask-metrics task failed: {NOT_A_REPLY}"


async def test_a_failing_hook_is_reported_with_a_redacted_message(tmp_path):
    db_path = _sqlite_fixture(tmp_path)

    def broken(reply, runtime, *, params):
        raise RuntimeError("call http://user:pw@hook.invalid failed, token=abc123")

    payload, _ = await _run_with_hooks(_plugin_params(db_path), [_hook("after_run", broken)])

    assert payload["hit"] is False
    assert payload["error"].startswith("ask-metrics task failed: call http://")
    assert "token=***" in payload["error"]
    assert "abc123" not in payload["error"] and "user:pw" not in payload["error"]


# -------------------------------------------------------------------- configuration


def test_unknown_parameters_are_rejected():
    from ask_metrics.config import AskMetricsConfig

    with pytest.raises(ValueError, match=r"unknown ask-metrics parameter\(s\) \['model'\]"):
        AskMetricsConfig({"model": "primary", "database": {"dialect": "sqlite"}})


@pytest.mark.parametrize("database", [None, "sqlite", [], 7])
def test_a_database_mapping_is_required(database):
    from ask_metrics.config import AskMetricsConfig

    with pytest.raises(ValueError, match="ask-metrics requires 'database'"):
        AskMetricsConfig({"database": database})


@pytest.mark.parametrize("database", [{}, {"engine": "sqlite"}, {"dialect": "   "}])
def test_a_dialect_is_required(database):
    from ask_metrics.config import AskMetricsConfig

    with pytest.raises(ValueError, match="database.dialect is required"):
        AskMetricsConfig({"database": database})


@pytest.mark.parametrize("dialect", ["hive", "gaussvector", "oracle", "sqlite3", "db2"])
def test_an_unsupported_dialect_is_rejected_with_the_known_ones(dialect):
    from ask_metrics.config import AskMetricsConfig

    with pytest.raises(ValueError, match="Unsupported database.dialect") as error:
        AskMetricsConfig({"database": {**MCP_CONNECTION, "dialect": dialect}})
    assert "clickhouse" in str(error.value) and "gauss" in str(error.value)


@pytest.mark.parametrize(
    "database, dialect, engine",
    [
        ({"dialect": "sqlite", "path": "/tmp/staff.db"}, "sqlite", "sqlite"),
        ({"dialect": " SQLite ", "path": "/tmp/staff.db"}, "sqlite", "sqlite"),
        ({"dialect": "MySQL", "path": "x"}, "mysql", "mysql"),
        ({"dialect": " PG ", "path": "x"}, "postgres", "gaussvector"),
        ({"dialect": "gauss", "path": "x"}, "gaussdb", "gaussvector"),
        ({"dialect": "DWS", "path": "x"}, "gaussdb", "gaussvector"),
        ({"dialect": "starrocks", **MCP_CONNECTION}, "starrocks", "mcp"),
        ({"dialect": "trino", **MCP_CONNECTION}, "trino", "mcp"),
        ({"dialect": "gaussdb", **MCP_CONNECTION}, "gaussdb", "mcp"),
        (
            {"dialect": "clickhouse", "engine": "MCP", "path": MCP_CONNECTION["path"]},
            "clickhouse",
            "mcp",
        ),
        # an empty engine means the dialect's default
        ({"dialect": "SQLite", "engine": "", "path": "/tmp/staff.db"}, "sqlite", "sqlite"),
    ],
)
def test_dialects_resolve_their_default_engine(database, dialect, engine):
    from ask_metrics.config import AskMetricsConfig

    config = AskMetricsConfig({"database": database})
    assert (config.dialect.name, config.engine) == (dialect, engine)
    assert config.connection_config() == {
        key: value for key, value in database.items() if key not in {"dialect", "engine"}
    }


@pytest.mark.parametrize("dialect", ["clickhouse", "trino", "starrocks"])
def test_a_dialect_without_a_direct_driver_requires_an_engine(dialect):
    from ask_metrics.config import AskMetricsConfig

    with pytest.raises(ValueError, match=f"database.engine is required for dialect {dialect!r}"):
        AskMetricsConfig({"database": {"dialect": dialect}})


@pytest.mark.parametrize(
    "database, message",
    [
        ({"dialect": "sqlite", "engine": "mysql"}, "engine 'mysql' cannot run sqlite SQL"),
        ({"dialect": "mysql", "engine": "sqlite"}, "engine 'sqlite' cannot run mysql SQL"),
        ({"dialect": "postgres", "engine": "mysql"}, "engine 'mysql' cannot run postgres SQL"),
        ({"dialect": "gaussdb", "engine": "sqlite"}, "engine 'sqlite' cannot run gaussdb SQL"),
        (
            {"dialect": "trino", "engine": "gaussvector"},
            "engine 'gaussvector' cannot run trino SQL",
        ),
    ],
)
def test_an_engine_only_runs_dialects_of_its_family(database, message):
    from ask_metrics.config import AskMetricsConfig

    with pytest.raises(ValueError, match=message):
        AskMetricsConfig({"database": database})


@pytest.mark.parametrize("engine", ["hive", "spark", "postgres", "oracle", "sqlite3"])
def test_unsupported_engines_are_rejected(engine):
    from ask_metrics.config import AskMetricsConfig

    with pytest.raises(ValueError, match="Unsupported database engine"):
        AskMetricsConfig({"database": {"dialect": "sqlite", "engine": engine}})


@pytest.mark.parametrize(
    "overrides, remove, message",
    [
        ({}, ("path",), "database.path"),
        ({"unknown": True}, (), "unknown"),
        ({"path": 42}, (), "database.path"),
        ({"path": "ftp://mcp.invalid/mcp"}, (), "database.path"),
        ({"read_tool": None}, (), "database.read_tool"),
        ({"timeout": "30"}, (), "database.timeout"),
        ({"timeout": True}, (), "database.timeout"),
        ({"explain_prefix": []}, (), "database.explain_prefix"),
    ],
)
def test_the_mcp_engine_validates_its_connection_parameters(overrides, remove, message):
    from ask_metrics.config import AskMetricsConfig

    database = {key: value for key, value in MCP_DATABASE.items() if key not in remove}
    database.update(overrides)
    with pytest.raises(ValueError, match=message):
        AskMetricsConfig({"database": database})


def test_row_limits_and_switches_are_validated():
    from ask_metrics.config import AskMetricsConfig

    base = {"database": {"dialect": "sqlite"}}
    defaults = AskMetricsConfig(base)
    assert (defaults.limit, defaults.preview_limit, defaults.result_files) == (10_000, 5, True)
    unlimited = AskMetricsConfig({**base, "limit": -1, "preview_limit": 0, "result_files": False})
    assert (unlimited.limit, unlimited.preview_limit, unlimited.result_files) == (-1, 0, False)
    for key in ("limit", "preview_limit"):
        for value in (-2, True, "10", 1.5):
            with pytest.raises(ValueError, match=f"{key} must be -1 or a non-negative integer"):
                AskMetricsConfig({**base, key: value})
    for value in ("yes", 1, None):
        with pytest.raises(ValueError, match="result_files must be true or false"):
            AskMetricsConfig({**base, "result_files": value})


def test_business_context_must_be_a_short_string():
    from ask_metrics.config import AskMetricsConfig
    from ask_metrics.constants import MAX_BUSINESS_CONTEXT_LENGTH

    base = {"database": {"dialect": "sqlite"}}
    config = AskMetricsConfig({**base, "business_context": " 销量 = 已支付订单数 "})
    assert config.business_context == "销量 = 已支付订单数"
    assert AskMetricsConfig({**base, "business_context": "  "}).business_context is None
    for value in (7, ["销量"], "x" * (MAX_BUSINESS_CONTEXT_LENGTH + 1)):
        with pytest.raises(ValueError, match="business_context"):
            AskMetricsConfig({**base, "business_context": value})


def test_the_connection_config_leaves_out_the_descriptive_keys():
    from ask_metrics.config import AskMetricsConfig

    config = AskMetricsConfig(
        {
            "database": {
                "db_id": "staff",
                "dialect": "gaussdb",
                "engine": "gaussvector",
                "host": "gv.invalid",
                "port": 5432,
            }
        }
    )
    assert config.db_id == "staff"
    assert config.connection_config() == {"host": "gv.invalid", "port": 5432}
    assert (config.dialect.service, config.dialect.sqlglot) == ("GAUSSDB", "postgres")


# ------------------------------------------------------- description, routing, example


def test_the_parent_agent_sees_the_bound_database_and_the_routing_rule(tmp_path):
    db_path = _sqlite_fixture(tmp_path)
    extensions = _compile(
        _plugin_params(db_path), semantic_client=SemanticServiceClient(SEMANTIC_URL)
    )

    (child,) = extensions["subagents"]
    assert child["name"] == "ask-metrics" and "runnable" in child
    assert "db_id=staff, dialect=sqlite, engine=sqlite" in child["description"]
    assert "**Current mode: query and execute**" in child["description"]
    assert "Metric subagent" in child["description"]
    assert "does not analyze, explain or summarize the data" in child["description"]
    # A hit means every sub-question compiled; each results entry says whether
    # its own SQL ran, and the parent must not assume data from hit alone.
    assert "`hit` is `true` when every sub-question was compiled" in child["description"]
    assert "An entry with `executed: false` returned no data" in child["description"]
    assert "compiled and executed" not in child["description"]
    assert str(db_path) not in child["description"]
    prompt = extensions["system_prompt"]
    assert "For such a question, call `ask-metrics` first" in prompt
    assert "`hit` is `true`: every sub-question was compiled and its SQL was run" in prompt
    assert "use only entries with `executed: true`" in prompt
    assert "the SQL ran" not in prompt
    assert "`hit` is `false`: nothing ran" in prompt
    assert str(db_path) not in prompt


def test_the_shipped_example_loads(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "example-model")
    monkeypatch.setenv("LLM_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("LLM_API_KEY", "example-test-secret")
    monkeypatch.setenv("SEMANTIC_BASE_URL", "http://semantic.invalid")
    monkeypatch.setenv("ASK_METRICS_DATABASE_PATH", str(tmp_path / "app.db"))

    runtime = prepare_runtime(LaunchOptions(cwd=tmp_path, config=EXAMPLE))

    settings = runtime.settings
    assert settings.plugins.enabled == ("ask-metrics",) and settings.dataagent.entry is None
    database = runtime.plugin_params()["ask-metrics"]["database"]
    assert (database["dialect"], database["path"]) == ("sqlite", str(tmp_path / "app.db"))
    assert settings.semantic is not None
    assert settings.semantic.base_url == "http://semantic.invalid"
    assert settings.semantic.timeout_seconds == 120


# --------------------------------------------------------------------------- helpers

_SCHEMA = """
CREATE TABLE employees (id INTEGER PRIMARY KEY, name TEXT, department TEXT, salary REAL);
INSERT INTO employees (name, department, salary) VALUES
  ('Alice', 'Engineering', 120.0),
  ('Bob', 'Engineering', 110.0),
  ('Cara', 'Sales', 90.0),
  ('Dan', 'Legal', 95.0),
  ('Eve', 'HR', 80.0),
  ('Fay', 'Marketing', 85.0),
  ('Gus', 'Finance', 88.0);
"""


@pytest.fixture
def db_path(tmp_path):
    """A seeded business database; every call starts from the same seven employees."""
    return _sqlite_fixture(tmp_path)


@pytest.fixture
def statements(monkeypatch):
    """Every SQL statement the plugin sends to SQLite, without the PRAGMAs the engine issues itself."""

    class _Trace(list):
        def append(self, statement):
            if not statement.startswith("PRAGMA"):
                super().append(statement)

    trace = _Trace()

    def traced_connect(*args, **kwargs):
        connection = _connect(*args, **kwargs)
        connection.set_trace_callback(trace.append)
        return connection

    monkeypatch.setattr(sqlite3, "connect", traced_connect)
    return trace


def _sqlite_fixture(tmp_path) -> Path:
    """Create (or reset) the seeded business database and return its path."""
    path = tmp_path / "staff.sqlite"
    with _connect(path) as conn:  # the untraced connect: seeding is not the plugin's work
        conn.executescript("DROP TABLE IF EXISTS employees;" + _SCHEMA)
    return path


async def _run_task(tmp_path, *, params=None, respond=None, outputs_dir=None, question=QUESTION):
    """Run one delegated task through the full pipeline; return (reply payload, retrieve requests)."""
    db_path = _sqlite_fixture(tmp_path)
    requests = []
    handler = respond or (lambda _request: _ok(_compiled()))
    transport = httpx.MockTransport(lambda request: (requests.append(request), handler(request))[1])
    with SemanticServiceClient(SEMANTIC_URL, transport=transport) as client:
        graph = _build_agent(
            {**_plugin_params(db_path), **(params or {})},
            client,
            outputs_dir=outputs_dir,
            question=question,
        )
        result = await graph.ainvoke({"messages": [HumanMessage(content=question)]})

    reply = next(message for message in result["messages"] if isinstance(message, ToolMessage))
    payload = json.loads(reply.content)
    assert isinstance(result["messages"][-1], AIMessage) and result["messages"][-1].content
    return payload, requests


def _build_agent(params, semantic_client, *, outputs_dir=None, question=QUESTION):
    extensions = _compile(params, semantic_client=semantic_client, outputs_dir=outputs_dir)
    assert [child["name"] for child in extensions["subagents"]] == ["ask-metrics"]
    parent_model = ScriptedModel(
        responses=[
            call("task", {"subagent_type": "ask-metrics", "description": question}),
            AIMessage(content="按部门统计的员工人数已经给出。"),
        ]
    )
    return create_deep_agent(model=parent_model, **extensions)


def _build(params, semantic_client):
    """Only the sub-agent, built the way the host builds it; no parent agent."""
    extensions = _compile(params, semantic_client=semantic_client)
    (child,) = extensions["subagents"]
    assert child["name"] == "ask-metrics" and "runnable" in child
    return child


def _compile(params, *, config=None, semantic_client=None, outputs_dir=None, model_resolver=None):
    settings = Settings.model_validate(
        {
            "models": {
                "primary": {
                    "name": "test-model",
                    "base_url": "https://example.invalid/v1",
                    "api_key": "test-secret",
                }
            },
            "plugins": {
                "enabled": list(config or {"ask-metrics": params}),
            },
        }
    )
    parameters = config or {"ask-metrics": params}
    selected = [
        (root, spec.model_copy(update={"params": parameters[spec.id]}))
        for root, spec in select_plugins(settings.plugins, [PLUGIN_ROOT, BUILTIN_ROOT / "nl2sql"])
    ]
    return compile_extensions(
        selected,
        plugin_params=parameters,
        model_resolver=model_resolver or _no_model,
        semantic_client=semantic_client,
        outputs_dir=outputs_dir,
    )


def _factory():
    """Load the compiled-subagent factory the way the host does."""
    return PythonLoader().load(PLUGIN_ROOT, "subagents/ask_metrics.py:build_subagent")


def _plugin_params(db_path: Path) -> dict:
    return {"database": {"db_id": "staff", "dialect": "sqlite", "path": str(db_path)}}


def _no_model(alias):
    raise AssertionError(f"ask-metrics calls no model; asked for alias {alias!r}")


def _unexpected(request):
    raise AssertionError(f"unexpected request to {request.url.path}")


def _ok(*compiled, missed=()):
    """A retrieve response: every given query compiled, nothing else was missed."""
    return httpx.Response(
        200,
        json={"query": "q", "compiledQueries": list(compiled), "missedQueries": list(missed)},
    )


def _compiled(question=QUESTION, sql=DEPARTMENT_SQL, bind=(6, 0), warnings=()):
    return {
        "request": {"metrics": ["headcount"], "dimensions": ["employees.department"]},
        "question": question,
        "sql": sql,
        "bindParams": list(bind),
        "columnLineage": {},
        "warnings": list(warnings),
    }


def _missed(question=QUESTION, stage="INTENT", reason="no metric for the question"):
    return {"question": question, "stage": stage, "reason": reason}


def _employee_count(db_path: Path) -> int:
    with _connect(db_path) as conn:
        return conn.execute("SELECT COUNT(*) FROM employees").fetchone()[0]


def _token_types(sql, dialect):
    import sqlglot

    sqlglot_dialect = SQLGLOT.get(dialect, dialect)
    return [
        token.token_type.name
        for token in sqlglot.Dialect.get_or_raise(sqlglot_dialect).tokenize(sql)
    ]
