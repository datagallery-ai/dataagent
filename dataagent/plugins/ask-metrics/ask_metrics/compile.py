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
"""Compile QueryRequests into SQL that carries its bind parameters.

``POST metrics/query/compile`` compiles exactly one QueryRequest and answers
with ``?`` placeholders and the values separately in ``bindParams``. The SQL
execution tool takes SQL text only, so the parameters are written into each
statement here, with the rules the sub-agent applies right before it executes.
Nothing is executed. A QueryRequest that yields no SQL is reported on its own;
the others are still compiled, and nothing is raised to the caller.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ask_metrics.bind import BindError, inline_bind_params
from ask_metrics.constants import COMPILE_PATH
from ask_metrics.dialects import Dialect, resolve_dialect
from ask_metrics.retrieve import array, invalid_input, request_failure, service_failure, text


@dataclass(frozen=True)
class Compilation:
    """The outcome of one QueryRequest."""

    question: str
    sql: str | None = None
    """The compiled SQL with its bind parameters written in; ``None`` when there is none."""

    bind_params: tuple[Any, ...] = ()
    """The values the service returned separately; they are in ``sql`` already."""

    column_lineage: Any = None
    """The service's ``columnLineage``, as it was returned."""

    warnings: tuple[str, ...] = ()
    failure: dict[str, str] | None = None
    """``{error, source, component}`` when the QueryRequest yielded no SQL."""


def compile_query(
    client, request: Mapping[str, Any], *, dialect: Dialect, question: str = ""
) -> Compilation:
    """Compile one QueryRequest for ``dialect`` and write its bind parameters into the SQL.

    ``request`` is sent as the caller supplied it, except that its
    ``dataSource.dialect`` names ``dialect``: without it the service would
    compile for its own default dialect.
    """
    body, problem = _with_dialect(request, dialect)
    if problem is not None:
        return Compilation(question, failure=invalid_input(problem))
    try:
        result = client.metric_compile(body)
    except Exception as exc:
        return Compilation(
            question, failure=request_failure(exc, label="语义层查询编译", path=COMPILE_PATH)
        )
    try:
        sql, bind_params, column_lineage, warnings = parse_compiled(result)
    except ValueError as exc:
        return Compilation(
            question, failure=service_failure(f"语义层查询编译的响应不符合约定：{exc}")
        )
    try:
        sql = inline_bind_params(sql, bind_params, dialect=dialect.sqlglot)
    except BindError as exc:
        return Compilation(
            question, failure=service_failure(f"语义层查询编译的绑定参数无法写入 SQL：{exc}")
        )
    return Compilation(
        question,
        sql=sql,
        bind_params=bind_params,
        column_lineage=column_lineage,
        warnings=warnings,
    )


def _with_dialect(
    request: Mapping[str, Any], dialect: Dialect
) -> tuple[dict[str, Any], str | None]:
    """Return ``request`` carrying ``dialect``, or say why the request cannot be used.

    A ``dataSource.dialect`` that names the configured dialect (by any of its
    aliases) is accepted; one that names another dialect would give SQL for a
    database other than the one this plugin executes on.
    """
    body = dict(request)
    source = body.get("dataSource")
    if source is not None and not isinstance(source, Mapping):
        return {}, "QueryRequest 的 dataSource 必须是 JSON 对象"
    declared = None if source is None else source.get("dialect")
    if declared is not None:
        try:
            named = resolve_dialect(declared)
        except ValueError as exc:
            return {}, f"QueryRequest 的 dataSource.dialect 无效：{exc}"
        if named != dialect:
            return {}, (
                f"QueryRequest 的 dataSource.dialect 是 {named.name!r}，与 ask-metrics "
                f"配置的数据库方言 {dialect.name!r} 不一致；请删去这个字段，或改为配置的方言"
            )
    body["dataSource"] = {**(source or {}), "dialect": dialect.service}
    return body, None


def parse_compiled(result: object) -> tuple[str, tuple[Any, ...], Any, tuple[str, ...]]:
    """Read ``sql``, ``bindParams``, ``columnLineage`` and ``warnings`` from a compile response.

    ``columnLineage`` is informational and is passed on as returned. The other
    fields decide what runs.

    Raises:
        ValueError: When the response does not have the documented shape.
    """
    if not isinstance(result, dict):
        raise ValueError("响应必须是 JSON 对象")
    sql = result.get("sql")
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError("sql 必须是非空字符串")
    return (
        sql,
        tuple(array(result, "bindParams")),
        result.get("columnLineage"),
        tuple(text(warning) for warning in array(result, "warnings")),
    )
