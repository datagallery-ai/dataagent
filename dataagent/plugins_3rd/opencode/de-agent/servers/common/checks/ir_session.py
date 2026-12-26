"""Durable per-task IR session timeline.

The legacy spike used the host's LLM to classify "continue/new" and then kept a
versioned snapshot.  A hook cannot call a model, so this module keeps the part
that survives process boundaries: the ordered user queries and the HITL answers
recorded in ``state/hitl.json``.  The prompt hook injects that timeline as
business context, and the main agent still decides whether to continue a task
(via ``get_task_context`` / ``task-router``).

This is intentionally not a second specification: it only replays what the user
said, preserving "later edits override earlier ones".
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

from . import hitl_state

SESSION_FILE = "ir_session.json"
MAX_QUERIES = 20
MAX_FEEDBACK = 40


def session_path(workspace: Path) -> Path:
    return workspace / "state" / SESSION_FILE


def read_session(workspace: Path) -> dict:
    path = session_path(workspace)
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def write_session(workspace: Path, payload: dict) -> Path:
    path = session_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)
    return path


def record_turn(workspace: Path, query: str, *, distinct: bool = False) -> dict:
    """Append a user query once; repeated hook invocations are idempotent."""
    text = str(query or "").strip()
    state = read_session(workspace)
    queries = [str(item) for item in state.get("queries") or [] if str(item).strip()]
    if text and (distinct or not queries or queries[-1] != text):
        queries.append(text)
    if not state.get("task_id"):
        state["task_id"] = uuid.uuid4().hex
    state["version"] = 1
    state["queries"] = queries[-MAX_QUERIES:]
    state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    write_session(workspace, state)
    return state


def _answer_text(ask: dict) -> str:
    answer = ask.get("answers")
    if isinstance(answer, list):
        return "\n".join(str(item) for item in answer if str(item).strip())
    return str(answer or "").strip()


def _question_text(ask: dict) -> str:
    questions = ask.get("questions")
    if isinstance(questions, list):
        return "\n".join(str(item) for item in questions if str(item).strip())
    return str(questions or "").strip()


def sync_feedback(workspace: Path) -> dict:
    """Absorb completed HITL answers into the session timeline."""
    state = read_session(workspace)
    seen = {str(item) for item in state.get("seen_asks") or []}
    feedback = [item for item in state.get("feedback") or [] if isinstance(item, dict)]
    queries = [str(item) for item in state.get("queries") or []]
    hitl = hitl_state.read_state(workspace)
    changed = False
    for ask in hitl.get("asks") or []:
        if not isinstance(ask, dict):
            continue
        key = str(ask.get("seq") or ask.get("asked_at") or "")
        answer = _answer_text(ask)
        if (
            ask.get("auto")
            or (ask.get("purpose") in ("final", "caliber") and ask.get("accepted"))
            or not key
            or not answer
            or key in seen
        ):
            continue
        feedback.append(
            {
                "seq": ask.get("seq"),
                "query_index": len(queries),
                "question": _question_text(ask),
                "content": answer,
                "auto": bool(ask.get("auto")),
                "action": str(ask.get("action") or ""),
            }
        )
        seen.add(key)
        changed = True
    if changed:
        state["feedback"] = feedback[-MAX_FEEDBACK:]
        state["seen_asks"] = sorted(seen)
        state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        write_session(workspace, state)
    return state


def relation(state: dict) -> str:
    """Best-effort relation signal; never claims inheritance without evidence."""
    if len(state.get("queries") or []) <= 1:
        return "new"
    return "continue"


def context(workspace: Path, *, current_query: str = "") -> str:
    """Render the requirement timeline for the main prompt."""
    state = sync_feedback(workspace)
    if current_query:
        state = record_turn(workspace, current_query)
    queries = [str(item) for item in state.get("queries") or []]
    feedback = [item for item in state.get("feedback") or [] if isinstance(item, dict)]
    if not queries and not feedback:
        return ""
    parts = [
        "【本轮任务业务上下文】",
        "以下是任务原话与用户答复的整理，不是新增要求；后续修改/撤销优先，未修改的要求保留。",
    ]
    for index, query in enumerate(queries, 1):
        parts.append(f"历史任务原话 {index}：{query}")
        for item in feedback:
            if item.get("query_index") == index:
                content = str(item.get("content") or "").strip()
                if content:
                    parts.append(f"该轮用户答复：{content}")
    if current_query and (not queries or queries[-1] != current_query.strip()):
        parts.append("本轮用户原话：" + current_query.strip())
    parts.append(
        "旧元数据和旧SQL仍需按当前要求核验；未确定是否沿用历史任务时，"
        "不得把历史口径默认为本轮要求。"
    )
    return "\n\n".join(parts)


def describe(workspace: Path) -> dict:
    state = read_session(workspace)
    if not state:
        return {"enabled": False}
    return {
        "enabled": True,
        "task_id": state.get("task_id"),
        "relation": relation(state),
        "queries": list(state.get("queries") or []),
        "feedback": list(state.get("feedback") or []),
        "updated_at": state.get("updated_at"),
    }
