"""Deterministic DataOps quality-check engine.

Migrated from AgentKit's ``utils/dataops_quality_check.py``.  This module only
builds the metric SQL, parses result rows, applies thresholds and renders the
Markdown table; it never talks to DataOps.  The caller executes the generated
SQL (integration/prod adapter) and feeds the rows back in.

One checker = one SQL statement.  All metrics of a checker are computed by
conditional aggregation over the same sampled rows.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

DEFAULT_PARTITION_COL = "pt_d"
DEFAULT_SAMPLE_SIZE = 10000

DEFAULT_NULL_RATE_THRESHOLD = 0.80
DEFAULT_SINGLE_VALUE_THRESHOLD = 0.95
DEFAULT_OUTLIER_RATIO_THRESHOLD = 0.0
DEFAULT_ROW_COUNT_THRESHOLD = 1
DEFAULT_RATIO_FIELD_PATTERNS: tuple[str, ...] = ("ratio",)

DEFAULT_PK_DUPLICATE_THRESHOLD = 0.0
DEFAULT_NEGATIVE_COUNT_THRESHOLD = 0.0
DEFAULT_COUNT_FIELD_PATTERNS: tuple[str, ...] = (
    "cnt",
    "count",
    "num",
    "times",
    "days",
)
DEFAULT_NEGATIVE_EXCLUDE_PATTERNS: tuple[str, ...] = (
    "diff",
    "change",
    "delta",
    "growth",
)

SCOPE_FIELD = "field"
SCOPE_TABLE = "table"

SEVERITY_WARNING = "warning"
SEVERITY_ERROR = "error"

DEFAULT_CHECKS: tuple[str, ...] = (
    "null_rate",
    "single_value_ratio",
    "outlier_ratio",
    "row_count",
)
DEFAULT_CORRECTNESS_CHECKS: tuple[str, ...] = (
    "pk_duplicate_rate",
    "negative_count",
)


@dataclass(frozen=True)
class QualityCheckConfig:
    sample_size: int = DEFAULT_SAMPLE_SIZE
    checks: tuple[str, ...] = DEFAULT_CHECKS
    correctness_checks: tuple[str, ...] = DEFAULT_CORRECTNESS_CHECKS
    thresholds: dict[str, float] = field(default_factory=dict)
    ratio_fields: frozenset[str] = frozenset()
    ratio_field_patterns: tuple[str, ...] = DEFAULT_RATIO_FIELD_PATTERNS
    primary_key_columns: tuple[str, ...] = ()
    count_fields: frozenset[str] = frozenset()
    count_field_patterns: tuple[str, ...] = DEFAULT_COUNT_FIELD_PATTERNS
    negative_exclude_patterns: tuple[str, ...] = DEFAULT_NEGATIVE_EXCLUDE_PATTERNS

    def threshold_for(self, checker: "QualityChecker") -> float:
        return float(self.thresholds.get(checker.threshold_key, checker.default_threshold))

    def is_ratio_field(self, field_name: str) -> bool:
        if self.ratio_fields:
            return field_name in self.ratio_fields
        lowered = field_name.lower()
        return any(p and p.lower() in lowered for p in self.ratio_field_patterns)


@dataclass(frozen=True)
class CheckContext:
    temp_table: str
    fields: list[str]
    checkers: tuple["QualityChecker", ...]
    partition_col: str = DEFAULT_PARTITION_COL
    partition_date: str = ""
    partition_filter_expr: str | None = None
    sample_size: int = DEFAULT_SAMPLE_SIZE
    ratio_fields: frozenset[str] = frozenset()
    ratio_field_patterns: tuple[str, ...] = DEFAULT_RATIO_FIELD_PATTERNS
    column_types: dict[str, str] = field(default_factory=dict)
    primary_key_columns: tuple[str, ...] = ()
    count_fields: frozenset[str] = frozenset()
    count_field_patterns: tuple[str, ...] = DEFAULT_COUNT_FIELD_PATTERNS
    negative_exclude_patterns: tuple[str, ...] = DEFAULT_NEGATIVE_EXCLUDE_PATTERNS

    def column(self, field_name: str) -> str:
        return field_name if field_name.startswith("`") else f"`{field_name}`"

    def _column_type(self, field_name: str) -> str:
        declared = self.column_types.get(field_name)
        if declared is None:
            lowered = field_name.lower()
            for key, value in self.column_types.items():
                if key.lower() == lowered:
                    declared = value
                    break
        return (declared or "").lower()

    def is_string_field(self, field_name: str) -> bool:
        return self._column_type(field_name).startswith(("string", "varchar", "char"))

    def is_ratio_field(self, field_name: str) -> bool:
        if self.ratio_fields:
            return field_name in self.ratio_fields
        lowered = field_name.lower()
        return any(p and p.lower() in lowered for p in self.ratio_field_patterns)

    def partition_filter(self) -> str:
        explicit = (self.partition_filter_expr or "").strip()
        if self.partition_filter_expr is not None:
            return explicit or "1=1"
        return f"{self.partition_col} = '{self.partition_date}'"

    def where_clause(self, extra: str = "") -> str:
        """Combine the partition filter with an extra predicate (e.g. PK not null)."""
        parts = [part for part in (self.partition_filter(), extra) if part]
        return " AND ".join(parts)


@dataclass(frozen=True)
class QualityChecker:
    name: str
    metric_key: str
    threshold_key: str
    default_threshold: float
    build_sql: Callable[[CheckContext], str]
    violates: Callable[[float, float], bool]
    format_warning: Callable[[str, float, float], str]
    applies_to: Callable[[str, QualityCheckConfig], bool] | None = None
    scope: str = SCOPE_FIELD
    severity: str = SEVERITY_WARNING
    applies_to_ctx: Callable[[str, "CheckContext"], bool] | None = None

    def applies_to_field(self, field_name: str, config: QualityCheckConfig) -> bool:
        if self.applies_to is None:
            return True
        return bool(self.applies_to(field_name, config))

    def applies_to_context(
        self,
        field_name: str,
        ctx: "CheckContext",
        config: QualityCheckConfig | None = None,
    ) -> bool:
        if self.applies_to_ctx is not None:
            return bool(self.applies_to_ctx(field_name, ctx))
        return self.applies_to_field(field_name, config or QualityCheckConfig())

    def alias(self, field_name: str) -> str:
        return f"{self.metric_key}__{field_name}"


def _sample_source(ctx: CheckContext, columns: list[str], alias: str = "_src") -> str:
    cols = ", ".join(ctx.column(c) for c in columns)
    limit = f"\n  LIMIT {ctx.sample_size}" if ctx.sample_size > 0 else ""
    return (
        "(\n"
        f"  SELECT {cols}\n"
        f"  FROM {ctx.temp_table}\n"
        f"  WHERE {ctx.partition_filter()}{limit}\n"
        f") AS {alias}"
    )


def _wrap_sample(ctx: CheckContext, metrics: list[str], columns: list[str]) -> str:
    select_list = ",\n  ".join(metrics)
    return f"SELECT\n  {select_list}\nFROM {_sample_source(ctx, columns)}"


def _build_null_rate_sql(ctx: CheckContext) -> str:
    if not ctx.fields:
        return ""
    metrics = []
    for name in ctx.fields:
        col = ctx.column(name)
        condition = (
            f"!bicoredata.IsEmpty({col})" if ctx.is_string_field(name) else f"{col} IS NOT NULL"
        )
        metrics.append(f"SUM(IF({condition}, 1, 0)) / COUNT(1) AS {name}")
    return _wrap_sample(ctx, metrics, columns=ctx.fields)


def _null_rate_violates(value: float, threshold: float) -> bool:
    return value < threshold


def _null_rate_warning(field_name: str, value: float, threshold: float) -> str:
    return (
        f"字段 '{field_name}' 非空率 {value:.4f} < 阈值 {threshold:.2f}（空值率 {(1 - value):.4f}）"
    )


NULL_RATE_CHECKER = QualityChecker(
    name="null_rate",
    metric_key="null_rate",
    threshold_key="null_rate_threshold",
    default_threshold=DEFAULT_NULL_RATE_THRESHOLD,
    build_sql=_build_null_rate_sql,
    violates=_null_rate_violates,
    format_warning=_null_rate_warning,
)


def _build_single_value_ratio_sql(ctx: CheckContext) -> str:
    if not ctx.fields:
        return ""
    sample = _sample_source(ctx, ctx.fields, alias="_s")
    metrics = []
    for name in ctx.fields:
        col = ctx.column(name)
        metrics.append(
            f"ROUND((SELECT MAX(cnt) FROM (SELECT COUNT(*) AS cnt FROM "
            f"{sample} GROUP BY {col}) AS t) / COUNT(1), 4) AS {name}"
        )
    return _wrap_sample(ctx, metrics, columns=ctx.fields)


def _single_value_violates(value: float, threshold: float) -> bool:
    return value > threshold


def _single_value_warning(field_name: str, value: float, threshold: float) -> str:
    return f"字段 '{field_name}' 单一值比率 {value:.4f} > 阈值 {threshold:.2f}"


SINGLE_VALUE_CHECKER = QualityChecker(
    name="single_value_ratio",
    metric_key="single_value_ratio",
    threshold_key="single_value_threshold",
    default_threshold=DEFAULT_SINGLE_VALUE_THRESHOLD,
    build_sql=_build_single_value_ratio_sql,
    violates=_single_value_violates,
    format_warning=_single_value_warning,
)


def _build_outlier_ratio_sql(ctx: CheckContext) -> str:
    ratio_fields = [name for name in ctx.fields if ctx.is_ratio_field(name)]
    if not ratio_fields:
        return ""
    metrics = [
        f"SUM(IF(({ctx.column(name)} < 0 OR {ctx.column(name)} > 1), 1, 0)) / COUNT(1) AS {name}"
        for name in ratio_fields
    ]
    return _wrap_sample(ctx, metrics, columns=ratio_fields)


def _outlier_ratio_violates(value: float, threshold: float) -> bool:
    return value > threshold


def _outlier_ratio_warning(field_name: str, value: float, threshold: float) -> str:
    return (
        f"字段 '{field_name}' 异常值占比 {value:.4f} > 阈值 {threshold:.2f}"
        f"（存在 <0 或 >1 的比率取值）"
    )


OUTLIER_RATIO_CHECKER = QualityChecker(
    name="outlier_ratio",
    metric_key="outlier_ratio",
    threshold_key="outlier_ratio_threshold",
    default_threshold=DEFAULT_OUTLIER_RATIO_THRESHOLD,
    build_sql=_build_outlier_ratio_sql,
    violates=_outlier_ratio_violates,
    format_warning=_outlier_ratio_warning,
    applies_to=lambda field_name, config: config.is_ratio_field(field_name),
)


def _build_row_count_sql(ctx: CheckContext) -> str:
    return f"SELECT\n  COUNT(1) AS row_count\nFROM {ctx.temp_table}\nWHERE {ctx.partition_filter()}"


def _row_count_violates(value: float, threshold: float) -> bool:
    return value < threshold


def _row_count_warning(field_name: str, value: float, threshold: float) -> str:
    return (
        f"数据行数 {int(value)} < 阈值 {int(threshold)}"
        f"（疑似 JOIN 丢数据 / 分区过滤条件写错 / 上游数据未落盘）"
    )


ROW_COUNT_CHECKER = QualityChecker(
    name="row_count",
    metric_key="row_count",
    threshold_key="row_count_threshold",
    default_threshold=DEFAULT_ROW_COUNT_THRESHOLD,
    build_sql=_build_row_count_sql,
    violates=_row_count_violates,
    format_warning=_row_count_warning,
    scope=SCOPE_TABLE,
)


def _build_pk_duplicate_sql(ctx: CheckContext) -> str:
    """Primary-key duplicate rate — **full table**, not sampled.

    ``GROUP BY`` the key columns, then count the rows beyond the first in each
    group.  Composite keys use a multi-column ``GROUP BY`` (``CONCAT_WS`` is a
    Hive function and production adHoc runs Spark SQL).
    """
    pk_columns = [ctx.column(name) for name in ctx.primary_key_columns]
    if not pk_columns:
        return ""
    not_null = " AND ".join(f"{ctx.column(name)} IS NOT NULL" for name in ctx.primary_key_columns)
    where_sql = f"\n  WHERE {ctx.where_clause(not_null)}"
    group_by = ", ".join(pk_columns)
    return (
        "SELECT\n"
        "  CASE WHEN SUM(cnt) = 0 THEN 0\n"
        "    ELSE SUM(CASE WHEN cnt > 1 THEN cnt - 1 ELSE 0 END) / SUM(cnt)\n"
        "  END AS pk_duplicate_rate,\n"
        "  SUM(CASE WHEN cnt > 1 THEN cnt - 1 ELSE 0 END) AS pk_duplicate_rows,\n"
        "  SUM(cnt) AS pk_total_rows\n"
        "FROM (\n"
        "  SELECT COUNT(1) AS cnt\n"
        f"  FROM {ctx.temp_table}{where_sql}\n"
        f"  GROUP BY {group_by}\n"
        ") AS _pk_groups"
    )


def _pk_duplicate_violates(value: float, threshold: float) -> bool:
    return value > threshold


def _pk_duplicate_warning(field_name: str, value: float, threshold: float) -> str:
    return f"主键重复率 {value:.6f} > 阈值 {threshold:.6f}（主键存在重复，同一主键出现多行）"


PK_DUPLICATE_CHECKER = QualityChecker(
    name="pk_duplicate_rate",
    metric_key="pk_duplicate_rate",
    threshold_key="pk_duplicate_rate_threshold",
    default_threshold=DEFAULT_PK_DUPLICATE_THRESHOLD,
    build_sql=_build_pk_duplicate_sql,
    violates=_pk_duplicate_violates,
    format_warning=_pk_duplicate_warning,
    scope=SCOPE_TABLE,
    severity=SEVERITY_ERROR,
)

_NUMERIC_COLUMN_TYPES = (
    "int",
    "bigint",
    "smallint",
    "tinyint",
    "decimal",
    "double",
    "float",
    "numeric",
)


def is_numeric_column_type(column_type: str) -> bool:
    text = str(column_type or "").strip().lower()
    if not text:
        return False
    base = re.split(r"[\s(]", text, maxsplit=1)[0]
    return base in _NUMERIC_COLUMN_TYPES


def resolve_count_fields(
    fields: Sequence[str],
    column_types: dict[str, str],
    *,
    count_fields: frozenset[str] = frozenset(),
    count_field_patterns: Sequence[str] = DEFAULT_COUNT_FIELD_PATTERNS,
    negative_exclude_patterns: Sequence[str] = DEFAULT_NEGATIVE_EXCLUDE_PATTERNS,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return ``(checked_fields, skipped_unknown_type_fields)``."""
    lowered_types = {str(k).lower(): str(v) for k, v in (column_types or {}).items()}
    explicit = {str(name).lower() for name in count_fields}

    def _type_of(name: str) -> str:
        return lowered_types.get(name.lower(), "")

    included: list[str] = []
    skipped_unknown_type: list[str] = []
    for name in fields:
        lowered = name.lower()
        if any(p and p.lower() in lowered for p in negative_exclude_patterns):
            continue
        if count_fields:
            if lowered in explicit:
                included.append(name)
            continue
        if not any(p and p.lower() in lowered for p in count_field_patterns):
            continue
        column_type = _type_of(name)
        if not column_type:
            skipped_unknown_type.append(name)
            continue
        if not is_numeric_column_type(column_type):
            continue
        included.append(name)
    return tuple(included), tuple(skipped_unknown_type)


