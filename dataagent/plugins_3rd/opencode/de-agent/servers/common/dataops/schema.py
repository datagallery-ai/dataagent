"""Resolve the columns of a table from DDL, semantic metadata or user input.

Data-quality validation does not require an INSERT statement.  Columns can come
from three sources, in priority order:

1. **User fields** (``fields=[...]``) — the user is looking at the real table;
   this is the only source that works when metadata has not caught up.
2. **User DDL** — carries names *and* types (types decide the null test).
3. **Semantic metadata** — the platform's authoritative column list, and the
   only source that can also supply primary-key markers.

All three converge on ``(fields, {field: lowercase_type}, primary_keys, source)``.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from typing import Any

from servers.common.checks.dataops_quality import parse_ddl_column_types

logger = logging.getLogger(__name__)

DEFAULT_EXCLUDE_FIELDS = frozenset(
    {
        "pt_d",
        "pt",
        "pt_h",
        "create_time",
        "update_time",
        "modify_time",
        "id",
        "uuid",
        "udid",
        "guid",
        "row_key",
    }
)

_CREATE_TABLE_RE = re.compile(
    r"\bCREATE\s+(?:EXTERNAL\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"([`\w.-]+(?:\.[`\w.-]+)?)",
    re.IGNORECASE,
)
_QUALIFIED_TABLE_RE = re.compile(
    r"\bCREATE\s+(?:EXTERNAL\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"([`\w.-]+(?:\.[`\w.-]+)+)",
    re.IGNORECASE,
)
_SAFE_COLUMN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MAX_USER_FIELDS = 500
_SEMANTIC_PRIMARY_KEY_KEYS = ("is_primary_key", "isPrimaryKey", "primary_key", "is_pk")


class SchemaResolutionError(RuntimeError):
    """Column resolution failed; the message is directly displayable."""


class UserFieldError(ValueError):
    """User-supplied fields are invalid; the message is directly displayable."""


def _strip_comments(sql: str) -> str:
    text = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    return re.sub(r"--[^\n]*", " ", text)


def looks_like_ddl(sql: str) -> bool:
    """Whether ``sql`` looks like a CREATE TABLE statement (bare names allowed)."""
    if not sql:
        return False
    return bool(_CREATE_TABLE_RE.search(_strip_comments(sql)))


def _strip_quotes(ref: str) -> str:
    return ".".join(part.strip().strip("`").strip('"').strip("'") for part in ref.split("."))


def extract_ddl_target_table(ddl_sql: str) -> str | None:
    """Extract a **qualified** ``db.table`` from DDL (used for direct-table mode)."""
    if not ddl_sql:
        return None
    match = _QUALIFIED_TABLE_RE.search(_strip_comments(ddl_sql))
    if not match:
        return None
    ref = _strip_quotes(match.group(1))
    return ref or None


def extract_ddl_table_ref(ddl_sql: str) -> str | None:
    """Extract a table name from DDL, **bare names included**.

    Used to pair a workspace DDL with a target table; delivered DDL often omits
    the database prefix while the DML uses ``db.table``.
    """
    if not ddl_sql:
        return None
    match = _CREATE_TABLE_RE.search(_strip_comments(ddl_sql))
    if not match:
        return None
    ref = _strip_quotes(match.group(1))
    return ref or None


def parse_ddl_columns(ddl_sql: str) -> tuple[list[str], dict[str, str]]:
    """Return ``(fields, {field: lowercase type})`` from a Hive DDL."""
    column_types = parse_ddl_column_types(ddl_sql)
    return list(column_types.keys()), column_types


def _normalize_type(raw: Any) -> str:
    """Normalize ``value_type``; ``varchar``/``char`` collapse to ``string``."""
    text = str(raw or "").strip().lower()
    if not text:
        return ""
    if text.startswith(("string", "varchar", "char")):
        return "string"
    return text


def fetch_semantic_columns(
    table_name: str,
    *,
    client: Any,
) -> tuple[list[str], dict[str, str]]:
    """Read column metadata from semantic-service.

    Raises:
        SchemaResolutionError: service unavailable / table absent / no columns.
    """
    if not table_name:
        raise SchemaResolutionError("未提供表名。")
    if client is None:
        raise SchemaResolutionError("semantic-service 未配置或不可用。")

    try:
        raw = client.get_table_columns_info(table_name, limit=1000)
    except Exception as exc:  # noqa: BLE001
        raise SchemaResolutionError(f"查询表 `{table_name}` 的字段元数据失败：{exc}") from exc

    if not isinstance(raw, dict) or not raw:
        raise SchemaResolutionError(f"表 `{table_name}` 在元数据中不存在或没有字段。")

    fields: list[str] = []
    column_types: dict[str, str] = {}
    try:
        for full_name, meta in raw.items():
            if not isinstance(meta, dict):
                continue
            column = str(full_name).strip().split(".")[-1].strip().strip("`")
            if not column:
                continue
            fields.append(column)
            column_types[column] = _normalize_type(meta.get("value_type"))
    except Exception as exc:  # noqa: BLE001
        raise SchemaResolutionError(f"解析表 `{table_name}` 的字段元数据失败：{exc}") from exc

    if not fields:
        raise SchemaResolutionError(f"表 `{table_name}` 在元数据中不存在或没有字段。")
    return fields, column_types


def _is_primary_key_meta(meta: dict[str, Any]) -> bool:
    """Whether this column is marked primary key (explicit truthy values only)."""
    for key in _SEMANTIC_PRIMARY_KEY_KEYS:
        if key not in meta:
            continue
        value = meta.get(key)
        if isinstance(value, bool):
            if value:
                return True
            continue
        if isinstance(value, str):
            if value.strip().lower() in {"true", "1", "yes"}:
                return True
            continue
        if isinstance(value, (int, float)):
            if value:
                return True
            continue
    return False


def fetch_semantic_columns_and_primary_keys(
    table_name: str,
    *,
    client: Any,
) -> tuple[list[str], dict[str, str], tuple[str, ...]]:
    """Read columns, types and primary-key markers in one request."""
    if not table_name:
        raise SchemaResolutionError("未提供表名。")
    if client is None:
        raise SchemaResolutionError("semantic-service 未配置或不可用。")

    try:
        raw = client.get_table_columns_info(table_name, limit=1000)
    except Exception as exc:  # noqa: BLE001
        raise SchemaResolutionError(f"查询表 `{table_name}` 的字段元数据失败：{exc}") from exc

    if not isinstance(raw, dict) or not raw:
        raise SchemaResolutionError(f"表 `{table_name}` 在元数据中不存在或没有字段。")

    fields: list[str] = []
    column_types: dict[str, str] = {}
    primary_keys: list[str] = []
    try:
        for full_name, meta in raw.items():
            if not isinstance(meta, dict):
                continue
            column = str(full_name).strip().split(".")[-1].strip().strip("`")
            if not column:
                continue
            fields.append(column)
            column_types[column] = _normalize_type(meta.get("value_type"))
            if _is_primary_key_meta(meta) and column not in primary_keys:
                primary_keys.append(column)
    except Exception as exc:  # noqa: BLE001
        raise SchemaResolutionError(f"解析表 `{table_name}` 的字段元数据失败：{exc}") from exc

    if not fields:
        raise SchemaResolutionError(f"表 `{table_name}` 在元数据中不存在或没有字段。")
    return fields, column_types, tuple(primary_keys)


def fetch_semantic_primary_key_columns(table_name: str, *, client: Any) -> tuple[str, ...]:
    """Best-effort primary-key lookup; never raises."""
    try:
        _fields, _types, primary_keys = fetch_semantic_columns_and_primary_keys(
            table_name, client=client
        )
    except SchemaResolutionError:
        return ()
    except Exception as exc:  # noqa: BLE001
        logger.debug("[dataops.schema] semantic primary key lookup failed: %r", exc)
        return ()
    return primary_keys


def exclude_columns(
    fields: list[str],
    exclude_fields: frozenset[str] = DEFAULT_EXCLUDE_FIELDS,
) -> list[str]:
    """Drop partition/timestamp/id columns (case-insensitive)."""
    excluded = {str(name).lower() for name in exclude_fields}
    return [name for name in fields if str(name).lower() not in excluded]


def validate_user_fields(fields: Any) -> list[str]:
    """Validate and normalize user-supplied field names.

    Accepts a list or a comma/space/newline separated string.  Rejects ``*``,
    qualified names (``db.tbl.col``) and non-identifiers.
    """
    if fields is None:
        return []
    if isinstance(fields, str):
        raw_items = [part for part in re.split(r"[,\s]+", fields.strip()) if part]
    elif isinstance(fields, (list, tuple)):
        raw_items = list(fields)
    else:
        raise UserFieldError(
            f"fields 必须是字段名列表或逗号分隔的字符串，实际是 {type(fields).__name__}。"
        )
    if not raw_items:
        return []
    if len(raw_items) > _MAX_USER_FIELDS:
        raise UserFieldError(
            f"字段数量 {len(raw_items)} 超过上限 {_MAX_USER_FIELDS} —— 请只列出需要校验的字段。"
        )
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        if not isinstance(item, str):
            raise UserFieldError(f"字段名必须是字符串，实际是 {type(item).__name__}：{item!r}")
        name = item.strip().strip("`")
        if not name:
            continue
        if name == "*":
            raise UserFieldError(
                "字段名不能是 `*` —— DataOps 平台禁止 SELECT *，请显式列出需要校验的字段名。"
            )
        if "." in name:
            raise UserFieldError(
                f"字段名 `{name}` 不能带库/表前缀 —— 请只写列名（如 `{name.split('.')[-1]}`）。"
            )
        if not _SAFE_COLUMN_RE.match(name):
            raise UserFieldError(
                f"非法字段名 `{name}` —— 字段名只允许单段 [A-Za-z_][A-Za-z0-9_]*。"
            )
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        cleaned.append(name)
    return cleaned


def _try_semantic_primary_keys(
    target_table: str,
    client: Any,
    fetcher: Callable[..., tuple[str, ...]] | None = None,
) -> tuple[str, ...]:
    table = (target_table or "").strip()
    if not table or table.startswith("adhoctemp."):
        return ()
    lookup = fetcher or fetch_semantic_primary_key_columns
    try:
        return lookup(table, client=client)
    except Exception as exc:  # noqa: BLE001
        logger.debug("[dataops.schema] semantic primary key lookup failed: %r", exc)
        return ()


def resolve_columns(
    *,
    target_table: str = "",
    user_fields: Any = None,
    ddl_sql: str = "",
    client: Any = None,
    semantic_columns_fetcher: Callable[..., tuple[list[str], dict[str, str]]] | None = None,
    semantic_primary_keys_fetcher: Callable[..., tuple[str, ...]] | None = None,
) -> tuple[list[str], dict[str, str], tuple[str, ...], str]:
    """Resolve columns with the user-fields > DDL > semantic fallback chain.

    Returns:
        ``(fields, column_types, primary_keys, source)`` where ``source`` is
        ``"user_fields"`` / ``"ddl"`` / ``"semantic"``.

    Raises:
        UserFieldError: user fields are invalid.
        SchemaResolutionError: no source produced any fields.
    """
    columns_fetcher = semantic_columns_fetcher or fetch_semantic_columns
    primary_keys_fetcher = semantic_primary_keys_fetcher or fetch_semantic_primary_key_columns
    explicit = validate_user_fields(user_fields)
    if explicit:
        column_types = parse_ddl_column_types(ddl_sql) if ddl_sql else {}
        resolved_types = {name: column_types[name] for name in explicit if name in column_types}
        for name in explicit:
            if name in resolved_types:
                continue
            for ddl_name, ddl_type in column_types.items():
                if ddl_name.lower() == name.lower():
                    resolved_types[name] = ddl_type
                    break
        primary_keys = _try_semantic_primary_keys(
            target_table, client, fetcher=primary_keys_fetcher
        )
        return explicit, resolved_types, primary_keys, "user_fields"
    if ddl_sql:
        fields, column_types = parse_ddl_columns(ddl_sql)
        if fields:
            primary_keys = _try_semantic_primary_keys(
                target_table, client, fetcher=primary_keys_fetcher
            )
            return fields, column_types, primary_keys, "ddl"
    if target_table:
        fields, column_types = columns_fetcher(target_table, client=client)
        primary_keys = _try_semantic_primary_keys(
            target_table, client, fetcher=primary_keys_fetcher
        )
        return fields, column_types, primary_keys, "semantic"
    raise SchemaResolutionError(
        "未提供目标表名，也没有可用的字段来源 —— 请传入 `target_table`（表名）或 `fields`（字段名列表）。"
    )
