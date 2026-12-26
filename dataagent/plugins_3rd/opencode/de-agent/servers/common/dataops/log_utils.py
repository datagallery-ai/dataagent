"""Bound DataOps error text that crosses the agent boundary.

A failed Spark job returns an inline ``errorLog`` that is routinely hundreds of
KB.  Handing it to the agent verbatim floods the context, so this module keeps
the head and tail (the root cause is near the head, the decisive stage-failure
chain is sometimes near the tail) and drops the middle.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

_HEAD_RATIO = 0.7
DEFAULT_ERROR_MAX_CHARS = 2_000
_ERROR_FIELDS = ("error", "summary", "message", "reason")
_ERROR_LOG_FIELD = "errorLog"


def bound_text(text: Any, *, max_chars: int, label: str = "text") -> Any:
    """Cap ``text`` at ``max_chars``, keeping head and tail with a marker."""
    if not isinstance(text, str) or len(text) <= max_chars:
        return text

    head_len = int(max_chars * _HEAD_RATIO)
    tail_len = max_chars - head_len
    omitted = len(text) - max_chars
    return (
        text[:head_len]
        + f"\n\n...[{label} truncated: omitted middle {omitted} chars]...\n\n"
        + text[-tail_len:]
    )


def bound_error_fields(
    payload: dict[str, Any], *, max_chars: int = DEFAULT_ERROR_MAX_CHARS
) -> dict[str, Any]:
    """Bound the error-prose fields of ``payload`` in place and return it."""
    if not isinstance(payload, dict):
        return payload

    for key in _ERROR_FIELDS:
        if key in payload:
            payload[key] = bound_text(payload[key], max_chars=max_chars, label=key)

    if _ERROR_LOG_FIELD in payload:
        payload[_ERROR_LOG_FIELD] = bound_text(
            payload[_ERROR_LOG_FIELD], max_chars=max_chars, label=_ERROR_LOG_FIELD
        )

    logger.debug(
        "[dataops_log_utils] bounded error fields max_chars=%s keys=%s",
        max_chars,
        sorted(payload.keys()),
    )
    return payload


def bound_error_excerpt(
    text: Any, *, max_chars: int = DEFAULT_ERROR_MAX_CHARS, label: str = "error"
) -> Any:
    """Bound a single error string (used for summaries echoed across retries)."""
    return bound_text(text, max_chars=max_chars, label=label)


_MAX_CAUSE_DEPTH = 8


def _leaf_error_text(exc: BaseException) -> str:
    message = str(exc).strip()
    name = type(exc).__name__
    return f"{name}: {message}" if message else name


def describe_exception(exc: BaseException, *, _depth: int = 0) -> str:
    """Render ``exc`` with the real cause hidden inside ``ExceptionGroup``.

    anyio task groups (used by the MCP streamable-HTTP client) wrap the actual
    transport failure in an ``ExceptionGroup`` whose ``str()`` is only
    ``"unhandled errors in a TaskGroup (N sub-exception)"``.  Flattening the
    group keeps the root cause visible at the agent boundary.
    """
    if _depth >= _MAX_CAUSE_DEPTH:
        return _leaf_error_text(exc)

    children = getattr(exc, "exceptions", None)
    if isinstance(children, tuple) and children:
        rendered: list[str] = []
        for child in children:
            text = describe_exception(child, _depth=_depth + 1)
            if text and text not in rendered:
                rendered.append(text)
        if rendered:
            return "\n".join(rendered)

    text = _leaf_error_text(exc)
    cause = exc.__cause__ or exc.__context__
    if cause is not None and cause is not exc:
        cause_text = describe_exception(cause, _depth=_depth + 1)
        if cause_text and cause_text != text:
            return f"{text} (caused by {cause_text})"
    return text
