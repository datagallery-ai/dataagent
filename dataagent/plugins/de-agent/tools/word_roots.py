"""Expose the original batch validator for manual root checks and candidate lookup."""

from langchain.tools import ToolRuntime
from pydantic import BaseModel, Field
from utils.word_root_validator import WordRootContext
from utils.word_root_validator import validate_word_roots as _validate_word_roots

from dataagent import AgentContext


class WordRootItem(BaseModel):
    """One atomic word root and its optional business description."""

    english_name: str = Field(
        min_length=1,
        description="Required single word root without underscores.",
    )
    chinese_description: str | None = Field(
        default=None,
        description="Optional Chinese business meaning of this word root.",
    )


async def validate_word_roots(
    items: list[WordRootItem],
    runtime: ToolRuntime[AgentContext],
    k: int = 5,
    llm_batch_size: int = 5,
) -> dict:
    """Validate up to 20 unique roots and return exact/regex matches or candidates.

    Each item is one atomic word root with an optional chinese_description.
    Underscores are rejected; split full table/column names and provide a
    description for each root before calling. Omit database names.
    k limits candidates per root (1-20); llm_batch_size limits unresolved roots
    per model request (1-20). Missing CSV returns validation_status=skipped,
    which is not evidence of a match. DDL file hooks run checks automatically.
    """
    try:
        normalized_items = [
            item.model_dump() if isinstance(item, WordRootItem) else item for item in items
        ]
        return await _validate_word_roots(
            normalized_items, k, llm_batch_size, _tool_context=WordRootContext(runtime.context)
        )
    except Exception as exc:
        return {"validation_status": "error", "error_msg": str(exc), "results": []}
