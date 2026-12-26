"""Structural validation for DataTaskIR fields.

The template catalog is the same one the legacy spike used; it lives next to the
feature-engineering skill so the main agent can read one field at a time.  This
module checks the field envelope and its value without inferring business rules.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from ..config import plugin_root
from .ir_state import FIELD_IDS

TEMPLATE_RELATIVE = (
    Path("skills") / "feature-engineering" / "references" / "data_task_ir_templates.yaml"
)
TEMPLATE_VERSION = "1.2.0"


@lru_cache(maxsize=1)
def _catalog() -> dict:
    path = plugin_root() / TEMPLATE_RELATIVE
    if not path.is_file():
        return {}
    try:
        import yaml
    except ImportError:
        return {}
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def template_version() -> str:
    return str(_catalog().get("template_version") or TEMPLATE_VERSION)


def field_ids() -> set[str]:
    fields = _catalog().get("fields")
    if not isinstance(fields, list):
        return set()
    return {
        str(item.get("field_id"))
        for item in fields
        if isinstance(item, dict) and item.get("field_id")
    }


def _value_schema(field_id: str) -> dict | None:
    fields = _catalog().get("fields")
    if not isinstance(fields, list):
        return None
    for item in fields:
        if isinstance(item, dict) and item.get("field_id") == field_id:
            schema = item.get("value_schema")
            return schema if isinstance(schema, dict) else None
    return None


def _type_matches(expected: object, value: object) -> bool:
    names = expected if isinstance(expected, list) else [expected]
    for name in names:
        if name == "object" and isinstance(value, dict):
            return True
        if name == "array" and isinstance(value, list):
            return True
        if name == "string" and isinstance(value, str):
            return True
        if name == "integer" and isinstance(value, int) and not isinstance(value, bool):
            return True
        if name == "number" and isinstance(value, (int, float)) and not isinstance(value, bool):
            return True
        if name == "boolean" and isinstance(value, bool):
            return True
        if name == "null" and value is None:
            return True
    return False


def _validate(value: object, schema: dict, path: str, errors: list[str]) -> None:
    expected = schema.get("type")
    if expected is not None and value is not None and not _type_matches(expected, value):
        errors.append(f"{path}: 期望 {expected}，实际 {type(value).__name__}")
        return
    enum = schema.get("enum")
    if isinstance(enum, list) and value is not None and value not in enum:
        errors.append(f"{path}: {value!r} 不在枚举 {enum}")
    if isinstance(value, str):
        minimum = schema.get("minLength")
        if isinstance(minimum, int) and len(value) < minimum:
            errors.append(f"{path}: 长度小于 {minimum}")
    if isinstance(value, dict):
        properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        for key in schema.get("required") or []:
            if key not in value:
                errors.append(f"{path}.{key}: 缺少必填键")
        if schema.get("additionalProperties") is False:
            for key in value:
                if key not in properties:
                    errors.append(f"{path}.{key}: 协议外的键")
        for key, item in value.items():
            child = properties.get(key)
            if isinstance(child, dict):
                _validate(item, child, f"{path}.{key}", errors)
    if isinstance(value, list):
        items = schema.get("items")
        if isinstance(items, dict):
            for index, item in enumerate(value):
                _validate(item, items, f"{path}[{index}]", errors)


def validate_value(field_id: str, value: object) -> list[str]:
    """Return structural errors for one field value; empty means compatible."""
    schema = _value_schema(field_id)
    if schema is None or value is None:
        return []
    errors: list[str] = []
    _validate(value, schema, "value", errors)
    return errors


_ENTRY_KEYS = {"field_id", "value", "unresolved", "question", "rationale", "provenance"}


def prepare_submission(fields: dict) -> tuple[dict, dict[str, list[str]]]:
    """Wrap direct template objects before normalization can discard their keys."""
    prepared, errors = {}, {}
    for name, raw in fields.items():
        entry = dict(raw) if isinstance(raw, dict) else {"value": raw}
        if entry.get("field_id", name) != name:
            errors[name] = ["field_id 必须与外层字段名一致"]
            continue
        extra = entry.keys() - _ENTRY_KEYS
        if extra:
            keys = (_value_schema(name) or {}).get("properties", {})
            if "value" in entry or not extra <= keys.keys():
                errors[name] = [f"请将业务字段放入 {name}.value，并检查模板字段名：{sorted(extra)}"]
                continue
            entry["value"] = {k: entry.pop(k) for k in sorted(extra)}
        prepared[name] = entry
    return prepared, errors


def _has_value(value: object) -> bool:
    if isinstance(value, dict):
        return any(_has_value(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_value(v) for v in value)
    return value is not None and (not isinstance(value, str) or bool(value.strip()))


def missing_fields(fields: dict) -> list[str]:
    """Every template needs an answer, a concrete question or a reason for abstaining."""
    missing = []
    for name in FIELD_IDS:
        entry = fields.get(name) or {}
        if _has_value(entry.get("value")):
            continue
        if _has_value(entry.get("unresolved")) and _has_value(entry.get("question")):
            continue
        if not _has_value(entry.get("rationale")):
            missing.append(name)
    return missing


def has_content(fields: dict, cfg) -> bool:
    """Only accept a question-only draft when it can enter the IR question queue."""
    allow_questions = (
        cfg.hitl.enabled
        and cfg.ir_hitl_enabled
        and cfg.hitl.ir_question.enabled
        and (not cfg.non_interactive or cfg.auto_resolve)
    )
    return any(
        _has_value(entry.get("value"))
        or (
            allow_questions
            and name in cfg.hitl.ir_question.blocking_fields
            and _has_value(entry.get("unresolved"))
            and _has_value(entry.get("question"))
        )
        for name, entry in fields.items()
    )


EMPTY_DRAFT = "IR 全空。请根据需求和证据填写 fields.<字段名>.value。仅启用 IR 问答时允许只提交阻塞字段的 unresolved 和 question。"


def validate_fields(fields: dict) -> dict[str, list[str]]:
    """Validate the ``value`` of every supplied field entry."""
    result: dict[str, list[str]] = {}
    for field_id, entry in (fields or {}).items():
        value = entry.get("value") if isinstance(entry, dict) else entry
        errors = validate_value(field_id, value)
        if errors:
            result[field_id] = errors
    return result


def schema_status(fields: dict) -> dict:
    """Summarize readiness for ``read_ir`` consumers."""
    if not _catalog():
        return {
            "status": "unchecked",
            "template_version": "",
            "warnings": ["DataTaskIR template catalog is unavailable."],
        }
    by_field = validate_fields(fields)
    warnings = [f"{field_id}: {error}" for field_id, errors in by_field.items() for error in errors]
    return {
        "status": "warnings" if warnings else "ok",
        "template_version": template_version(),
        "warnings": warnings,
    }
