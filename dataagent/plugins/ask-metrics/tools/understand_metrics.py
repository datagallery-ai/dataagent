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
"""``understand_metrics``: the first of the step-by-step tools.

The ``ask-metrics`` sub-agent answers a metric question in one task and stays
the default. The main agent calls the step-by-step tools only when it must
inspect or change the query conditions before anything is compiled. This tool
turns the question into one QueryRequest per sub-question and reports the
sub-questions the semantic layer could not express; it compiles no SQL.
``compile_metrics`` compiles what it returns and ``execute_metrics`` runs
that SQL.
"""

from __future__ import annotations

import asyncio

from ask_metrics.intent import understand
from ask_metrics.retrieve import invalid_input
from ask_metrics.settings import raised_failure, settings
from langchain.tools import ToolRuntime
from langchain_core.tools import tool

from dataagent import AgentContext


@tool
async def understand_metrics(runtime: ToolRuntime[AgentContext], question: str) -> dict:
    """Turn one question about business metrics into structured queries, without compiling or running anything.

    Use it only when the query conditions must be inspected or changed before compiling; for a plain
    metric question call the `ask-metrics` subagent, which does every step in one task. Pass one
    complete question. The reply lists `queries`, one entry per sub-question, each holding the
    `request` to give to ask-metrics__compile_metrics, and `missed`, the sub-questions the semantic
    layer could not express. `error` is set when the request failed.
    """
    base = {"question": question.strip(), "queries": [], "missed": []}
    try:
        if not base["question"]:
            return {**base, **invalid_input("question 不能为空")}
        config, client = settings(runtime.context)
        intent = await asyncio.to_thread(
            understand, client, base["question"], business_context=config.business_context
        )
    except Exception as exc:
        return {**base, **raised_failure(exc)}
    if intent.failure is not None:
        return {**base, **intent.failure}
    return {
        **base,
        "queries": [
            {"question": query.question, "note": query.note, "request": query.request}
            for query in intent.queries
        ],
        "missed": [
            {"question": query.question, "stage": query.stage, "reason": query.reason}
            for query in intent.missed
        ],
        "error": None,
    }
