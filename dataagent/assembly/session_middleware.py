"""Runtime's file tool and automatic summary policies for native graphs."""

from pathlib import Path, PurePosixPath

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.summarization import DEFAULT_SUMMARY_PROMPT
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AnyMessage, ToolMessage

from dataagent.core.backends import BackendProtocol, CompositeBackend, FilesystemBackend
from dataagent.core.backends.composite import _route_for_path
from dataagent.core.backends.sandbox import BaseSandbox
from dataagent.core.middleware import FilesystemMiddleware, SummarizationMiddleware
from dataagent.core.middleware.context._message_eviction import (
    _aoffload_tool_message_content,
    _extract_text_from_message,
    _offload_tool_message_content,
)
from dataagent.core.middleware.filesystem.filesystem import (
    NUM_CHARS_PER_TOKEN,
    FsToolName,
    _tool_error,
)
from dataagent.core.middleware.summarization import compute_summarization_defaults
from dataagent.core.profiles.harness.harness_profiles import _harness_profile_for_model

# The framework HITL tool and the built-in data-qa interrupt tool return human answers.
_HUMAN_FEEDBACK_TOOLS = frozenset({"request_human_feedback", "data-qa__request_human_feedback"})


class SessionFilesystemMiddleware(FilesystemMiddleware):
    @property
    def name(self) -> str:
        # Replace the default middleware in its original graph position.
        return "FilesystemMiddleware"

    def _path_or_error(
        self, raw: str, tool_name: str, tool_call_id: str | None
    ) -> tuple[str | None, ToolMessage | None]:
        mutation = tool_name in {"write_file", "edit_file", "delete"}
        if mutation and "\x00" in raw:
            return None, _tool_error(tool_name, tool_call_id, "Error: Invalid file path.")

        cleaned, error = super()._path_or_error(raw, tool_name, tool_call_id)
        if not mutation or cleaned is None:
            return cleaned, error

        backend = self.backend
        if isinstance(backend, CompositeBackend):
            backend, _, _ = _route_for_path(
                default=backend.default, sorted_routes=backend.sorted_routes, path=cleaned
            )
        if isinstance(backend, BaseSandbox) and not PurePosixPath(raw).is_absolute():
            return None, _tool_error(
                tool_name,
                tool_call_id,
                f"Error: {tool_name} requires an absolute path in the sandbox.",
            )
        if (
            isinstance(backend, FilesystemBackend)
            and not backend.virtual_mode
            and not Path(raw).is_absolute()
        ):
            return None, _tool_error(
                tool_name,
                tool_call_id,
                f"Error: {tool_name} requires an absolute path. Use the full path under "
                f"the session output directory '{backend.cwd.as_posix()}'.",
            )
        return cleaned, None

    def _skip_tool_eviction(self, tool_name: str) -> bool:
        if tool_name in _HUMAN_FEEDBACK_TOOLS:
            return not self._human_message_token_limit_before_evict
        return super()._skip_tool_eviction(tool_name)

    def _feedback_text_to_offload(self, message: ToolMessage) -> str | None:
        # A human answer uses the input limit and keeps its original tool-call pairing.
        limit = self._human_message_token_limit_before_evict
        if not limit:
            return None
        text = _extract_text_from_message(message)
        return text if len(text) > NUM_CHARS_PER_TOKEN * limit else None

    def _process_large_message(
        self, message: ToolMessage, resolved_backend: BackendProtocol
    ) -> tuple[ToolMessage, bool]:
        if message.name not in _HUMAN_FEEDBACK_TOOLS:
            return super()._process_large_message(message, resolved_backend)
        text = self._feedback_text_to_offload(message)
        if text is None:
            return message, False
        processed = _offload_tool_message_content(
            message, text, resolved_backend, self._large_tool_results_prefix
        )
        return (message, False) if processed is None else (processed, True)

    async def _aprocess_large_message(
        self, message: ToolMessage, resolved_backend: BackendProtocol
    ) -> tuple[ToolMessage, bool]:
        if message.name not in _HUMAN_FEEDBACK_TOOLS:
            return await super()._aprocess_large_message(message, resolved_backend)
        text = self._feedback_text_to_offload(message)
        if text is None:
            return message, False
        processed = await _aoffload_tool_message_content(
            message, text, resolved_backend, self._large_tool_results_prefix
        )
        return (message, False) if processed is None else (processed, True)


class _PreparedSummary(list[AnyMessage]):
    def __init__(self, messages: list[AnyMessage], summary: str) -> None:
        super().__init__(messages)
        self.summary = summary


class _TextSummaryMiddleware(SummarizationMiddleware):
    @property
    def name(self) -> str:
        return SummarizationMiddleware.serialized_name

    def _partition_messages(
        self, conversation_messages: list[AnyMessage], cutoff_index: int
    ) -> tuple[list[AnyMessage], list[AnyMessage]]:
        older, kept = super()._partition_messages(conversation_messages, cutoff_index)
        text_only = [
            message
            if isinstance(message.content, str)
            else message.model_copy(update={"content": str(message.text)})
            for message in older
        ]
        return text_only, kept

    # Core invokes this preparation hook before either history writer. Carry the
    # completed summary with this call's message list so Core can reuse it.
    def _offload_inline_media(
        self, backend: BackendProtocol, messages: list[AnyMessage]
    ) -> tuple[list[AnyMessage], int]:
        return _PreparedSummary(messages, super()._create_summary(messages)), 0

    async def _aoffload_inline_media(
        self, backend: BackendProtocol, messages: list[AnyMessage]
    ) -> tuple[list[AnyMessage], int]:
        return _PreparedSummary(messages, await super()._acreate_summary(messages)), 0

    def _create_summary(self, messages_to_summarize: list[AnyMessage]) -> str:
        if isinstance(messages_to_summarize, _PreparedSummary):
            return messages_to_summarize.summary
        return super()._create_summary(messages_to_summarize)

    async def _acreate_summary(self, messages_to_summarize: list[AnyMessage]) -> str:
        if isinstance(messages_to_summarize, _PreparedSummary):
            return messages_to_summarize.summary
        return await super()._acreate_summary(messages_to_summarize)


def session_middleware(
    model: BaseChatModel,
    backend: CompositeBackend,
    *,
    filesystem_tools: list[FsToolName] | None = None,
) -> list[AgentMiddleware]:
    profile = _harness_profile_for_model(model, None)
    return [
        SessionFilesystemMiddleware(
            backend=backend,
            tools=filesystem_tools,
            custom_tool_descriptions=profile.tool_description_overrides
            if filesystem_tools is None
            else None,
        ),
        _TextSummaryMiddleware(
            model,
            backend=backend,
            summary_prompt=DEFAULT_SUMMARY_PROMPT,
            trim_tokens_to_summarize=None,
            **compute_summarization_defaults(model),
        ),
    ]
