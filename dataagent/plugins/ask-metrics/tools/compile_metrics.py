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
"""``compile_metrics``: the second of the step-by-step tools.

It compiles the QueryRequests that ``understand_metrics`` returned, or the
same ones after the main agent changed them, and writes each statement's bind
parameters into its SQL: ``execute_metrics`` takes SQL text and nothing else.
Nothing is executed. A QueryRequest that yields no SQL is reported on its
own; the others are still compiled.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from ask_metrics.compile import Compilation, compile_query
from ask_metrics.settings import raised_failure, settings
from langchain.tools import ToolRuntime
from langchain_core.tools import tool
from pydantic import BaseModel, ConfigDict, Field

from dataagent import AgentContext


class QueryToCompile(BaseModel):
    """One QueryRequest to compile, with the labels the understand tool attaches to it."""

    model_config = ConfigDict(extra="forbid")

    request: dict[str, Any]
    question: str = ""
    note: str = ""


@tool
async def compile_metrics(
    runtime: ToolRuntime[AgentContext],
    queries: Annotated[list[QueryToCompile], Field(min_length=1)],
) -> dict:
    """Compile structured metric queries into SQL that carries its bind parameters. Nothing is executed.

    Give `queries` the `queries` of ask-metrics__understand_metrics, or the same entries after you
    changed a `request`. The reply lists `compiled`, one entry per input in the same order: its `sql`
    is ready for ask-metrics__execute_metrics, or its `error` says why nothing could be compiled.
    `bind_params`, `column_lineage` and `warnings` describe the compiled SQL for reference.
    The dialect of the configured database is applied to every query; a `dataSource.dialect` that
    names another dialect is rejected.
    """
    base: dict[str, Any] = {"dialect": None, "compiled": [], "error": None}
    try:
        config, client = settings(runtime.context)

        def work() -> list[Compilation]:
            return [
                compile_query(client, item.request, dialect=config.dialect, question=item.question)
                for item in queries
            ]

        compiled = await asyncio.to_thread(work)
    except Exception as exc:
        return {**base, **raised_failure(exc)}
    return {**base, "dialect": config.dialect.name, "compiled": [_entry(item) for item in compiled]}


def _entry(compilation: Compilation) -> dict[str, Any]:
    """The reply entry of one QueryRequest: the SQL to run, or why there is none."""
    entry: dict[str, Any] = {"question": compilation.question, "sql": None, "error": None}
    if compilation.failure is not None:
        return {**entry, **compilation.failure}
    return {
        **entry,
        "sql": compilation.sql,
        "bind_params": list(compilation.bind_params),
        "column_lineage": compilation.column_lineage,
        "warnings": list(compilation.warnings),
    }
