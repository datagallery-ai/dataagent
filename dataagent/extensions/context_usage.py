"""Observe the main model request without participating in compression or retries."""

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Annotated, NotRequired

from langchain.agents.middleware.internal_call_transformer import INTERNAL_CALL_METADATA_KEY
from langchain.agents.middleware.types import (
    AgentMiddleware,
    AgentState,
    ExtendedModelResponse,
    PrivateStateAttr,
)
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.callbacks.manager import adispatch_custom_event
from langchain_core.messages import AIMessage
from langchain_core.messages.utils import count_tokens_approximately
from langchain_core.runnables.config import ensure_config
from langgraph.types import Command

# The middleware checkpoints the sample captured by the callback for this exact attempt.
_active_sample: ContextVar[dict | None] = ContextVar("context_usage_sample", default=None)


def _main_model(metadata) -> bool:
    return metadata.get("langgraph_node") == "model" and "|" not in metadata.get(
        "langgraph_checkpoint_ns", ""
    )


class ContextUsageState(AgentState):
    _context_usage: NotRequired[Annotated[dict, PrivateStateAttr]]


class ContextUsageMiddleware(AgentMiddleware):
    """Sample the effective request after compression; checkpoint only successful calls."""

    state_schema = ContextUsageState

    def __init__(self, context_limits):
        self._context_limits = context_limits

    @contextmanager
    def _sample(self, model):
        sample = {
            **self._context_limits(model),
            "model": getattr(model, "model_name", None),
            "inputTokens": None,
            "source": "estimated",
            "compacting": False,
        }
        token = _active_sample.set(sample)
        try:
            yield sample
        finally:
            _active_sample.reset(token)

    def wrap_model_call(self, request, handler):
        if not _main_model(ensure_config()["metadata"]):
            return handler(request)
        with self._sample(request.model) as sample:
            return self._checkpoint(sample, handler(request))

    async def awrap_model_call(self, request, handler):
        metadata = ensure_config()["metadata"]
        if not _main_model(metadata):
            return await handler(request)
        with self._sample(request.model) as sample:
            result = self._checkpoint(sample, await handler(request))
        if metadata.get("dataagent_context_usage") and sample["source"] == "reported":
            await adispatch_custom_event("context_usage", sample)
        return result

    @staticmethod
    def _checkpoint(sample, response):
        reply = next((m for m in reversed(response.result) if isinstance(m, AIMessage)), None)
        if reply is not None and reply.usage_metadata:
            tokens = reply.usage_metadata.get("input_tokens")
            # ChatOpenAI normalizes a missing prompt_tokens field to zero.
            if isinstance(tokens, int) and tokens > 0:
                sample.update(inputTokens=tokens, source="reported")
        if sample["inputTokens"] is None:
            return response
        return ExtendedModelResponse(
            model_response=response, command=Command(update={"_context_usage": sample})
        )


class ContextUsageCallback(BaseCallbackHandler):
    """Capture the bound inputs of the root model for its middleware."""

    run_inline = True

    async def on_chat_model_start(
        self, serialized, messages, *, metadata=None, invocation_params=None, **kwargs
    ):
        if not _main_model(metadata or {}):
            return
        sample = _active_sample.get()
        if sample is None or INTERNAL_CALL_METADATA_KEY in metadata or "lc_source" in metadata:
            return
        sample["inputTokens"] = count_tokens_approximately(
            messages[0],
            tools=(invocation_params or {}).get("tools"),
            use_usage_metadata_scaling=True,
        )
        if metadata.get("dataagent_context_usage"):
            await adispatch_custom_event("context_usage", sample.copy())


class CompactionProgressCallback(BaseCallbackHandler):
    """Show the previous checkpoint reading while the streamed run is summarizing."""

    run_inline = True

    def __init__(self, model_name, limits):
        self.pending = {
            **limits,
            "model": model_name,
            "inputTokens": None,
            "source": "estimated",
        }

    def on_chain_start(self, serialized, inputs, *, name=None, metadata=None, **kwargs):
        if name == "model" and _main_model(metadata or {}) and isinstance(inputs, dict):
            previous = inputs.get("_context_usage")
            if (
                isinstance(previous, dict)
                and previous.get("model") == self.pending["model"]
                and (previous.get("inputTokens") or 0) > 0
            ):
                self.pending = {
                    **self.pending,
                    "inputTokens": previous["inputTokens"],
                    "source": previous["source"],
                }

    async def on_chat_model_start(self, serialized, messages, *, metadata=None, **kwargs):
        if not _main_model(metadata or {}):
            return
        if metadata.get("lc_source") == "summarization":
            await adispatch_custom_event("context_usage", {**self.pending, "compacting": True})
