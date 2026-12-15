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
"""Call the semantic layer's metric retrieval and classify its response.

``POST metrics/query/retrieve`` answers with a semantic bundle whose
``compiledQueries`` carry one parameterized SQL statement per compiled
sub-question and whose ``missedQueries`` carry the sub-questions it could not
compile. A failed request is reported as a failure, never raised to the caller:
the reply tells the parent agent why nothing ran.

The intent and compile stages of the step-by-step tools read their responses
with the helpers defined here: :func:`array`, :func:`text`, :func:`missed_query`
and the builders of a failure.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from ask_metrics.constants import COMPONENT, RETRIEVE_PATH
from ask_metrics.dialects import Dialect
from dataagent import DataAgentError

_MAX_UPSTREAM_MESSAGE = 300


@dataclass(frozen=True)
class CompiledQuery:
    """One sub-question and the SQL the semantic layer compiled for it."""

    question: str
    sql: str
    bind_params: tuple[Any, ...]
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class MissedQuery:
    """One sub-question the semantic layer could not compile."""

    question: str
    stage: str
    reason: str


@dataclass(frozen=True)
class Retrieval:
    """The outcome of one retrieve request."""

    compiled: tuple[CompiledQuery, ...] = ()
    missed: tuple[MissedQuery, ...] = ()
    failure: dict[str, str] | None = None
    """``{error, source, component}`` when the request itself failed."""

    @property
    def hit(self) -> bool:
        """Whether the semantic layer compiled every sub-question.

        Only then does the plugin execute SQL, and it executes all of it.
        """
        return self.failure is None and bool(self.compiled) and not self.missed


def retrieve(client, question: str, *, dialect: Dialect, business_context: str | None) -> Retrieval:
    """Ask the semantic layer to compile ``question`` into SQL."""
    try:
        bundle = client.metric_retrieve(
            question, business_context=business_context, dialect=dialect.service
        )
    except Exception as exc:
        return Retrieval(failure=request_failure(exc))
    try:
        compiled, missed = parse_bundle(bundle)
    except ValueError as exc:
        return Retrieval(failure=service_failure(f"语义层指标检索的响应不符合约定：{exc}"))
    return Retrieval(compiled=compiled, missed=missed)


def parse_bundle(bundle: object) -> tuple[tuple[CompiledQuery, ...], tuple[MissedQuery, ...]]:
    """Read the compiled and missed sub-questions of a retrieve response.

    ``compiledQueries`` may be omitted when nothing was compiled. ``missedQueries``
    must be an array: the service documents its empty array as the signal that
    every sub-question compiled, and the plugin executes SQL only on that signal.

    The service also documents that each sub-question it identifies appears in
    one of the two arrays, and that an intent output without any sub-question
    and without a self-reported omission fails the whole request. A response
    with nothing in either array therefore breaks the contract. Reporting it as
    a failure gives the reply an ``error``; as a miss it would list neither a
    compiled nor a missed sub-question and could not say why nothing ran.

    Raises:
        ValueError: When the response does not have the documented shape, or
            lists no sub-question at all.
    """
    if not isinstance(bundle, dict):
        raise ValueError("响应必须是 JSON 对象")
    compiled = tuple(
        _compiled_query(item, index) for index, item in enumerate(array(bundle, "compiledQueries"))
    )
    missed = tuple(
        missed_query(item, index)
        for index, item in enumerate(
            array(bundle, "missedQueries", missing="missedQueries 缺失，无法确认全部子问题都已编译")
        )
    )
    if not compiled and not missed:
        raise ValueError("compiledQueries 与 missedQueries 同时为空，语义层没有返回任何子问题")
    return compiled, missed


def array(holder: dict, path: str, *, missing: str | None = None) -> list:
    """Read the array named by the last segment of ``path``, which labels it in errors.

    An absent array is empty, unless ``missing`` says why it had to be there.
    """
    value = holder.get(path.rpartition(".")[2])
    if value is None:
        if missing:
            raise ValueError(missing)
        return []
    if not isinstance(value, list):
        raise ValueError(f"{path} 必须是数组")
    return value


def text(value: object) -> str:
    """The text of an optional response field; an absent or null field is empty."""
    return "" if value is None else str(value)


def _compiled_query(item: object, index: int) -> CompiledQuery:
    label = f"compiledQueries[{index}]"
    if not isinstance(item, dict):
        raise ValueError(f"{label} 必须是对象")
    sql = item.get("sql")
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError(f"{label}.sql 必须是非空字符串")
    return CompiledQuery(
        question=text(item.get("question")),
        sql=sql,
        bind_params=tuple(array(item, f"{label}.bindParams")),
        warnings=tuple(text(warning) for warning in array(item, f"{label}.warnings")),
    )


def missed_query(item: object, index: int) -> MissedQuery:
    """Read one ``missedQueries`` entry; the service reports its ``stage`` and a reason."""
    label = f"missedQueries[{index}]"
    if not isinstance(item, dict):
        raise ValueError(f"{label} 必须是对象")
    return MissedQuery(
        question=text(item.get("question")),
        stage=text(item.get("stage")),
        reason=text(item.get("reason")),
    )


def request_failure(
    exc: Exception, *, label: str = "语义层指标检索", path: str = RETRIEVE_PATH
) -> dict[str, str]:
    """Describe a failed semantic-layer request without raising it further.

    ``label`` names the request in the messages and ``path`` is what a timeout
    report names.
    """
    if isinstance(exc, DataAgentError):
        return {"error": exc.fact, "source": exc.source, "component": exc.component}
    if isinstance(exc, httpx.HTTPStatusError):
        return service_failure(f"{label}失败：{_http_status(exc.response)}")
    if isinstance(exc, httpx.TimeoutException):
        return service_failure(f"{label}超时：POST {path}")
    if isinstance(exc, httpx.RequestError):
        return service_failure(f"{label}请求失败：{type(exc).__name__}: {exc}")
    return service_failure(f"{label}失败：{type(exc).__name__}: {exc}")


def service_failure(fact: str) -> dict[str, str]:
    """Build a failure of the semantic layer; its text is sanitized like a host error."""
    error = DataAgentError(source="tool", component="semantic-service", fact=fact)
    return {"error": error.fact, "source": error.source, "component": error.component}


def invalid_input(fact: str) -> dict[str, str]:
    """Build a failure of what was asked of the plugin; its text is sanitized like a host error."""
    error = DataAgentError(source="tool", component=COMPONENT, fact=fact)
    return {"error": error.fact, "source": error.source, "component": error.component}


def _http_status(response: httpx.Response | None) -> str:
    status = getattr(response, "status_code", None)
    detail = f"HTTP {status}" if status is not None else "HTTP 请求失败"
    try:
        payload = response.json()
    except (AttributeError, ValueError):
        payload = None
    if isinstance(payload, dict):
        code = str(payload.get("errorCode") or "").strip()
        message = str(payload.get("errorMessage") or "").strip()
        if code:
            detail += f" {code}"
        if message:
            detail += f"：{message[:_MAX_UPSTREAM_MESSAGE]}"
    return detail