def _build_negative_count_sql(ctx: CheckContext) -> str:
    count_fields, _ = resolve_count_fields(
        ctx.fields,
        ctx.column_types,
        count_fields=ctx.count_fields,
        count_field_patterns=ctx.count_field_patterns,
        negative_exclude_patterns=ctx.negative_exclude_patterns,
    )
    if not count_fields:
        return ""
    metrics: list[str] = []
    for name in count_fields:
        col = ctx.column(name)
        metrics.append(f"SUM(IF({col} < 0, 1, 0)) / COUNT(1) AS {name}")
        metrics.append(f"SUM(IF({col} < 0, 1, 0)) AS neg_rows__{name}")
    return _wrap_sample(ctx, metrics, columns=ctx.fields)


def _negative_count_violates(value: float, threshold: float) -> bool:
    return value > threshold


def _negative_count_warning(field_name: str, value: float, threshold: float) -> str:
    return (
        f"字段 '{field_name}' 负值占比 {value:.6f} > 阈值 {threshold:.6f}（计数型字段不应出现负值）"
    )


def _negative_count_applies(field_name: str, ctx: CheckContext) -> bool:
    included, _ = resolve_count_fields(
        [field_name],
        ctx.column_types,
        count_fields=ctx.count_fields,
        count_field_patterns=ctx.count_field_patterns,
        negative_exclude_patterns=ctx.negative_exclude_patterns,
    )
    return bool(included)


