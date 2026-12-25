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
"""Report each model call's token usage to the client as a ``CUSTOM name="token_usage"`` event.

Attached to the root execution's model calls; all entry shapes share one
event contract:

- Default root graph / manifest entry: ``UsageReportingMiddleware`` in the
  middleware stack (wraps the main-loop model calls only).
- compiled entry: the plugin factory's Runnable owns its own graph, and the
  host cannot mount middleware inside it, so ``UsageReportingCallback`` rides
  the root wrapper (callbacks propagate into the subtree with the run, same
  mechanism as the tracer).

Subagent CUSTOM events are routed aside by clients on ``subagentRunId`` in
attributed mode and never reach the root accumulator, so emitting them is
pointless; subagent usage is covered by trace records (terminal
reconciliation). The events are incremental estimates during a run — Web/TUI
frontends already have accumulators for them; authoritative numbers for task
records still come from the trace file (``LiveRun.traceRecord``). The callback
shape cannot distinguish main-loop model calls from tool-internal ones on an
arbitrary Runnable, so its estimate may overcount; terminal reconciliation
corrects it.
"""

import logging
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.callbacks import (
    BaseCallbackHandler,
    adispatch_custom_event,
    dispatch_custom_event,
)

logger = logging.getLogger(__name__)

_EVENT_NAME = "token_usage"
_LOG_EMIT_FAILED = "token_usage event dispatch failed; ignoring"


def _payload_for(message: Any, ordinal: int) -> dict[str, Any] | None:
    """Turn one message carrying ``usage_metadata`` into an event payload; None without usage."""
    usage = getattr(message, "usage_metadata", None)
    if not isinstance(usage, dict):
        return None
    model = getattr(message, "response_metadata", None)
    model_name = model.get("model_name") or model.get("model") if isinstance(model, dict) else None
    payload: dict[str, Any] = {
        "input_tokens": usage.get("input_tokens", 0),
        "output_tokens": usage.get("output_tokens", 0),
        "total_tokens": usage.get("total_tokens", 0),
        "step_number": ordinal,
    }
    if isinstance(model_name, str) and model_name:
        payload["model"] = model_name
    return payload


def _emit_sync(payload: dict[str, Any]) -> None:
    try:
        dispatch_custom_event(_EVENT_NAME, payload)
    except Exception:
        # The event is a best-effort live estimate; skip silently when no
        # callback context is available.
        logger.debug(_LOG_EMIT_FAILED)


async def _emit_async(payload: dict[str, Any]) -> None:
    try:
        await adispatch_custom_event(_EVENT_NAME, payload)
    except Exception:
        # The event is a best-effort live estimate; skip silently when no
        # callback context is available.
        logger.debug(_LOG_EMIT_FAILED)


class UsageReportingMiddleware(AgentMiddleware):
    """Emit one incremental usage event per model response carrying ``usage_metadata``.

    ``step_number`` is a per-instance monotonically increasing event ordinal:
    one call may return several messages with usage, and each gets its own
    number so the frontend dedup key (``step_number|input|output``) is unique
    per event — equal-valued messages are not mistaken for duplicate delivery.
    """

    def __init__(self) -> None:
        self._ordinal = 0

    def _payload(self, message: Any) -> dict[str, Any] | None:
        # Event-level ordinal: each message with usage in one call gets its
        # own number; a shared one would make the frontend's
        # step|input|output dedup key collide between equal-valued events and
        # lose counts. Messages without usage consume no ordinal (historic
        # behavior).
        payload = _payload_for(message, self._ordinal + 1)
        if payload is not None:
            self._ordinal += 1
        return payload

    def wrap_model_call(self, request, handler):
        response = handler(request)
        for message in getattr(response, "result", ()) or ():
            payload = self._payload(message)
            if payload is not None:
                _emit_sync(payload)
        return response

    async def awrap_model_call(self, request, handler):
        response = await handler(request)
        for message in getattr(response, "result", ()) or ():
            payload = self._payload(message)
            if payload is not None:
                await _emit_async(payload)
        return response


class UsageReportingCallback(BaseCallbackHandler):
    """Usage reporting for compiled entries: the callback-shaped ``UsageReportingMiddleware``.

    The compiled entry's Runnable is built by a plugin factory and owns its own
    graph, so the host cannot mount middleware inside it; this callback rides
    the root wrapper (``build_entry_graph``'s ``with_config(callbacks=[...])``,
    same layer as the tracer, propagating into the subtree with the run) and
    reads final messages' ``usage_metadata`` from ``on_llm_end`` (the chat
    model's terminal callback is ``on_llm_end``, carrying an LLMResult). The
    ordinal semantics match the middleware shape (monotonic per instance; the
    frontend dedup key depends on it).
    """

    run_inline = True

    def __init__(self) -> None:
        self._ordinal = 0

    async def on_llm_end(self, response, **kwargs) -> None:
        for generations in getattr(response, "generations", None) or ():
            for generation in generations or ():
                payload = _payload_for(getattr(generation, "message", None), self._ordinal + 1)
                if payload is not None:
                    self._ordinal += 1
                    await _emit_async(payload)
        return None
