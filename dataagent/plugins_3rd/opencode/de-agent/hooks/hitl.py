"""HITL hooks: force the caliber review and the final confirmation.

CodeAgent cannot open an interaction from a hook, so the hooks deny the next
step until the model has called ``AskUserQuestion`` (or explicitly recorded
that no question was needed).  This reproduces the old AgentKit policies:

* ``guard_caliber_review`` – ``CaliberReview``: one business review before SQL;
* ``guard_ir_question`` – ``IRQuestionGuard``: no NL2SQL / repair before it;
* ``guard_final_confirmation`` – ``HumanFeedbackGuard``: confirm the result.

``record_ask_user`` persists each ``AskUserQuestion`` call so the gates can see
that the user was actually asked.  Non-interactive sessions never block; they
degrade to ``pending_confirmations`` as before.
"""

from __future__ import annotations

from pathlib import Path

from servers.common.checks.hitl_auto_resolver import resolve as resolve_auto_answer
from servers.common.checks.hitl_state import (
    ask_count,
    denial_count,
    is_confirmed,
    mark_ready,
    read_state,
    record_ask,
    record_denial,
    write_state,
)
from servers.common.config import HitlConfig, load_config
from servers.common.hook_io import artifact_path, deny, workspace

_IR_FINGERPRINT = "ir_question"


def _hitl() -> HitlConfig:
    config = load_config()
    return getattr(config, "hitl", None) or HitlConfig()


def _enabled() -> bool:
    return load_config().non_interactive


def _interactive() -> bool:
    return not _enabled()


def _caliber_reason(hitl: HitlConfig, root: Path | None = None) -> str:
    fields = "、".join(hitl.ir_question.blocking_fields) or "关键业务口径"
    base = (
        "开工前口径门禁未完成：写 DDL/INSERT 或启动 "
        f"{' / '.join(hitl.ir_question.consumer_tools)} 之前，必须先调用一次 AskUserQuestion，"
        f"确认指标/特征定义、分母与人群口径、空值处理、调度依赖、枚举取值、"
        f"历史 SQL 与需求冲突等业务语义（阻塞项：{fields}；合并成一组一次问完）。"
        '问完后调用 mcp__plugin_de-agent_checks__mark_hitl_ready(stage="caliber", '
        'reason="已确认口径")。若确认没有需要用户澄清的口径，也调用该工具并写明理由。'
    )
    if root is None:
        return base
    try:
        from servers.common.checks.ir_caliber import review_reason

        return review_reason(root, base_reason=base)
    except (OSError, ValueError):
        return base


def _sql_write(payload: dict, root: Path) -> bool:
    """Return True for a Write/Edit of a workspace ``create_/insert_*.sql``."""
    if payload.get("tool_name") not in {"Write", "Edit"}:
        return False
    path, outside = artifact_path(payload, root)
    if path is None or outside:
        return False
    if path.suffix.lower() != ".sql":
        return False
    if not path.name.lower().startswith(("create_", "insert_")):
        return False
    return not path.is_relative_to(root / "state" / "nl2sql")


def _agent_target(payload: dict) -> str:
    if payload.get("tool_name") not in {"Agent", "Task"}:
        return ""
    args = payload.get("tool_input") or {}
    if not isinstance(args, dict):
        return ""
    return str(args.get("subagent_type") or "")


def auto_resolve_or_guard_ask_user(payload: dict) -> dict | None:
    """Answer ``AskUserQuestion`` automatically, or fall back to the old gate.

    Auto-resolve is orthogonal to ``interaction.non_interactive``: when both are
    on, the generated answer wins.  Any resolver failure degrades to the
    existing behavior instead of leaving the tool to block on a person.
    """
    if payload.get("tool_name") != "AskUserQuestion":
        return None
    config = load_config()
    if not getattr(config, "auto_resolve", False):
        return guard_ask_user(payload)
    root = workspace(payload, create=False)
    if not root.is_dir():
        return guard_ask_user(payload)
    try:
        result = resolve_auto_answer(payload, root, config)
    except Exception:  # noqa: BLE001 - hooks must not crash the agent
        result = None
    return result if result is not None else guard_ask_user(payload)


