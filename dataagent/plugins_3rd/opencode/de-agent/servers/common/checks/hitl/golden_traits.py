"""Pure SQL traits extracted from a golden ``INSERT ... SELECT``.

These helpers never execute SQL, never call a model and tolerate partially
formatted SQL.  They only describe what the golden output already proves:
column count, key/feature split, output layout and pinned sequence口径.
"""

from __future__ import annotations

import re
from typing import Any

_KEYISH_OUTPUT_ALIAS_RE = re.compile(
    r"^(?:app_?id|appid|user_id|device_id|imei|oaid|idfa|dsid|site_id|query_id|"
    r"up_id|udid|did|tail|suffix|model_name|model|media_name|"
    r"pt_d|pt_h|dt|day|part_dt|stat_date|"
    r"hour_buket|hour_bucket|stat_window|time_window|window_days|"
    r"period_bucket|window_type|stat_period|click_window)$",
    re.IGNORECASE,
)
_SELECT_ALIAS_TOKEN_RE = r"(?:`([^`]+)`|([A-Za-z_][A-Za-z0-9_]*|[0-9]+[A-Za-z_][A-Za-z0-9_]*))"
_SQL_TYPE_ALIAS_RE = re.compile(
    r"^(?:string|int|integer|bigint|smallint|tinyint|double|float|decimal|"
    r"boolean|date|timestamp|array|map|struct|varchar|char)$",
    re.IGNORECASE,
)
_WIDE_PERIOD_ALIAS_RE = re.compile(
    r"\b\w+_(?:1|3|7|14|30|90|180|365)_day\b|"
    r"\b\w+_(?:1|3|7|14|30|90|180|365)d\b|"
    r"\b\w+_(?:1|3|6|12)m\b|"
    r"\b\w+_(?:1|3|5)?y\b|"
    r"\b(?:1|3|6|12)h_[A-Za-z_]\w*\b|"
    r"\b(?:1|2|3|7|14|30)d_[A-Za-z_]\w*\b",
    re.IGNORECASE,
)
_LONG_PERIOD_DIM_RE = re.compile(
    r"\b(?:stat_window|time_window|window_days|period_bucket|window_type|stat_period)\b",
    re.IGNORECASE,
)
_PARTITION_GRAIN_KEYS = frozenset(
    {"pt_d", "pt_h", "dt", "day", "part_dt", "stat_date", "date", "hour"}
)
_IDENTIFIER_FIELD_CANDIDATES = (
    "user_id",
    "device_id",
    "oaid",
    "imei",
    "idfa",
    "did",
    "site_id",
    "query_id",
)

_SUBSTRING_INDEX_N_RE = re.compile(
    r"\bsubstring_index\s*\([^)]*?,\s*['\"][^'\"]*['\"]\s*,\s*(-?\d+)\s*\)",
    re.IGNORECASE,
)
_SLICE_N_RE = re.compile(
    r"\bslice\s*\(\s*[^,]+,\s*1\s*,\s*(\d+)\s*\)|\[\s*0\s*:\s*(\d+)\s*\]",
    re.IGNORECASE,
)
_CONCAT_WS_SEQ_DELIM_RE = re.compile(
    r"(?i)concat_ws\s*\(\s*(['\"])([^'\"]+)\1\s*,\s*"
    r"(?:collect_(?:set|list)|array_(?:unique_)?agg|transform)\b",
)


def extract_output_select_block(golden_sql: str) -> str:
    """Return the text between the final top-level SELECT and its FROM."""
    if not golden_sql:
        return ""
    text = re.sub(r"--[^\n]*", " ", golden_sql)
    text = re.sub(r"'(?:[^'\\]|\\.)*'", "''", text)
    text = re.sub(r'"(?:[^"\\]|\\.)*"', '""', text)
    tokens: list[tuple[str, int, int]] = []
    depth = 0
    for match in re.finditer(r"[()]|\b(?:SELECT|FROM)\b", text, re.IGNORECASE):
        word = match.group(0)
        if word == "(":
            depth += 1
        elif word == ")":
            depth -= 1
        else:
            tokens.append((word.upper(), depth, match.start()))
    last_select = None
    for token in tokens:
        if token[0] == "SELECT" and token[1] == 0:
            last_select = token
    if last_select is None:
        return ""
    for word, depth_value, position in tokens:
        if word == "FROM" and depth_value == 0 and position > last_select[2]:
            return text[last_select[2] + 6 : position]
    return ""


