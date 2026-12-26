"""File-backed HITL state shared by the prompt gate and the Stop gate.

The hooks run in separate processes, so the only shared state is on disk.  The
state tracks three things the old AgentKit HITL policies enforced:

* ``caliber`` – the pre-SQL business-caliber review happened;
* ``final`` – the user confirmed the finished result;
* ``asks`` – what was asked, for audit and for the final gate.

Writes are atomic so a crash cannot leave a half-written JSON document.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

HITL_FILE = "hitl.json"
STAGES = {"caliber", "final"}


def state_path(workspace: Path) -> Path:
    return workspace / "state" / HITL_FILE


def read_state(workspace: Path) -> dict:
    path = state_path(workspace)
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def write_state(workspace: Path, payload: dict) -> Path:
    path = state_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)
    return path


def _stage(state: dict, name: str) -> dict:
    value = state.get(name)
    return value if isinstance(value, dict) else {}


def is_confirmed(workspace: Path, stage: str) -> bool:
    if stage not in STAGES:
        raise ValueError(f"stage must be one of {sorted(STAGES)}")
    return _stage(read_state(workspace), stage).get("confirmed") is True


def has_state(workspace: Path) -> bool:
    return state_path(workspace).is_file()


def ask_count(workspace: Path) -> int:
    asks = read_state(workspace).get("asks")
    return len(asks) if isinstance(asks, list) else 0


def denial_count(workspace: Path, stage: str, fingerprint: str = "") -> int:
    denials = read_state(workspace).get("denials")
    if not isinstance(denials, dict):
        return 0
    stage_denials = denials.get(stage)
    if not isinstance(stage_denials, dict):
        return 0
    return int(stage_denials.get(fingerprint or "_", 0) or 0)


def record_denial(workspace: Path, stage: str, fingerprint: str = "") -> int:
    """Increment the denial counter for a gate; returns the new count."""
    state = read_state(workspace)
    denials = state.get("denials")
    if not isinstance(denials, dict):
        denials = {}
    stage_denials = denials.get(stage)
    if not isinstance(stage_denials, dict):
        stage_denials = {}
    key = fingerprint or "_"
    stage_denials[key] = int(stage_denials.get(key, 0) or 0) + 1
    denials[stage] = stage_denials
    state["denials"] = denials
    state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    write_state(workspace, state)
    return stage_denials[key]


def mark_ready(workspace: Path, stage: str, reason: str = "") -> dict:
    """Record that a HITL stage is complete (answered or intentionally skipped)."""
    if stage not in STAGES:
        raise ValueError(f"stage must be one of {sorted(STAGES)}")
    state = read_state(workspace)
    current = dict(_stage(state, stage))
    current.update(
        {
            "confirmed": True,
            "reason": str(reason or "").strip(),
            "confirmed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
    )
    state[stage] = current
    state["updated_at"] = current["confirmed_at"]
    write_state(workspace, state)
    return state


def record_ask(
    workspace: Path,
    questions: list[str],
    answers: object = None,
    *,
    auto: bool = False,
    source: str = "",
    reply_mode: str = "",
    question_norm: str = "",
    action: str = "",
    reserved: bool = False,
    call_id: str = "",
) -> dict:
    """Record one ``AskUserQuestion`` call.

    Hook callers classify manual answers by the question purpose and turn.

    Auto-resolver fields are optional and only written when supplied, so the
    existing human-answer records stay byte-compatible.
    """
    state = read_state(workspace)
    asks = state.get("asks")
    if not isinstance(asks, list):
        asks = []
    seq = int(state.get("ask_seq", 0) or 0) + 1
    state["ask_seq"] = seq
    record = {
        "seq": seq,
        "questions": [str(item).strip() for item in questions if str(item).strip()],
        "answers": _bounded(answers),
        "asked_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    if call_id:
        record["call_id"] = str(call_id)
    if auto or source or reply_mode or question_norm or action:
        record.update(
            {
                "auto": bool(auto),
                "source": str(source or ""),
                "reply_mode": str(reply_mode or ""),
                "question_norm": str(question_norm or ""),
                "action": str(action or ""),
                "reserved": bool(reserved),
            }
        )
    asks.append(record)
    state["asks"] = asks[-20:]
    state["updated_at"] = asks[-1]["asked_at"]
    write_state(workspace, state)
    return state


def auto_answers(workspace: Path) -> list[dict]:
    """Return only auto-resolver answer records, in ask order."""
    asks = read_state(workspace).get("asks")
    if not isinstance(asks, list):
        return []
    return [item for item in asks if isinstance(item, dict) and item.get("auto") is True]


def _bounded(value: object, limit: int = 2000) -> str:
    if value is None:
        return ""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text[:limit]
