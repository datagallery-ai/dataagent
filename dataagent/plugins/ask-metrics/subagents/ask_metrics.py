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
"""Compiled-subagent entrypoint: plugin parameters plus host services → ask-metrics Runnable.

The host compiles ``subagents/ask-metrics.yaml`` (``kind="compiled"``), calls
``build_subagent(params, services)`` with the Agent configuration's
``ask-metrics/.plugin.yaml params`` mapping and host services
(``services.semantic_client`` is the host-owned semantic-service client), and
passes the returned Runnable to the core as a native sub-agent, with a
description supplement naming the bound database. The Runnable adapts the
SubAgent task protocol:

- Input: the isolated task state whose ``messages`` carries the task
  description as a single human message; it becomes the ``question`` that the
  semantic service compiles through ``POST metrics/query/retrieve``.
- Output: a single ``AIMessage`` holding the reply as JSON. Only the
  ``messages`` key is returned — anything else would leak workflow channels
  into the parent agent state.
- Result files: when the host supplies ``services.outputs_dir`` (the session
  output directory), every executed query also writes its fetched rows to
  ``outputs/ask-metrics/<query_id>.csv``; the reply names it in ``result_file``
  so later turns compute on that snapshot instead of re-querying.

A hit (the semantic service compiled every sub-question) runs the compiled SQL;
each ``results`` entry reports whether its own SQL produced a result. Anything
else is returned to the parent agent as a reply with ``hit: false``.
"""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import Mapping
from typing import Any

from ask_metrics.config import AskMetricsConfig
from ask_metrics.constants import COMPONENT
from ask_metrics.executor import build_service, component_error, run_queries
from ask_metrics.payload import (
    failed_reply,
    hides_failure,
    hit_reply,
    is_reply,
    miss_reply,
    query_payload,
)
from ask_metrics.result_file import snapshot
from ask_metrics.retrieve import retrieve
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.runnables import RunnableLambda

from dataagent import DataAgentError, check_engine_driver

_INPUT_KEYS = frozenset({"question", "business_context"})
"""The fields a ``before_run`` Hook may replace."""


def _message_text(message: Any) -> str:
    """Extract the text of one chat message (string or content-block content)."""
    content = message.content
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return "".join(part.get("text", "") for part in content if isinstance(part, dict)).strip()
    return str(content).strip()


def _question_from_task(state: Mapping[str, Any]) -> str:
    """The task question: the last non-empty human message of the task state."""
    texts = [
        text
        for message in state.get("messages") or []
        if isinstance(message, HumanMessage) and (text := _message_text(message))
    ]
    if not texts:
        raise DataAgentError(
            source="config",
            component=COMPONENT,
            fact="任务输入缺少自然语言问题（messages 中没有用户消息）",
        )
    return texts[-1]


def _validated_inputs(inputs: Mapping[str, Any]) -> tuple[str, str | None]:
    """Check what the ``before_run`` Hooks left of the task inputs."""
    unknown = sorted(set(inputs) - _INPUT_KEYS)
    if unknown:
        raise ValueError(f"Unsupported ask-metrics before_run fields: {unknown}")
    question = inputs.get("question")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("ask-metrics before_run must keep a non-empty question")
    business_context = inputs.get("business_context")
    if business_context is not None and not isinstance(business_context, str):
        raise ValueError("ask-metrics before_run business_context must be a string or None")
    return question.strip(), (business_context or "").strip() or None


def _database_summary(config: AskMetricsConfig) -> str:
    """Describe the bound database without connection keys."""
    return (
        f"**Bound database**: db_id={config.db_id or 'unnamed'}, "
        f"dialect={config.dialect.name}, engine={config.engine}. "
        "**Current mode: query and execute**. It queries only this database."
    )


