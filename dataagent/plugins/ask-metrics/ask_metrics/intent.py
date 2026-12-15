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
"""Call the semantic layer's intent stage and read its response.

``POST metrics/query/understand`` is the first half of ``metrics/query/retrieve``:
the service splits a question into sub-questions and derives one QueryRequest
per sub-question, but compiles no SQL. It is the step to use when the QueryRequest
must be inspected or changed before anything is compiled. A failed request is
reported as a failure, never raised to the caller.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ask_metrics.constants import UNDERSTAND_PATH
from ask_metrics.retrieve import (
    MissedQuery,
    array,
    missed_query,
    request_failure,
    service_failure,
    text,
)


@dataclass(frozen=True)
class UnderstoodQuery:
    """One sub-question and the QueryRequest the semantic layer derived from it."""

    question: str
    note: str
    """A hint from the intent stage, such as a filter it left for a later step."""
    request: dict[str, Any]
    """The QueryRequest as the service returned it; it names no dialect."""


@dataclass(frozen=True)
class Intent:
    """The outcome of one understand request."""

    question: str
    queries: tuple[UnderstoodQuery, ...] = ()
    missed: tuple[MissedQuery, ...] = ()
    failure: dict[str, str] | None = None
    """``{error, source, component}`` when the request itself failed."""


def understand(client, question: str, *, business_context: str | None) -> Intent:
    """Ask the semantic layer to turn ``question`` into QueryRequests."""
    try:
        result = client.metric_understand(question, business_context=business_context)
    except Exception as exc:
        return Intent(
            question, failure=request_failure(exc, label="语义层意图理解", path=UNDERSTAND_PATH)
        )
    try:
        queries, missed = parse_intent(result)
    except ValueError as exc:
        return Intent(question, failure=service_failure(f"语义层意图理解的响应不符合约定：{exc}"))
    return Intent(question, queries=queries, missed=missed)


def parse_intent(bundle: object) -> tuple[tuple[UnderstoodQuery, ...], tuple[MissedQuery, ...]]:
    """Read the understood and missed sub-questions of an understand response.

    The service documents that each sub-question it identifies appears in
    ``queries`` or in ``missedQueries`` and that ``missedQueries`` is an empty
    array when nothing was left out. An absent ``missedQueries`` therefore
    cannot confirm that nothing was, and a response with nothing in either
    array reports no sub-question at all. Both break the contract.

    Raises:
        ValueError: When the response does not have the documented shape, or
            lists no sub-question at all.
    """
    if not isinstance(bundle, dict):
        raise ValueError("响应必须是 JSON 对象")
    queries = tuple(
        _understood_query(item, index) for index, item in enumerate(array(bundle, "queries"))
    )
    missed = tuple(
        missed_query(item, index)
        for index, item in enumerate(
            array(bundle, "missedQueries", missing="missedQueries 缺失，无法确认没有遗漏的子问题")
        )
    )
    if not queries and not missed:
        raise ValueError("queries 与 missedQueries 同时为空，语义层没有返回任何子问题")
    return queries, missed


def _understood_query(item: object, index: int) -> UnderstoodQuery:
    label = f"queries[{index}]"
    if not isinstance(item, dict):
        raise ValueError(f"{label} 必须是对象")
    request = item.get("request")
    if not isinstance(request, dict):
        raise ValueError(f"{label}.request 必须是 JSON 对象")
    return UnderstoodQuery(
        question=text(item.get("question")), note=text(item.get("note")), request=dict(request)
    )