def _split_top_level_select_exprs(select_block: str) -> list[str]:
    """Split top-level commas in a SELECT block (commas inside parens stay)."""
    if not select_block:
        return []
    parts: list[str] = []
    buffer: list[str] = []
    depth = 0
    for char in select_block:
        if char == "(":
            depth += 1
            buffer.append(char)
        elif char == ")":
            depth -= 1
            buffer.append(char)
        elif char == "," and depth == 0:
            expr = "".join(buffer).strip()
            if expr:
                parts.append(expr)
            buffer = []
        else:
            buffer.append(char)
    tail = "".join(buffer).strip()
    if tail:
        parts.append(tail)
    return parts


def _alias_of_select_expr(expr: str) -> str:
    """Return the alias of one SELECT expression (AS or trailing identifier)."""
    if not expr:
        return ""
    match = re.search(rf"\bas\s+{_SELECT_ALIAS_TOKEN_RE}\s*$", expr, re.IGNORECASE)
    if match:
        return (match.group(1) or match.group(2) or "").strip()
    match = re.search(rf"{_SELECT_ALIAS_TOKEN_RE}\s*$", expr.strip())
    if match:
        return (match.group(1) or match.group(2) or "").strip()
    return ""


def extract_output_select_aliases(golden_sql: str) -> list[str]:
    """Return the final output SELECT aliases, dropping SQL type names."""
    block = extract_output_select_block(golden_sql)
    if not block.strip():
        return []
    aliases: list[str] = []
    for expr in _split_top_level_select_exprs(block):
        alias = _alias_of_select_expr(expr)
        if alias and not _SQL_TYPE_ALIAS_RE.match(alias):
            aliases.append(alias)
    return aliases


def count_output_columns(golden_sql: str) -> int | None:
    """Count top-level columns in the final output SELECT (commas + 1)."""
    block = extract_output_select_block(golden_sql)
    if not block.strip():
        return None
    depth = 0
    commas = 0
    for char in block:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            commas += 1
    return commas + 1


def _normalize_grain_key_token(key: str) -> str:
    value = str(key or "").strip().strip("`\"' ").lower()
    return re.sub(r"^[A-Za-z_][A-Za-z0-9_]*\.", "", value)


def _normalize_output_alias_token(alias: str) -> str:
    return str(alias or "").strip().strip("`\"' ").lower()


def infer_output_layout(golden_sql: str, group_by_keys: list[str] | None = None) -> str:
    """Infer output layout from the final SELECT shape, not CTE grouping."""
    select_block = extract_output_select_block(golden_sql) or ""
    if _LONG_PERIOD_DIM_RE.search(select_block):
        return "long_period"
    if len(_WIDE_PERIOD_ALIAS_RE.findall(select_block)) >= 3:
        return "wide_period"
    keys = group_by_keys or []
    business_keys = [
        _normalize_grain_key_token(key)
        for key in keys
        if _normalize_grain_key_token(key) not in _PARTITION_GRAIN_KEYS
    ]
    if len(business_keys) >= 2:
        return "multi_key"
    if business_keys or len(keys) == 1:
        return "single_key"
    if re.search(r"\b(?:app_?id|appid|user_id|device_id)\b", select_block, re.IGNORECASE):
        return "single_key"
    return "unknown"