NEGATIVE_COUNT_CHECKER = QualityChecker(
    name="negative_count",
    metric_key="negative_count",
    threshold_key="negative_count_threshold",
    default_threshold=DEFAULT_NEGATIVE_COUNT_THRESHOLD,
    build_sql=_build_negative_count_sql,
    violates=_negative_count_violates,
    format_warning=_negative_count_warning,
    applies_to_ctx=_negative_count_applies,
    severity=SEVERITY_ERROR,
)

_BUILTIN_CHECKERS: tuple[QualityChecker, ...] = (
    NULL_RATE_CHECKER,
    SINGLE_VALUE_CHECKER,
    OUTLIER_RATIO_CHECKER,
    ROW_COUNT_CHECKER,
)
_CORRECTNESS_CHECKERS: tuple[QualityChecker, ...] = (
    PK_DUPLICATE_CHECKER,
    NEGATIVE_COUNT_CHECKER,
)
ALL_CHECKERS: tuple[QualityChecker, ...] = _BUILTIN_CHECKERS + _CORRECTNESS_CHECKERS
_BUILTIN_BY_NAME = {checker.name: checker for checker in _BUILTIN_CHECKERS}
_CORRECTNESS_BY_NAME = {checker.name: checker for checker in _CORRECTNESS_CHECKERS}