def guard_ask_user(payload: dict) -> dict | None:
    """Deny ``AskUserQuestion`` only in explicitly non-interactive sessions."""
    if payload.get("tool_name") != "AskUserQuestion" or not _enabled():
        return None
    return deny(
        "当前是非交互评测模式，AskUserQuestion 不可用。不要重试提问；"
        "请按最保守假设继续，并在最终交付中输出 pending_confirmations 列表，"
        "逐项写明：问题、可选值、你采用的默认假设、影响范围。"
    )


def guard_caliber_review(payload: dict) -> dict | None:
    """Block the first SQL write until the caliber review is recorded."""
    if not _interactive():
        return None
    hitl = _hitl()
    if not hitl.enabled or not hitl.caliber_review.enabled:
        return None
    root = workspace(payload, create=False)
    if not root.is_dir() or not _sql_write(payload, root):
        return None
    if is_confirmed(root, "caliber"):
        return None
    if hitl.budget > 0 and ask_count(root) >= hitl.budget:
        mark_ready(root, "caliber", "best_effort: hitl budget exhausted")
        return None
    if denial_count(root, "caliber") >= hitl.caliber_review.max_fires:
        # Bounded asking: the review budget is exhausted, continue best-effort.
        mark_ready(root, "caliber", "best_effort: caliber_review_max_fires")
        return None
    record_denial(root, "caliber")
    return deny(_caliber_reason(hitl, root))


def guard_ir_question(payload: dict) -> dict | None:
    """Block NL2SQL / check-and-repair until the caliber review is recorded."""
    if not _interactive():
        return None
    hitl = _hitl()
    if not hitl.enabled or not hitl.caliber_review.enabled:
        return None
    target = _agent_target(payload)
    if not target or not target.endswith(hitl.ir_question.consumer_tools):
        return None
    root = workspace(payload, create=False)
    if not root.is_dir():
        return None
    if is_confirmed(root, "caliber"):
        return None
    if hitl.budget > 0 and ask_count(root) >= hitl.budget:
        mark_ready(root, "caliber", "best_effort: hitl budget exhausted")
        return None
    caps = [value for value in (hitl.ir_question.budget, hitl.ir_question.max_fires) if value > 0]
    if caps and denial_count(root, "ir_question") >= min(caps):
        mark_ready(root, "caliber", "best_effort: ir_question budget exhausted")
        return None
    if hitl.ir_question.max_same_fingerprint_asks > 0 and (
        denial_count(root, "ir_question", _IR_FINGERPRINT)
        >= hitl.ir_question.max_same_fingerprint_asks
    ):
        mark_ready(root, "caliber", "best_effort: repeated ir_question denial")
        return None
    if hitl.ir_question.max_same_field_asks > 0 and (
        denial_count(root, "ir_question") >= hitl.ir_question.max_same_field_asks
    ):
        mark_ready(root, "caliber", "best_effort: ir_question field cap")
        return None
    record_denial(root, "ir_question", _IR_FINGERPRINT)
    record_denial(root, "ir_question")
    return deny(_caliber_reason(hitl, root))


