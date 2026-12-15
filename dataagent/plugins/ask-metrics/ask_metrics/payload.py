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
"""The JSON reply of one ask-metrics task.

Every reply carries ``hit``, ``question`` and ``error``. ``hit`` is ``true``
only when the semantic layer compiled the whole question; then ``results``
holds one item per sub-question with the fields of an ``nl2sql`` reply.
Otherwise nothing ran: a miss lists what the semantic layer could not compile,
and a failure explains the request that did not succeed.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ask_metrics.executor import QueryResult
from ask_metrics.retrieve import CompiledQuery, MissedQuery


def query_payload(
    result: QueryResult, result_file: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """Build the ``results[]`` item of one sub-question.

    ``rows_note`` appears only when the preview is not the whole result (a
    truncated fetch, or fewer preview rows than ``row_count``) and says where
    the rest is (the result file) or that re-dispatching returns no more rows.
    ``result_file`` holds ``query_id``/``result_file``, or ``result_file_error``.
    """
    rows_preview = [list(row) for row in result.rows_preview]
    row_count = result.row_count
    payload = {
        "question": result.question,
        "sql": result.sql,
        "columns": result.columns,
        "rows_preview": rows_preview,
        "row_count": row_count,
        "total_known": result.total_known,
        "truncated": result.truncated,
        "issues": list(result.issues),
        "error": result.error,
        "executed": result.executed,
        **(result_file or {}),
    }
    preview_is_whole = result.total_known and len(rows_preview) == row_count
    if not preview_is_whole and result.columns is not None:
        fetched_note = (
            "The result exceeds the fetch limit; fetched only"
            if result.truncated
            else "The result has"
        )
        missing = f"{fetched_note} {row_count} rows; "
        missing += (
            f"rows_preview holds the first {len(rows_preview)}. "
            if rows_preview
            else "rows_preview is empty. "
        )
        if "result_file" in payload:
            payload["rows_note"] = (
                missing + f"All {row_count} fetched rows are in result_file (CSV). "
                "Read that file for the full data; do not dispatch the question again."
            )
        else:
            payload["rows_note"] = (
                missing + "Dispatching the same question again returns no more rows. "
                "For the full data, narrow the scope or aggregate."
            )
    return payload


def hit_reply(question: str, dialect: str, results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The reply of a task whose compiled SQL the plugin ran.

    Each ``results`` item says whether its own SQL produced a result: a hit
    means that every sub-question compiled, not that every statement ran.
    """
    return {
        "hit": True,
        "question": question,
        "dialect": dialect,
        "results": [dict(result) for result in results],
        "error": None,
    }


def miss_reply(
    question: str, compiled: Sequence[CompiledQuery], missed: Sequence[MissedQuery]
) -> dict[str, Any]:
    """The reply of a task whose question the semantic layer could not fully compile.

    ``missed`` is never empty while ``compiled`` is: a response that lists no
    sub-question at all is reported as a failed request instead (see
    ``parse_bundle``), so a miss always carries a reason.
    """
    return {
        "hit": False,
        "question": question,
        "compiled": [query.question for query in compiled],
        "missed": [
            {"question": query.question, "stage": query.stage, "reason": query.reason}
            for query in missed
        ],
        "error": None,
    }


def failed_reply(question: str | None, failure: Mapping[str, str]) -> dict[str, Any]:
    """The reply of a task that could not start executing: nothing ran."""
    return {
        "hit": False,
        "question": question,
        "compiled": [],
        "missed": [],
        "error": failure["error"],
        "source": failure["source"],
        "component": failure["component"],
    }


def hides_failure(previous: Mapping[str, Any], replacement: Mapping[str, Any]) -> bool:
    """Whether ``replacement`` stops reporting a failure that ``previous`` reported.

    An ``after_run`` Hook may rewrite a reply, but a miss or a failed request
    must not turn into a hit, and a sub-question that did not run must still be
    reported as not run. ``previous`` is the reply as it was before the Hook
    ran; the caller keeps it that way by handing the Hook a copy.
    """
    if previous.get("hit") is not True:
        return replacement.get("hit") is True
    if replacement.get("hit") is not True:
        return False
    after = replacement.get("results")
    after = after if isinstance(after, list) else []
    for index, old in enumerate(previous.get("results") or []):
        new = after[index] if index < len(after) else None
        if _failed(old) and not (isinstance(new, Mapping) and _failed(new)):
            return True
    return False


def is_reply(payload: object) -> bool:
    """Whether ``payload`` has the shape of an ask-metrics reply.

    A hit carries ``results`` with each entry saying whether it executed: a
    reply that claims a hit without them would leave the parent agent without
    any data.
    """
    if not isinstance(payload, Mapping) or not isinstance(payload.get("hit"), bool):
        return False
    if payload["hit"] is False:
        return True
    results = payload.get("results")
    return isinstance(results, list) and all(map(_is_item, results))


def _is_item(entry: object) -> bool:
    return isinstance(entry, Mapping) and isinstance(entry.get("executed"), bool)


def _failed(entry: Mapping[str, Any]) -> bool:
    return entry.get("executed") is not True or bool(entry.get("error"))