def select_checkers(names: Sequence[str] | None) -> tuple[QualityChecker, ...]:
    if not names:
        return _BUILTIN_CHECKERS
    selected = tuple(_BUILTIN_BY_NAME[name] for name in names if name in _BUILTIN_BY_NAME)
    return selected or _BUILTIN_CHECKERS


def select_correctness_checkers(names: Sequence[str] | None) -> tuple[QualityChecker, ...]:
    if names is None:
        return _CORRECTNESS_CHECKERS
    if not names:
        return ()
    selected = tuple(_CORRECTNESS_BY_NAME[name] for name in names if name in _CORRECTNESS_BY_NAME)
    return selected


def _split_top_level_commas(text: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    quote: str | None = None
    for ch in text:
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            buf.append(ch)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    parts.append("".join(buf))
    return parts


def parse_ddl_column_types(ddl_sql: str) -> dict[str, str]:
    """Parse ``{column: lowercase type}`` from a Hive CREATE TABLE body."""
    if not ddl_sql:
        return {}
    text = re.sub(r"/\*.*?\*/", " ", ddl_sql, flags=re.DOTALL)
    text = re.sub(r"--[^\n]*", " ", text)
    open_m = re.search(r"\((?!\s*PARTITIONED\s+BY\b)", text, re.IGNORECASE)
    if not open_m:
        return {}
    depth = 0
    close_idx = -1
    for index in range(open_m.end() - 1, len(text)):
        if text[index] == "(":
            depth += 1
        elif text[index] == ")":
            depth -= 1
            if depth == 0:
                close_idx = index
                break
    if close_idx < 0:
        return {}
    column_types: dict[str, str] = {}
    for part in _split_top_level_commas(text[open_m.end() : close_idx]):
        match = re.match(r"`?([A-Za-z_][A-Za-z0-9_]*)`?\s+([A-Za-z_][A-Za-z0-9_]*)", part.strip())
        if match:
            column_types[match.group(1)] = match.group(2).lower()
    return column_types


def build_check_context(
    temp_table: str,
    fields: list[str],
    *,
    config: QualityCheckConfig | None = None,
    checkers: Sequence[QualityChecker] | None = None,
    partition_col: str = DEFAULT_PARTITION_COL,
    partition_date: str = "",
    partition_filter_expr: str | None = None,
    column_types: dict[str, str] | None = None,
) -> CheckContext:
    cfg = config or QualityCheckConfig()
    if checkers is not None:
        active = tuple(checkers)
    else:
        active = select_checkers(cfg.checks) + select_correctness_checkers(cfg.correctness_checks)
    return CheckContext(
        temp_table=temp_table,
        fields=fields,
        checkers=active,
        partition_col=partition_col,
        partition_date=partition_date,
        partition_filter_expr=partition_filter_expr,
        sample_size=cfg.sample_size,
        ratio_fields=cfg.ratio_fields,
        ratio_field_patterns=cfg.ratio_field_patterns,
        column_types=column_types or {},
        primary_key_columns=cfg.primary_key_columns,
        count_fields=cfg.count_fields,
        count_field_patterns=cfg.count_field_patterns,
        negative_exclude_patterns=cfg.negative_exclude_patterns,
    )


def build_quality_check_sqls(ctx: CheckContext) -> list[tuple[str, str]]:
    """Return ``[(checker_name, sql)]``; empty SQL means "not applicable"."""
    statements = []
    for checker in ctx.checkers:
        sql = checker.build_sql(ctx)
        if sql:
            statements.append((checker.name, sql))
    return statements


def _coerce_float(raw: Any) -> float | None:
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def parse_checker_result(
    result: dict[str, Any],
    checker: QualityChecker,
    fields: list[str],
    config: QualityCheckConfig | None = None,
    ctx: CheckContext | None = None,
) -> dict[str, Any]:
    cfg = config or QualityCheckConfig()
    row: dict[str, Any] = {}
    data = result.get("data") if isinstance(result, dict) else None
    if isinstance(data, list) and data and isinstance(data[0], dict):
        row = data[0]

    if checker.scope == SCOPE_TABLE:
        value = _coerce_float(row.get(checker.metric_key))
        if value is None:
            value = _coerce_float(row.get(checker.alias("total")))
        table_metrics: dict[str, Any] = {checker.metric_key: value}
        if checker.name == "pk_duplicate_rate":
            table_metrics["pk_duplicate_rows"] = _coerce_float(row.get("pk_duplicate_rows"))
            table_metrics["pk_total_rows"] = _coerce_float(row.get("pk_total_rows"))
        warnings: list[str] = []
        violations: list[dict[str, Any]] = []
        if value is not None:
            threshold = cfg.threshold_for(checker)
            if checker.violates(value, threshold):
                warnings.append(checker.format_warning("table", value, threshold))
                violations.append(
                    {
                        "rule": checker.name,
                        "field": "主键" if checker.name == "pk_duplicate_rate" else "",
                        "severity": checker.severity,
                        "message": warnings[-1],
                        "evidence": {"value": value, "threshold": threshold, **table_metrics},
                        "suggestion": "",
                    }
                )
        return {
            "ok": len(warnings) == 0,
            "warnings": warnings,
            "violations": violations,
            "details": {},
            "table_metrics": table_metrics,
        }

    details: dict[str, dict[str, Any]] = {}
    warnings = []
    violations: list[dict[str, Any]] = []
    for field_name in fields:
        applicable = (
            checker.applies_to_context(field_name, ctx, cfg)
            if ctx is not None
            else checker.applies_to_field(field_name, cfg)
        )
        if not applicable:
            continue
        value = _coerce_float(row.get(field_name))
        if value is None:
            value = _coerce_float(row.get(checker.alias(field_name)))
        details[field_name] = {checker.metric_key: value}
        if value is None:
            continue
        threshold = cfg.threshold_for(checker)
        if checker.violates(value, threshold):
            warnings.append(checker.format_warning(field_name, value, threshold))
            violations.append(
                {
                    "rule": checker.name,
                    "field": field_name,
                    "severity": checker.severity,
                    "message": warnings[-1],
                    "evidence": {"value": value, "threshold": threshold},
                    "suggestion": "",
                }
            )
    return {
        "ok": len(warnings) == 0,
        "warnings": warnings,
        "violations": violations,
        "details": details,
    }


def merge_checker_results(
    parsed_results: Sequence[tuple[str, dict[str, Any]]],
    fields: list[str],
    config: QualityCheckConfig | None = None,
    checkers: Sequence[QualityChecker] | None = None,
) -> dict[str, Any]:
    cfg = config or QualityCheckConfig()
    active = tuple(checkers) if checkers is not None else select_checkers(cfg.checks)
    by_name = {checker.name: checker for checker in active}
    # Only the legacy field-level metrics get a placeholder column for every
    # field.  Correctness checkers are dynamic (no PK -> no pk_duplicate_rate,
    # no count field -> no negative_count), so they only appear when parsed.
    legacy_field_scoped = [
        c
        for c in active
        if c.scope != SCOPE_TABLE and c.name in {"null_rate", "single_value_ratio", "outlier_ratio"}
    ]
    table_scoped = [c for c in active if c.scope == SCOPE_TABLE]
    parsed_names = {name for name, _parsed in parsed_results}

    details: dict[str, dict[str, Any]] = {
        name: {checker.metric_key: None for checker in legacy_field_scoped} for name in fields
    }
    # Only table checkers that actually produced a statement are reported.
    # A checker with no SQL (e.g. no primary key) is "not applicable", not
    # "not finished".
    table_metrics: dict[str, Any] = {
        checker.metric_key: None for checker in table_scoped if checker.name in parsed_names
    }
    warnings: list[str] = []
    violations: list[dict[str, Any]] = []

    for checker_name, parsed in parsed_results:
        checker = by_name.get(checker_name)
        metric_key = checker.metric_key if checker is not None else checker_name
        violations.extend(parsed.get("violations") or [])
        if checker is not None and checker.scope == SCOPE_TABLE:
            for key, value in (parsed.get("table_metrics") or {}).items():
                table_metrics[key] = value
            warnings.extend(parsed.get("warnings") or [])
            continue
        for field_name, metrics in (parsed.get("details") or {}).items():
            details.setdefault(field_name, {})[metric_key] = (metrics or {}).get(metric_key)
        warnings.extend(parsed.get("warnings") or [])
    return {
        "ok": len(warnings) == 0,
        "warnings": warnings,
        "violations": violations,
        "details": details,
        "table_metrics": table_metrics,
    }


def format_ratio(value: Any) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):.4f}"
    except (TypeError, ValueError):
        return "—"