def infer_traits(golden_sql: str) -> dict[str, Any]:
    """Infer grain, output layout, time field and sequence口径 flags."""
    traits: dict[str, Any] = {}
    if not golden_sql:
        return traits
    matches = list(re.finditer(r"group\s+by\s+([^);]+)", golden_sql, re.IGNORECASE))
    if matches:
        keys = [key.strip() for key in matches[-1].group(1).split(",") if key.strip()]
        traits["group_by_keys"] = keys
        for key in keys:
            for field in _IDENTIFIER_FIELD_CANDIDATES:
                if re.search(rf"\b{re.escape(field)}\b", key, re.IGNORECASE):
                    traits["grain_identifier"] = traits.get("grain_identifier") or field
    traits["output_layout"] = infer_output_layout(golden_sql, traits.get("group_by_keys") or [])
    for candidate in ("pt_d", "dt", "day", "part_dt", "stat_date", "date"):
        if re.search(rf"\b{re.escape(candidate)}\b\s*[=<>]", golden_sql, re.IGNORECASE):
            traits["time_field"] = candidate
            break
    lowered = golden_sql.lower()
    if re.search(r"\bdistinct\b", golden_sql, re.IGNORECASE):
        traits["has_distinct"] = True
    has_row_number = bool(re.search(r"row_number\s*\(\s*\)\s*over", golden_sql, re.IGNORECASE))
    has_concat = bool(re.search(r"concat\w*\s*\(", golden_sql, re.IGNORECASE))
    if has_row_number:
        traits["has_row_number"] = True
    if has_concat:
        traits["has_concat"] = True
    if has_row_number or has_concat:
        traits["has_row_number_or_concat"] = True
    has_list = "collect_list" in lowered
    has_set = "collect_set" in lowered
    if has_list:
        traits["has_collect_list"] = True
    if has_set:
        traits["has_collect_set"] = True
    if has_set and not has_list:
        traits["needs_seq_dedup"] = True
    elif has_list and not has_set:
        traits["keep_all_seq"] = True
    elif has_row_number or (traits.get("has_distinct") and has_concat and not has_list):
        traits["needs_seq_dedup"] = True
    seq_agg_mode = extract_seq_agg_mode(golden_sql)
    if seq_agg_mode:
        traits["seq_agg_mode"] = seq_agg_mode
    seq_delimiter = extract_seq_delimiter(golden_sql)
    if seq_delimiter:
        traits["seq_delimiter"] = seq_delimiter
    list_prefix_n = extract_list_prefix_n(golden_sql)
    if list_prefix_n is not None:
        traits["list_prefix_trunc"] = list_prefix_n
    return traits


def count_key_and_feature_columns(
    golden_sql: str,
) -> tuple[int | None, int | None, int | None]:
    """Return ``(total, key_like, feature)``; unknown split yields ``None``."""
    total = count_output_columns(golden_sql)
    if total is None or total < 2:
        return total, None, None
    aliases = extract_output_select_aliases(golden_sql)
    if len(aliases) < 2 or len(aliases) != total:
        return total, None, None
    traits = infer_traits(golden_sql)
    grain_keys = {
        _normalize_grain_key_token(str(key)) for key in traits.get("group_by_keys") or []
    } - _PARTITION_GRAIN_KEYS
    key_count = 0
    for alias in aliases:
        lowered = _normalize_output_alias_token(alias)
        if _KEYISH_OUTPUT_ALIAS_RE.match(lowered) or lowered in grain_keys:
            key_count += 1
    feature_count = total - key_count
    if key_count <= 0 or feature_count <= 0:
        return total, None, None
    return total, key_count, feature_count


def format_expected_columns_clause(golden_sql: str, total: int | None = None) -> str:
    """Describe the expected output columns, including the key/feature split."""
    expected = total if total is not None else count_output_columns(golden_sql)
    if expected is None:
        return ""
    _, key_count, feature_count = count_key_and_feature_columns(golden_sql)
    if key_count and feature_count and key_count + feature_count == expected:
        key_label = "主键/标识/分桶维" if key_count >= 2 else "主键/标识"
        return f"期望输出 {expected} 列（约 {key_count} 列{key_label} + 约 {feature_count} 列特征）"
    return f"期望输出 {expected} 列"


def extract_list_prefix_n(golden_sql: str) -> int | None:
    """Return the pinned list-prefix N from substring_index/SLICE, if any."""
    if not golden_sql:
        return None
    values: list[int] = []
    for match in _SUBSTRING_INDEX_N_RE.finditer(golden_sql):
        values.append(abs(int(match.group(1))))
    for match in _SLICE_N_RE.finditer(golden_sql):
        raw = match.group(1) or match.group(2)
        if raw:
            values.append(int(raw))
    return max(values) if values else None


def extract_seq_agg_mode(golden_sql: str) -> str | None:
    """Return ``set``/``list`` when the golden pins one mode exclusively."""
    lowered = (golden_sql or "").lower()
    if not lowered:
        return None
    has_set = bool(re.search(r"\bcollect_set\b|\barray_unique_agg\b", lowered))
    has_list = bool(re.search(r"\bcollect_list\b", lowered))
    if has_set and not has_list:
        return "set"
    if has_list and not has_set:
        return "list"
    return None


def extract_seq_delimiter(golden_sql: str) -> str | None:
    """Return the unique CONCAT_WS+collect delimiter, or ``None`` when mixed."""
    delimiters = [match.group(2) for match in _CONCAT_WS_SEQ_DELIM_RE.finditer(golden_sql or "")]
    unique = list(dict.fromkeys(delimiters))
    return unique[0] if len(unique) == 1 else None
