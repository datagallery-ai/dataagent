"""Split one HITL question into sub-asks and verify answer coverage."""

from __future__ import annotations

import re

_SPLIT_RE = re.compile(r"(?:\r?\n)\s*(?:\d+[.、)]|[-*•])\s+|；|;|[？?]|\r?\n+")
_MARKER_RE = re.compile(r"^\s*(?:\d+[.、)]|[-*•])\s*")
_SEMANTIC_ASK_RE = re.compile(
    r"是否|请|如何|怎么|哪个|哪几|多少|需要|确认|口径|列数|列名|字段|源表|"
    r"时间窗口|去重|过滤|粒度|主键|输出|候选|还是|能否|要不要"
)


def _clean(part: str) -> str:
    return _MARKER_RE.sub("", part or "").strip(" \t？?。；;，,：:")


def split_subasks(question: str) -> list[str]:
    """Split multi-ask questions into ordered, non-empty parts."""
    if not question:
        return []
    parts = [_clean(part) for part in _SPLIT_RE.split(question)]
    parts = [part for part in parts if len(part) >= 2]
    return parts if len(parts) > 1 else []


def _tokens(text: str) -> set[str]:
    lowered = (text or "").lower()
    tokens = set(re.findall(r"[a-z][a-z0-9_]{2,}", lowered))
    for run in re.findall(r"[\u4e00-\u9fff]{2,}", lowered):
        tokens.update(run[index : index + 2] for index in range(len(run) - 1))
    return tokens


def _has_semantic_ask(part: str) -> bool:
    return bool(_SEMANTIC_ASK_RE.search(part or ""))


def missing_subasks(question: str, answer: str) -> list[str]:
    """Return semantic sub-asks the answer never addressed."""
    parts = [part for part in split_subasks(question) if _has_semantic_ask(part)]
    # Coverage only applies to genuine multi-ask questions; a single ask is
    # already answered even when wording does not echo the question.
    if len(parts) < 2:
        return []
    answer_tokens = _tokens(answer)
    return [part for part in parts if not (_tokens(part) & answer_tokens)]


def ensure_subask_coverage(question: str, answer: str) -> str:
    """Append explicit coverage directives for unanswered sub-asks.

    The answer goes back to the main agent, so a missing sub-ask becomes a
    short directive rather than a silently dropped requirement.
    """
    missing = missing_subasks(question, answer)
    if not missing:
        return answer
    lines = [answer.rstrip(), "", "还需逐项回应："]
    lines.extend(f"- {part}" for part in missing)
    return "\n".join(lines)
