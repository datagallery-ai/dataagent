"""Durable hand-offs between TUI events, IR agents and consumers."""

from __future__ import annotations

import hashlib
import json
import time
from datetime import date
from uuid import uuid4

from ..config import plugin_root
from ..session_paths import _read_json, read_evidence_records, update_json, write_json
from . import hitl_state, ir_session, ir_state
from .hitl.tables import read_confirmed, read_rejected
from .ir_queue import reconcile_pending_answers
from .ir_schema import (
    EMPTY_DRAFT,
    TEMPLATE_RELATIVE,
    has_content,
    missing_fields,
    prepare_submission,
    validate_fields,
)
from .ir_semantic import collect_ir_schema_column_warnings, collect_ir_semantic_warnings


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()
    ).hexdigest()


def turn(root):
    return _read_json(root / "state/turn.json")


def begin(root, payload, prompt):
    event = (
        payload.get("prompt_id")
        or payload.get("message_id")
        or payload.get("event_id")
        or uuid4().hex
    )
    key = digest([payload.get("session_id"), event])

    def init(data):
        if data.get("id") != key:
            data.clear()
            data.update(id=key, prompt=prompt, relation="pending", started=time.time())

    return update_json(root / "state/turn.json", {}, init)


def bind(root, entry, relation):
    entry = dict(entry, relation=relation)
    write_json(root / "state/turn.json", entry)
    if relation in ("inspect", "uncertain"):
        return
    session = ir_session.read_session(root)
    if session.get("turn_id") == entry["id"]:
        return
    if relation == "new" and session:
        # Explicit workspace override: preserve previous state, never inherit it.
        archive = root / "state/archive" / uuid4().hex
        archive.mkdir(parents=True)
        for name in (
            "ir_session.json",
            "ir.json",
            "ir_fields.json",
            "ir_last_good.json",
            "hitl.json",
            "confirmed_tables.json",
            "rejected_tables.json",
            "evidence.json",
            "ir_snapshot.json",
            "ir_versions",
            "artifacts.json",
            "quality_reviews",
            "quality_review.json",
            "dataops_budget.json",
            "candidates.json",
            "validation_budget",
            "repair_budget",
            ".semantic",
        ):
            path = root / name if name == ".semantic" else root / "state" / name
            if path.exists():
                path.rename(archive / name)
    session = ir_session.record_turn(root, entry["prompt"], distinct=True)
    session["turn_id"] = entry["id"]
    ir_session.write_session(root, session)
    state = hitl_state.read_state(root)
    state.pop("final", None)
    state.pop("caliber", None)
    state.pop("denials", None)
    hitl_state.write_state(root, state)
    (root / "state/last_user_prompt.txt").write_text(entry["prompt"], encoding="utf-8")


def fingerprint(cfg):
    return digest(
        [
            cfg.ir_policy,
            cfg.semantic.base_url,
            *(
                hashlib.sha256((plugin_root() / p).read_bytes()).hexdigest()
                for p in (TEMPLATE_RELATIVE, "prompts/main.md")
            ),
        ]
    )


def evidence(root, cfg):
    ttl = int(cfg.ir_policy.get("evidence_ttl_seconds", 86400))
    latest = {}
    for record in read_evidence_records(root):
        if ttl > 0 and time.time() - record.get("recorded_at_ns", 0) / 1e9 >= ttl:
            continue
        key = digest([record["kind"], record.get("query")])
        # Re-reading the same payload must not keep evidence fresh forever or
        # invalidate the extraction token on every metadata call.
        if key not in latest or latest[key].get("payload") != record.get("payload"):
            latest[key] = record
    return list(latest.values())


def snapshot(root):
    return _read_json(root / "state/ir_snapshot.json")


def inputs(root, cfg):
    current = turn(root)
    session = ir_session.sync_feedback(root)
    records = evidence(root, cfg)
    context = [
        session.get("task_id"),
        session.get("queries"),
        session.get("feedback"),
        read_confirmed(root),
        read_rejected(root),
        str(date.today()),
        fingerprint(cfg),
    ]
    if not cfg.ir_policy.get("multi_turn", True):
        context.append(current.get("id"))
    return (
        digest(context),
        {r["source"]: digest(r) for r in records},
        min((r["recorded_at_ns"] for r in records), default=None),
    )


