"""Apply one per-table budget to enumerations and sample values from table-columns-info."""

import json
import logging
import secrets
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)
ENUM_VALUES_MAX_LENGTH = 500


def enum_values_limit(context) -> int:
    """Return zero only when the user explicitly disables enumerations."""
    config = context.get_plugin_config("de-agent").get("metadata_recall", {})
    if not isinstance(config, Mapping):
        logger.warning(
            "Invalid metadata_recall type %s, expected a mapping; using enabled=true, limit=%d",
            type(config).__name__,
            ENUM_VALUES_MAX_LENGTH,
        )
        return ENUM_VALUES_MAX_LENGTH

    enabled = config.get("enum_values_enabled")
    if isinstance(enabled, str):
        enabled = {"true": True, "false": False}.get(enabled.strip().lower(), enabled)
    if enabled is False:
        return 0
    if enabled is not True and enabled is not None:
        logger.warning("Invalid enum_values_enabled %r, using true", enabled)

    raw = config.get("enum_values_max_length", ENUM_VALUES_MAX_LENGTH)
    limit = raw
    if isinstance(raw, str) and raw.strip().isdecimal():
        try:
            limit = int(raw)
        except ValueError:  # Exceeds Python's integer string conversion limit.
            limit = None
    if type(limit) is not int or limit <= 0:
        logger.warning("Invalid enum_values_max_length %r, using %d", raw, ENUM_VALUES_MAX_LENGTH)
        return ENUM_VALUES_MAX_LENGTH
    return limit


def enum_entry_json(entry):
    """Keep each entry on one physical line, including for Unicode line separators."""
    text = json.dumps(entry, ensure_ascii=False, sort_keys=True)
    return (
        text.replace("\u0085", "\\u0085").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    )


def schema_columns(payload, *, inline: bool, verified=None):
    """Expose examples as enumerations and keep value_description as distinct sample data."""
    if not isinstance(payload, dict):
        return payload
    columns = payload.copy()
    for name, info in payload.items():
        if not isinstance(info, dict) or (
            "examples" not in info and "value_description" not in info
        ):
            continue
        column = info.copy()
        examples = column.pop("examples", None)
        if not inline:
            column.pop("value_description", None)
            # IR keeps the latest schema per table. Recheck cited rows after any refresh.
            if examples and verified and name in verified:
                keys = verified[name].copy()
                entries = examples if isinstance(examples, list) else [examples]
                matches = [entry for entry in entries if enum_entry_json(entry) in keys]
                if matches:
                    column["enum_values"] = matches
        elif examples:
            column["enum_values"] = examples
        columns[name] = column
    return columns


def _sample_length(value) -> int:
    # Count preformatted text without adding the dump's JSON quotes.
    if isinstance(value, str):
        return len(value)
    return len(json.dumps(value, ensure_ascii=False)) if value is not None else 0


_HEADER = (
    "表 {table} 列枚举值和取值样例（序列化总长 {total} 字符，超出内联阈值 {limit}）",
    "生成时间：{now}",
    "按列分段，每行一条 JSON 枚举。字符串整体是原值，只有对象的 description 字段表示含义。标注为取值样例的行不代表完整枚举。",
    "",
)


def _columns(payload):
    for name, info in payload.items():
        if not isinstance(info, dict):
            continue
        values = info.get("examples") or []
        samples = info.get("value_description")
        if isinstance(samples, (str, list, dict)) and not samples:
            samples = None
        if values or samples is not None:
            yield name, info.get("value_type", ""), values, samples


def _body(table, columns):
    """Use the same rendering for writes and for verifying paginated read_file results."""
    for name, value_type, values, samples in columns:
        yield f"[{name.removeprefix(table + '.')} ({value_type})]", None, None
        entries = values if isinstance(values, list) else [values]
        for entry in entries:
            yield enum_entry_json(entry), name, entry
        if samples is not None:
            yield f"  取值样例：{enum_entry_json(samples)}", None, None
        yield "", None, None


def observed_enums(table, payload, observed):
    """Identify complete enum rows seen by the child, even on a page without a column header."""
    offset = len(_HEADER)
    for line, name, entry in _body(table, _columns(payload)):
        if name is not None and observed.get(offset) == line:
            yield name, line, entry
        offset += 1 + line.count("\n")


def offload_enum_values(
    outputs: Path, table: str, payload: dict, limit: int
) -> tuple[Path, int] | None:
    """Write a single, readable file for a validated db.table if the entire table exceeds budget."""
    if not isinstance(payload, dict):
        return None
    columns = list(_columns(payload))
    total = sum(
        (len(json.dumps(values, ensure_ascii=False)) if values else 0) + _sample_length(samples)
        for _, _, values, samples in columns
    )
    if total <= limit:
        return None

    now = datetime.now(UTC).isoformat()
    lines = [line.format(table=table, total=total, limit=limit, now=now) for line in _HEADER]
    lines.extend(line for line, _, _ in _body(table, columns))

    path = (
        outputs
        / "metadata"
        / f"get_table_schema_enum_values_{table.replace('.', '_')}_{secrets.token_hex(4)}.txt"
    )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as stream:
            stream.write("\n".join(lines))
    except OSError:
        logger.warning(
            "Failed to write column enumerations for %s, returning inline", table, exc_info=True
        )
        return None
    return path, total