def render_metrics_table(
    details: dict[str, Any] | None,
    warnings: Sequence[str] | None = None,
) -> str:
    if not details:
        return "（无可展示的指标）"
    warned = set()
    for warning in warnings or []:
        match = re.search(r"字段 '([^']+)'", warning)
        if match:
            warned.add(match.group(1))
    lines = [
        "| 字段名 | 非空率(覆盖率) | 单一值比率 | 异常值占比 | 状态 |",
        "|---|---|---|---|---|",
    ]
    for field_name, metrics in details.items():
        metrics = metrics if isinstance(metrics, dict) else {}
        if not metrics or all(value is None for value in metrics.values()):
            status = "—"
        elif field_name in warned:
            status = "⚠️ 告警"
        else:
            status = "✅ 通过"
        lines.append(
            f"| {field_name} "
            f"| {format_ratio(metrics.get('null_rate'))} "
            f"| {format_ratio(metrics.get('single_value_ratio'))} "
            f"| {format_ratio(metrics.get('outlier_ratio'))} "
            f"| {status} |"
        )
    return "\n".join(lines)


def render_table_metrics(table_metrics: dict[str, Any] | None) -> str:
    if not table_metrics:
        return ""
    labels = {
        "row_count": "数据行数",
        "pk_duplicate_rate": "主键重复率",
        "pk_duplicate_rows": "重复行数",
        "pk_total_rows": "有效行数",
    }
    rows = []
    for metric_key, value in table_metrics.items():
        label = labels.get(metric_key, metric_key)
        if value is None:
            cell = "未完成"
        elif float(value).is_integer():
            cell = str(int(value))
        else:
            cell = f"{float(value):.4f}"
        rows.append(f"| {label} | {cell} |")
    return "\n".join(["| 表级指标 | 值 |\n|---|---|", *rows])
