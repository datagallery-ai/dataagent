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
"""``execute_metrics``: the last of the step-by-step tools.

It runs the SQL that ``compile_metrics`` returned on the configured database
and writes the result files, the way the ``ask-metrics`` sub-agent does. The
main agent hands over the SQL text, so every statement is checked before it
runs: one that is blank, too long, still parameterized or not read-only is
reported and skipped; the others still run.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from ask_metrics.executor import Statement, run_statements
from ask_metrics.payload import query_payload
from ask_metrics.result_file import snapshot
from ask_metrics.settings import raised_failure, settings
from langchain.tools import ToolRuntime
from langchain_core.tools import tool
from pydantic import BaseModel, Field

from dataagent import AgentContext


class StatementToRun(BaseModel):
    """One SQL statement to run; the other fields of a compiled entry are ignored.

    ``sql`` is ``None`` for an entry that did not compile. It is reported as not
    run, like any other statement the gateway is not given.
    """

    sql: str | None = None
    question: str = ""


@tool
async def execute_metrics(
    runtime: ToolRuntime[AgentContext],
    queries: Annotated[list[StatementToRun], Field(min_length=1)],
) -> dict:
    """Run metric SQL on the configured database and write the rows of each result to a session CSV.

    Give `queries` the `compiled` list of ask-metrics__compile_metrics as it is: each entry's `sql`
    is run and its other fields are ignored. An entry whose `sql` is null was not compiled and is
    reported as not run. Every statement must be one read-only SELECT without `?` placeholders; one
    that is not is named in `error` and not run, and the others still run. The reply lists `results`
    in input order: use only entries with `executed` true and read `error` on the others;
    `result_file` holds the fetched rows. Any read-only SQL is run as given, so hand over the
    compiled SQL unchanged and tell the user when you change it.
    """
    statements = [Statement(item.question, item.sql or "") for item in queries]
    base: dict[str, Any] = {"dialect": None, "results": [], "error": None}
    try:
        config, _client = settings(runtime.context)
        outputs_dir = runtime.context.session.outputs if config.result_files else None

        def work() -> list[dict[str, Any]]:
            return [
                query_payload(result, snapshot(outputs_dir, result, question="", config=config))
                for result in run_statements(config, statements)
            ]

        results = await asyncio.to_thread(work)
    except Exception as exc:
        return {**base, **raised_failure(exc)}
    return {**base, "dialect": config.dialect.name, "results": results}