def refresh(
    root, cfg, *, operation="", fields=None, review=None, error="", source="", replace=False
):
    """Only reviewed drafts may replace the public fields. Every transition has a fresh token."""
    if not cfg.ir_enabled:
        return {"status": "disabled", "ok": True}
    if (fields is not None or review is not None or error) and not operation:
        return dict(status="missing_operation_id", ok=False, next="read_ir")
    for key, choices in {
        "failure_policy": ("strict", "fallback_without_ir"),
        "consistency_policy": ("warn", "enforce"),
        "semantic_check_policy": ("warn", "enforce"),
        "refresh_policy": ("eager", "on_consume"),
    }.items():
        if key in cfg.ir_policy and cfg.ir_policy[key] not in choices:
            return dict(status="blocked", ok=False, error="无效的 DataTaskIR 配置 " + key)
    current = turn(root)
    if current.get("relation") in ("pending", "inspect", "uncertain"):
        return {
            "ok": False,
            "status": current["relation"],
            "next": "请先确定任务关系。只读查看不能更新或消费历史 IR。",
        }
    result = {}

    def advance(data):
        ctx, refs, oldest = inputs(root, cfg)
        signature = digest([ctx, refs])
        policy = cfg.ir_policy
        # Old clients could commit just the first field. Preserve partial work only
        # when it still belongs to these exact inputs; never publish it as complete.
        existing = data.get("fields", {})
        incomplete = data.get("status") in ("review", "committed", "repair") and (
            not has_content(existing, cfg) or bool(missing_fields(existing))
        )
        if data.get("signature") != signature or incomplete:
            if operation:
                result.update(ok=False, status="stale", next="read_ir")
                return
            ttl = int(policy.get("evidence_ttl_seconds", 86400))
            previous = data.get("oldest_ns")
            eligible = (
                not incomplete
                and data.get("status") == "committed"
                and data.get("fingerprint") == fingerprint(cfg)
                and (not previous or ttl <= 0 or time.time() - previous / 1e9 < ttl)
                and (policy.get("multi_turn", True) or data.get("turn") == current.get("id"))
            )
            reuse = (
                eligible
                and policy.get("semantic_field_reuse")
                and ctx == data.get("context")
                and not data.get("warnings")
                and data.get("refs", {}).items() <= refs.items()
            )
            resume = (
                existing
                if incomplete and data.get("signature") == signature and has_content(existing, cfg)
                else {}
            )
            parent = data.get("revision")
            prior = data.get("fields", {}) if eligible else {}
            if not eligible:
                ir_state.last_good_path(root).unlink(missing_ok=True)
            data.clear()
            data.update(
                status="extract",
                revision=parent or 0,
                operation_id=uuid4().hex,
                signature=signature,
                context=ctx,
                refs=refs,
                oldest_ns=oldest,
                fingerprint=fingerprint(cfg),
                turn=current.get("id"),
                prior=prior,
                fields=prior if reuse else resume,
                reuse=bool(reuse),
                repairs=0,
            )
            ir_state.write_fields(root, {}, replace=True)
        if operation and operation != data["operation_id"]:
            if operation != data.get("last_operation") or data.get("last_submission") != digest(
                [fields, review, error]
            ):
                result.update(ok=False, status="stale", next="read_ir")
                return
        elif operation:
            phase = data["status"]
            draft = dict(data.get("fields", {}))
            failure = error
            if failure and phase not in ("extract", "repair", "review"):
                result.update(ok=False, status="invalid_transition")
                return
            if not failure and phase in ("extract", "repair") and fields:
                if set(fields) - set(ir_state.FIELD_IDS) or (
                    phase == "repair" and not set(fields) <= set(data["affected"])
                ):
                    result.update(ok=False, status="invalid_fields")
                    return
                if replace and phase == "extract":
                    draft = {}
                prepared, errors = prepare_submission(fields)
                if errors:
                    result.update(ok=False, status="schema_invalid", errors=errors)
                    return
                normalized = ir_state.normalize_fields(prepared)
                for field in normalized.values():
                    field["provenance"] = field.get("provenance") or source
                draft.update(normalized)
                invalid = {k: v for k, v in validate_fields(draft).items() if v}
                if not invalid and not has_content(draft, cfg):
                    invalid["fields"] = [EMPTY_DRAFT]
                missing = missing_fields(draft)
                if phase == "repair" and missing:
                    invalid["fields"] = ["修复后缺少字段值或留空依据：" + ", ".join(missing)]
                if invalid:
                    result.update(ok=False, status="schema_invalid", errors=invalid)
                    return
                if phase == "repair" and all(
                    all(
                        draft[k].get(name) == data["fields"].get(k, {}).get(name)
                        for name in ("value", "unresolved")
                    )
                    for k in fields
                ):
                    failure = "修复未改变字段值或未决项"
                data.update(status="extract" if missing else "review", fields=draft, source=source)
            elif not failure and phase == "review" and isinstance(review, list):
                if not all(
                    isinstance(i, dict) and i.get("reason") and i.get("field") in ir_state.FIELD_IDS
                    for i in review
                ):
                    result.update(ok=False, status="invalid_review")
                    return
                semantic = collect_ir_semantic_warnings(draft, user_query=current.get("prompt", ""))
                schema = {
                    rec["query"]: {n.split(".")[-1] for n in rec["payload"]}
                    for rec in evidence(root, cfg)
                    if rec["kind"] == "schema" and isinstance(rec.get("payload"), dict)
                }
                semantic += collect_ir_schema_column_warnings(draft, schema)
                affected = (
                    {i["field"] for i in review}
                    if policy.get("consistency_policy") == "enforce"
                    else set()
                )
                if semantic and policy.get("semantic_check_policy") == "enforce":
                    affected.update(k for k in draft if any(k in str(w) for w in semantic))
                    if not affected:
                        failure = "语义冲突无法定位"
                data.update(warnings=semantic + review, affected=sorted(affected))
                if affected:
                    if data["repairs"]:
                        failure = "定向修复后仍有冲突"
                    data.update(status="repair", repairs=1)
                elif not failure:
                    data.update(
                        status="committed", parent=data["revision"], revision=data["revision"] + 1
                    )
                    ir_state.write_fields(root, draft, replace=True, source=data.get("source", ""))
                    reconcile_pending_answers(root)
            elif not failure:
                result.update(ok=False, status="invalid_transition", next="read_ir")
                return
            if failure:
                ir_state.last_good_path(root).unlink(missing_ok=True)
                data.update(
                    status="blocked"
                    if policy.get("failure_policy") == "strict"
                    else "fallback_without_ir",
                    error=failure,
                    fields={},
                )
                ir_state.write_fields(root, {}, replace=True)
            data.update(
                last_operation=operation,
                last_submission=digest([fields, review, error]),
                operation_id=uuid4().hex,
            )
            if data["status"] == "committed":
                write_json(root / "state/ir_versions" / f"{data['revision']}.json", data)
        phase = data["status"]
        if phase in ("committed", "fallback_without_ir"):
            raw = ir_state.read_state(root)
            if raw and raw.pop("ir_dirty", False):
                ir_state.write_state(root, raw)
        result.update(
            ok=phase in ("committed", "fallback_without_ir"),
            status=phase,
            revision=data["revision"],
        )
        if phase in ("extract", "repair", "review"):
            result.update(
                operation_id=data["operation_id"],
                fields=data["fields"],
                missing_fields=missing_fields(data["fields"]),
                prior=data["prior"],
                reuse=data["reuse"],
                evidence=list(refs),
                context=ir_session.context(root),
                affected=data.get("affected", []),
                next="ir-review" if phase == "review" else "ir-extract",
            )
            if phase == "extract" and result["missing_fields"]:
                result["instruction"] = (
                    "按 missing_fields 继续提取，用最新 operation_id 补交，replace=false。"
                    "未涉及的字段填写 value=null 和具体 rationale。返回 review 后再委派复核。"
                )
        for key in ("error", "warnings"):
            if key in data:
                result[key] = data[key]

    update_json(root / "state/ir_snapshot.json", {}, advance)
    return result


def instruction(out):
    return f"DataTaskIR {out['status']}。调用 read_ir，按 next 委派 {out.get('next', '对应子 Agent')}，完成后重试。{out.get('error', '')}"


def key_candidates(root, cfg):
    if not cfg.ir_enabled or refresh(root, cfg)["status"] != "committed":
        return []
    fields = snapshot(root)["fields"]
    identity = fields.get("identity", {}).get("value") or {}

    def names(items):
        result = []
        for item in items or []:
            ref = item.get("field_ref") if isinstance(item, dict) else item
            if isinstance(ref, str):
                result.append(ref.split(".")[-1].strip(chr(96)))
        return result

    def grains(v):
        if isinstance(v, dict):
            for key, item in v.items():
                if key == "grain" and isinstance(item, list):
                    yield from names(item)
                else:
                    yield from grains(item)
        if isinstance(v, list):
            for item in v:
                yield from grains(item)

    keys = names(identity.get("components"))
    grain = list(dict.fromkeys(grains(fields.get("output_features", {}).get("value"))))
    return [list(dict.fromkeys(keys + grain)), grain, keys]