def _error_reply(exc: Exception, question: str | None) -> dict[str, Any]:
    """Report a failed task as a JSON AIMessage instead of raising past the parent."""
    if not isinstance(exc, DataAgentError):
        exc = DataAgentError(
            source="internal", component=COMPONENT, fact=f"ask-metrics task failed: {exc}"
        )
    payload = failed_reply(
        question, {"error": exc.fact, "source": exc.source, "component": exc.component}
    )
    return {"messages": [AIMessage(content=json.dumps(payload, ensure_ascii=False))]}


def build_subagent(params: dict[str, Any], services) -> dict[str, Any]:
    """Build the ask-metrics sub-agent from ``ask-metrics/.plugin.yaml params`` parameters.

    Returns the Runnable plus a description supplement naming the bound
    database, so the parent agent can answer "which database" without tools.
    The semantic-service client is host-owned: ``services.semantic_client``
    comes from the root ``semantic`` settings and is shared, not built from
    plugin parameters. The plugin calls no model; intent understanding happens
    in the semantic service.
    """
    config = AskMetricsConfig(params)
    semantic_client = services.semantic_client
    if semantic_client is None:
        raise DataAgentError(
            source="config",
            component=COMPONENT,
            fact="ask-metrics 需要语义层服务：请在 Agent 配置中设置根级 semantic 段（base_url 等）",
        )
    try:
        check_engine_driver(config.engine)
    except DataAgentError as error:
        raise component_error(error) from error
    # Opens nothing: it only rejects a connection configuration the engine cannot use.
    build_service(config)
    hooks = services.run_hooks
    outputs_dir = services.outputs_dir if config.result_files else None

    def run(question: str, business_context: str | None) -> dict[str, Any]:
        """The blocking part of one task: retrieve, execute, write result files."""
        retrieval = retrieve(
            semantic_client, question, dialect=config.dialect, business_context=business_context
        )
        if retrieval.failure is not None:
            return failed_reply(question, retrieval.failure)
        if not retrieval.hit:
            return miss_reply(question, retrieval.compiled, retrieval.missed)
        results = [
            query_payload(result, snapshot(outputs_dir, result, question=question, config=config))
            for result in run_queries(config, retrieval.compiled)
        ]
        return hit_reply(question, config.dialect.name, results)

    # The task function is async, so the Runnable supports ainvoke (the host
    # executes agents asynchronously); langchain-core refuses a synchronous
    # invoke of a coroutine lambda.
    async def run_task(state: dict[str, Any]) -> dict[str, Any]:
        question = None
        try:
            inputs = {
                "question": _question_from_task(state),
                "business_context": config.business_context,
            }
            # A Hook or the validation below may still fail the task: its reply
            # then names the question the task came with.
            question = inputs["question"]
            for hook in hooks:
                if hook.event == "before_run":
                    inputs = await hook.ainvoke(inputs)
            question, business_context = _validated_inputs(inputs)
            payload = await asyncio.to_thread(run, question, business_context)
            for hook in reversed(hooks):
                if hook.event == "after_run":
                    # The Hook works on a copy, so ``payload`` stays the reply as
                    # it was before the Hook ran. The checks compare against that
                    # reply even when a Hook edits the value it was given.
                    replaced = await hook.ainvoke(copy.deepcopy(payload))
                    # The guard runs first: it names the specific problem when a
                    # Hook hides a failure. A value that is not a mapping is not
                    # compared; the shape check reports it instead.
                    if isinstance(replaced, Mapping) and hides_failure(payload, replaced):
                        raise ValueError(
                            "after_run cannot replace a failed ask-metrics reply with success"
                        )
                    if not is_reply(replaced):
                        raise ValueError(
                            "after_run must return an ask-metrics reply: boolean hit, "
                            "and results entries with a boolean executed"
                        )
                    payload = dict(replaced)
            return {
                "messages": [
                    AIMessage(content=json.dumps(payload, ensure_ascii=False, default=str))
                ]
            }
        except Exception as exc:
            return _error_reply(exc, question)

    return {
        "runnable": RunnableLambda(run_task, name="ask_metrics_subagent"),
        "description": _database_summary(config),
    }