def record_ask_user(payload: dict) -> dict | None:
    """Persist an ``AskUserQuestion`` call; accept only explicit confirmations for the current stage."""
    if payload.get("tool_name") != "AskUserQuestion":
        return None
    root = workspace(payload, create=False)
    if not root.is_dir():
        return None
    tool_input = payload.get("tool_input") or {}
    questions = []
    if isinstance(tool_input, dict):
        for item in tool_input.get("questions") or []:
            if isinstance(item, dict):
                text = str(item.get("question") or "").strip()
                if text:
                    questions.append(text)
    import re

    from servers.common.checks.hitl import tables
    from servers.common.checks.ir_queue import is_ir_question
    from servers.common.checks.lifecycle import turn

    call = str(payload.get("tool_use_id") or payload.get("tool_call_id") or "")
    if call and any(a.get("call_id") == call for a in read_state(root).get("asks", [])):
        return None
    reply = payload.get("tool_response")
    if isinstance(reply, dict):
        reply = reply.get("answers") or reply.get("answer") or reply.get("result")
    if not reply or not questions:
        return None
    state = record_ask(
        root,
        questions,
        reply,
        call_id=str(payload.get("tool_use_id") or payload.get("tool_call_id") or ""),
    )
    text = questions[0]
    purpose = next(
        (
            key
            for prefix, key in (
                ("【最终确认】", "final"),
                ("【口径确认】", "caliber"),
                ("【选表】", "tables"),
            )
            if text.startswith(prefix)
        ),
        "ir" if is_ir_question(text) else "general",
    )
    values = (
        list(reply.values())
        if isinstance(reply, dict)
        else reply
        if isinstance(reply, list)
        else [reply]
    )
    accepted = len(questions) == len(values) == 1 and str(values[0]).strip().lower() in {
        "确认",
        "确认通过",
        "确认交付",
        "是",
        "同意",
        "yes",
        "通过",
    }
    state["asks"][-1].update(purpose=purpose, turn_id=turn(root).get("id"), accepted=accepted)
    write_state(root, state)
    if not accepted or purpose not in ("final", "caliber"):
        state.pop("final", None)
        state.pop("caliber", None)
        write_state(root, state)
    if purpose in ("final", "caliber") and accepted:
        mark_ready(root, purpose, "用户明确确认")
    if purpose == "ir" and load_config().ir_enabled:
        from servers.common.checks.ir_queue import sync_queue

        sync_queue(root, load_config())
    if purpose == "tables":
        confirmed = tables.read_confirmed(root)
        rejected = tables.read_rejected(root)
        for value in values:
            for action, name in re.findall(
                r"(确认|恢复|拒绝|撤销)\s*[:：]?\s*([a-zA-Z_]\w*\.\w+)", str(value)
            ):
                name = name.lower()
                confirmed.pop(name, None)
                rejected = [v for v in rejected if v != name]
                if action == "拒绝":
                    rejected.append(name)
                elif action != "撤销":
                    confirmed[name] = tables._schema_columns(root, name)
        tables._write_json(tables._state_path(root, tables._CONFIRMED), confirmed)
        tables._write_json(tables._state_path(root, tables._REJECTED), rejected)
    if not accepted or purpose not in ("final", "caliber"):
        from servers.common.hook_io import additional_context

        return additional_context("已记录用户反馈，重新规划并用 read_ir 检查是否需要更新口径。")
    return None


def guard_final_confirmation(payload: dict) -> dict | None:
    """Block stopping until the finished result was confirmed by the user."""
    if payload.get("stop_hook_active") or not _interactive():
        return None
    hitl = _hitl()
    if not hitl.enabled:
        return None
    from servers.common.checks.lifecycle import turn
    from servers.common.session_paths import update_json

    root = workspace(payload, create=False)
    current = turn(root)
    if current.get("relation") not in ("continue", "new"):
        return None
    last = str(
        payload.get("last_assistant_message") or payload.get("assistant_message") or ""
    ).strip()
    if last.endswith(("?", "？")) and current.get("text_fires", 0) < 2:
        update_json(
            root / "state/turn.json", {}, lambda d: d.update(text_fires=d.get("text_fires", 0) + 1)
        )
        return {
            "decision": "block",
            "reason": "请通过 AskUserQuestion 发出末行问题并等待用户回答。",
        }
    if not hitl.final_confirmation.enabled or is_confirmed(root, "final"):
        return None
    return {
        "decision": "block",
        "reason": "用 AskUserQuestion 单独提出【最终确认】是否接受本轮结果？选项为确认、需要修改。根据真实答复继续，拒绝时重新规划。",
    }
