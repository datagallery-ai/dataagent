"""Warehouse dialect profiles and SQL renderers for the data_analysis suite.

All dialect knowledge lives here — exactly one place. Skill documents, SQL templates
and Python generators stay dialect-neutral: they describe *what* a fragment must mean
, and the renderers below produce *how* the current warehouse says it.
"""

from __future__ import annotations

import hashlib
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any


class UnsupportedWarehouseFeature(NotImplementedError):
    """Raised when the selected warehouse cannot express a logical operator."""


# ---------------------------------------------------------------------------
# Capabilities & catalog
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WarehouseCapabilities:
    """What the warehouse can do; strategy branches key off these, never off names."""

    create_or_replace: bool
    quantile_aggregate: bool
    except_select: bool
    settings_clause: bool
    identifier_max_len: int | None
    row_overflow_mechanism: str  # "settings_overflow" | "execution_time_hint"
    # ``{ms}`` template for a per-statement time budget hint; None when unsupported.
    execution_time_hint: str | None


@dataclass(frozen=True)
class Catalog:
    """Metadata relations used to list tables/columns of the current warehouse."""

    tables: str
    columns: str
    database_column: str
    table_name_column: str  # inside ``tables``
    column_table_column: str  # inside ``columns``: the column's owning table
    column_name_column: str
    type_column: str
    position_column: str | None


# ---------------------------------------------------------------------------
# Template & dialect classes
# ---------------------------------------------------------------------------

_DIALECT_REGISTRY: dict[str, type["WarehouseProfile"]] = {}


class WarehouseProfile(ABC):
    """方言模板抽象类，具体方言渲染落在子类里。

    子类声明自己的 ``dialect`` 类属性即自动登记进 ``get_profile`` 的注册表。
    """

    # -- identity（每个登记子类必须声明）
    dialect: str = ""  # 登记键，登记时归一为小写
    warehouse: str
    resource_id: str = "sql_warehouse"
    table_kind: str = "warehouse_table"
    uri_scheme: str
    catalog: Catalog
    capabilities: WarehouseCapabilities

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        declared = cls.__dict__.get("dialect")
        if not declared:
            return
        for attr in ("warehouse", "uri_scheme", "catalog", "capabilities"):
            if not hasattr(cls, attr):
                raise TypeError(
                    f"{cls.__name__} 缺少 {attr}：方言类必须声明完整 profile"
                    "（warehouse / uri_scheme / catalog / capabilities）"
                )
        key = str(declared).strip().lower()
        if key in _DIALECT_REGISTRY:
            raise TypeError(
                f"方言 {key!r} 重复登记："
                f"{_DIALECT_REGISTRY[key].__name__} 与 {cls.__name__}"
            )
        cls.dialect = key
        _DIALECT_REGISTRY[key] = cls

    # -- identity ------------------------------------------------------------

    def data_source_payload(self) -> dict[str, Any]:
        """Machine-readable ``data_source.json`` body (the pre-existing key layout)."""
        return {
            "_comment": (
                "materialize_scene.py 按 --warehouse 参数从 sql_dialect 渲染的仓 profile。"
                "展开脚本用它绑定仓占位符并选择方言；换仓用参数，不改本文件。"
            ),
            "dialect": self.dialect,
            "resource_id": self.resource_id,
            "warehouse": self.warehouse,
            "table_kind": self.table_kind,
            "uri_scheme": self.uri_scheme,
            "catalog_tables": self.catalog.tables,
            "catalog_columns": self.catalog.columns,
            "catalog_db_expr": self.catalog.database_column,
            "catalog_table_expr": self.catalog.column_table_column,
            "catalog_name_expr": self.catalog.column_name_column,
            "catalog_type_expr": self.catalog.type_column,
            "catalog_position_expr": self.catalog.position_column,
            "columns": {
                "database": self.catalog.database_column,
                "table": self.catalog.column_table_column,
                "column": self.catalog.column_name_column,
                "type": self.catalog.type_column,
                "position": self.catalog.position_column,
            },
        }

    # -- generic strategies (capability-keyed, 方言无关) -----------------------

    def safe_identifier(self, name: str) -> str:
        limit = self.capabilities.identifier_max_len
        text = str(name)
        if limit is None or len(text) <= limit:
            return text
        digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]
        return text[: limit - 9] + "_" + digest

    def select_star(
        self,
        alias: str,
        exclude: tuple[str, ...] | list[str] = (),
        *,
        all_columns: list[str] | tuple[str, ...] | None = None,
    ) -> str:
        """``alias.*`` (minus excluded columns) as a projection item.

        Warehouses without ``SELECT * EXCEPT`` get the explicit column list, so
        callers on those dialects must supply ``all_columns``. Warehouses with the
        clause keep the star form and ignore ``all_columns``.
        """
        excluded = [str(name) for name in exclude]
        if self.capabilities.except_select:
            if not excluded:
                return f"{alias}.*"
            return f"{alias}.* EXCEPT ({', '.join(excluded)})"
        if all_columns is None:
            raise ValueError(
                f"{self.warehouse} 不支持 * EXCEPT：select_star 需要传入 all_columns 展开显式列清单"
            )
        excluded_set = set(excluded)
        columns = [name for name in all_columns if str(name) not in excluded_set]
        if not columns:
            raise ValueError("select_star：排除后没有剩余列可投影")
        return ", ".join(f"{alias}.{self.quote_ident(str(name))}" for name in columns)

    def execution_time_hint_sql(self, ms: int, select_sql: str) -> str:
        """Wrap a SELECT with the warehouse's per-statement time budget, when it has one."""
        template = self.capabilities.execution_time_hint
        if self.capabilities.row_overflow_mechanism != "execution_time_hint":
            return select_sql
        if template is None:
            raise UnsupportedWarehouseFeature(f"{self.warehouse} 没有语句级时间预算机制")
        return select_sql.replace(
            "SELECT", f"SELECT /*+ {template.format(ms=int(ms))} */", 1
        )

    def _catalog_where(self, database: str, table: str) -> str:
        """WHERE 子句：在元数据列清单关系上锁定 *table*（用 self.catalog 的列名拼写）。"""
        return (
            f"{self.catalog.database_column} = '{database}' "
            f"AND {self.catalog.column_table_column} = '{table}'"
        )

    def materialize_head_text(
        self,
        target: str,
        *,
        order_by: list[str] | tuple[str, ...] = (),
        settings: list[str] | tuple[str, ...] = (),
        column_ddl: list[str] | tuple[str, ...] | None = None,
    ) -> str:
        """Join ``create_head`` prefixes into template text ending right before the body.

        Standalone statements keep their ``;``; the template then emits the body on the
        following line, so the last prefix carries the trailing ``AS`` here.
        """
        prefixes = self.create_head(
            target, order_by=order_by, settings=settings, column_ddl=column_ddl
        )
        *standalone, last = prefixes
        return "\n".join([part + ";" for part in standalone] + [last + "\nAS"])

    def materialize_statements(
        self,
        target: str,
        select_sql: str,
        *,
        order_by: list[str] | tuple[str, ...] = (),
        column_ddl: list[str] | tuple[str, ...] | None = None,
    ) -> list[str]:
        """Statements that (re)create *target* from *select_sql* (``create_head`` + body)."""
        heads = self.create_head(target, order_by=order_by, column_ddl=column_ddl)
        return heads[:-1] + [f"{heads[-1]}\nAS\n{select_sql}"]

    # ------------------------------------------------------------------
    # 抽象渲染契约：新方言子类必须实现的全部方法（漏一个，实例化即 TypeError）
    # ------------------------------------------------------------------

    # -- identifiers ---------------------------------------------------------

    @abstractmethod
    def quote_ident(self, name: str) -> str:
        """标识符引用方式。"""

    # -- aggregation primitives ----------------------------------------------

    @abstractmethod
    def count_all(self) -> str:
        """全表行数聚合。"""

    @property
    @abstractmethod
    def list_term_marker(self) -> str:
        """Substring whose presence proves delimited-list expansion in generated SQL."""

    @abstractmethod
    def count_distinct(self, expr: str) -> str:
        """去重计数聚合。"""

    @abstractmethod
    def replace_all(self, expr: str, needle: str, replacement: str) -> str:
        """字面量全文替换。"""

    @abstractmethod
    def replace_regex(self, expr: str, pattern: str, replacement: str) -> str:
        """正则替换。"""

    @abstractmethod
    def multi_if(self, branches: list[tuple[str, str]], else_value: str) -> str:
        """Condition → value chains with a final else (ClickHouse ``multiIf`` parity)."""

    @abstractmethod
    def sum_of_branches(self, branches: list[str] | tuple[str, ...]) -> str:
        """Combine per-rule score branches (each already a numeric expression) into one.

        ClickHouse keeps ``arraySum([...])``: joining with ``+`` nests binary ``Plus``
        nodes to depth ``len - 1``, which exceeds the default AST depth limit (1000)
        once a scorecard has ~1000 rules; the array form has constant depth. MySQL
        has no ``arraySum`` and no such AST limit, so a parenthesized ``+`` chain
        carries the same sum.
        """

    @abstractmethod
    def lowcard_type_name(self) -> str:
        """Column type for low-cardinality string outputs in CAST/DDL contexts."""

    @abstractmethod
    def float_type_name(self) -> str:
        """浮点类型"""

    @abstractmethod
    def sample_distinct_values(
        self, expr: str, limit: int = 5, from_table: str | None = None
    ) -> str:
        """Aggregate: up to *limit* distinct stringified values, comma-joined.

        实现方可以对参数提额外要求（MySQL 必须给 ``from_table``：无界聚合会被``group_concat_max_len`` 截断）。
        """

    @abstractmethod
    def string_coalesce(self, expr: str, default: str) -> str:
        """String cast with an explicit NULL replacement (ClickHouse ``ifNull`` parity)."""

    @abstractmethod
    def any_value(self, expr: str) -> str:
        """Pick one value per group (ClickHouse ``any`` parity)."""

    @abstractmethod
    def try_numeric_or_zero(self, expr: str) -> str:
        """Parse-as-float with 0 fallback (ClickHouse ``toFloat64OrZero(toString(x))``)."""

    @abstractmethod
    def to_float(self, expr: str) -> str:
        """表达式转浮点。"""

    @abstractmethod
    def trim(self, expr: str) -> str:
        """去两端空白。"""

    @abstractmethod
    def count_if(self, predicate: str) -> str:
        """条件计数。"""

    @abstractmethod
    def count_distinct_if(self, expr: str, predicate: str) -> str:
        """条件去重计数。"""

    @abstractmethod
    def sum_if(self, expr: str, predicate: str) -> str:
        """条件求和（不满足谓词记 0）。"""

    @abstractmethod
    def safe_divide(self, numerator: str, denominator: str) -> str:
        """除零安全除法：分母为 0 时结果为 NULL。"""

    @abstractmethod
    def quantile(self, expr: str, q: float) -> str:
        """分位数聚合。仓不支持时抛 ``UnsupportedWarehouseFeature``"""

    # -- scalar casts & string primitives ------------------------------------

    @abstractmethod
    def string_cast(self, expr: str) -> str:
        """表达式转字符串。"""

    @abstractmethod
    def string_cast_default(self, expr: str) -> str:
        """String cast where NULL becomes ``''`` (ClickHouse ``assumeNotNull`` parity)."""

    @abstractmethod
    def residual_string_predicate(self, type_expr: str) -> str:
        """SQL predicate: the column type is a (residual, un-cast) string family type."""

    @abstractmethod
    def lowcard_cast(self, expr: str) -> str:
        """LowCardinality(String) cast where the warehouse has one; passthrough otherwise."""

    @abstractmethod
    def bool_to_int(self, bool_expr: str) -> str:
        """Turn a boolean expression into a 0/1 integer (never NULL for our callers)."""

    @abstractmethod
    def try_numeric(self, expr: str) -> str:
        """Parse a trimmed string as float; unparsable/NULL → NULL."""

    @abstractmethod
    def parse_datetime(self, expr: str) -> str:
        """Best-effort timestamp parse; unparsable/NULL → NULL."""

    @abstractmethod
    def stable_hash(self, expr: str) -> str:
        """确定性字符串哈希。"""

    @abstractmethod
    def regex_match(self, text: str, pattern: str, *, ignore_case: bool = False) -> str:
        """Case-sensitive regex by default, mirroring ClickHouse ``match``."""

    @abstractmethod
    def starts_with(self, text: str, prefix: str) -> str:
        """前缀布尔判定。"""

    @abstractmethod
    def ends_with(self, text: str, suffix: str) -> str:
        """后缀布尔判定。"""

    @abstractmethod
    def position_of(self, haystack: str, needle: str) -> str:
        """1-based first occurrence, 0 when absent (both dialects)."""

    @abstractmethod
    def join_key_equality(self, left: str, right: str) -> str:
        """User-key equality between two tables' columns（两表用户键的等值比较）."""

    # -- delimited list fields (the suite's multi-value convention) -----------

    @abstractmethod
    def term_indicator(self, col_ref: str, delimiter: str, term: str) -> str:
        """0/1 indicator: does the delimited string contain *term* as a whole element?"""

    @abstractmethod
    def list_length(self, col_ref: str, delimiter: str) -> str:
        """Element count of the delimited string.

        Parity note: ClickHouse ``length(splitByChar(d, assumeNotNull(x)))`` yields 1
        for both ``''`` and NULL (assumeNotNull → type default ``''``), so the MySQL
        formula must not "fix" that to 0.
        """

    @abstractmethod
    def list_is_empty(self, col_ref: str) -> str:
        """Boolean expression: element list is NULL or the empty string."""

    @abstractmethod
    def explode_terms(self, col_ref: str, delimiter: str, term_alias: str = "term") -> str:
        """FROM-clause fragment that yields one row per element of the delimited list."""

    # -- projection & DDL ----------------------------------------------------

    @abstractmethod
    def create_head(
        self,
        target: str,
        *,
        order_by: list[str] | tuple[str, ...] = (),
        settings: list[str] | tuple[str, ...] = (),
        column_ddl: list[str] | tuple[str, ...] | None = None,
    ) -> list[str]:
        """Statement prefixes that (re)create *target*; caller joins the SELECT body.

        The caller always joins the SELECT body as ``f"{last}\\nAS\\n{body}"``; the other
        returned prefixes are standalone statements (e.g. MySQL's leading DROP).
        """

    @abstractmethod
    def collect_output_tail(self) -> str:
        """Trailing clause that makes a submitted single SELECT return structured rows."""

    # -- 列对账（建表自检 gate） ----------------------------------------------

    @abstractmethod
    def column_reconciliation_sql(
        self,
        database: str,
        table: str,
        expected_columns: list[str] | tuple[str, ...],
    ) -> str:
        """返回布尔谓词：判断 *table* 在仓里的实际列集合 == *expected_columns*。"""


class ClickHouseProfile(WarehouseProfile):
    """ClickHouse 方言渲染"""

    dialect = "clickhouse"
    warehouse = "ClickHouse"
    uri_scheme = "clickhouse"
    catalog = Catalog(
        tables="system.tables",
        columns="system.columns",
        database_column="database",
        table_name_column="name",
        column_table_column="table",
        column_name_column="name",
        type_column="type",
        position_column="position",
    )
    capabilities = WarehouseCapabilities(
        create_or_replace=True,
        quantile_aggregate=True,
        except_select=True,
        settings_clause=True,
        identifier_max_len=None,
        row_overflow_mechanism="settings_overflow",
        execution_time_hint=None,
    )

    # -- identifiers ---------------------------------------------------------

    def quote_ident(self, name: str) -> str:
        return str(name)

    # -- aggregation primitives ----------------------------------------------

    def count_all(self) -> str:
        return "count()"

    @property
    def list_term_marker(self) -> str:
        return "splitByChar("

    def count_distinct(self, expr: str) -> str:
        return f"uniqExact({expr})"

    def replace_all(self, expr: str, needle: str, replacement: str) -> str:
        return f"replaceAll({expr}, {_quote(needle)}, {_quote(replacement)})"

    def replace_regex(self, expr: str, pattern: str, replacement: str) -> str:
        return f"replaceRegexpAll({expr}, {_quote(pattern)}, {_quote(replacement)})"

    def multi_if(self, branches: list[tuple[str, str]], else_value: str) -> str:
        flat = []
        for cond, value in branches:
            flat.extend([cond, value])
        flat.append(else_value)
        return f"multiIf({', '.join(flat)})"

    def sum_of_branches(self, branches: list[str] | tuple[str, ...]) -> str:
        inner = ",\n      ".join(branches)
        return f"arraySum([\n      {inner}\n    ])"

    def lowcard_type_name(self) -> str:
        return "LowCardinality(String)"

    def float_type_name(self) -> str:
        return "Float64"

    def sample_distinct_values(
        self, expr: str, limit: int = 5, from_table: str | None = None
    ) -> str:
        return (
            f"arrayStringConcat(arraySlice(arrayDistinct(groupArray(toString({expr}))), "
            f"1, {int(limit)}), ',')"
        )

    def string_coalesce(self, expr: str, default: str) -> str:
        return f"ifNull(toString({expr}), {default})"

    def any_value(self, expr: str) -> str:
        return f"any({expr})"

    def try_numeric_or_zero(self, expr: str) -> str:
        return f"toFloat64OrZero(toString({expr}))"

    def to_float(self, expr: str) -> str:
        return f"toFloat64({expr})"

    def trim(self, expr: str) -> str:
        return f"trimBoth({expr})"

    def count_if(self, predicate: str) -> str:
        return f"countIf({predicate})"

    def count_distinct_if(self, expr: str, predicate: str) -> str:
        return f"uniqExactIf({expr}, {predicate})"

    def sum_if(self, expr: str, predicate: str) -> str:
        return f"sumIf({expr}, {predicate})"

    def safe_divide(self, numerator: str, denominator: str) -> str:
        return f"if(({denominator}) = 0, NULL, ({numerator}) / ({denominator}))"

    def quantile(self, expr: str, q: float) -> str:
        if not self.capabilities.quantile_aggregate:
            raise UnsupportedWarehouseFeature(
                f"{self.warehouse} 没有 quantile 聚合函数：改走 profile 收集侧"
                "（拉原始值后本地算分位数）"
            )
        return f"quantile({q})({expr})"

    # -- scalar casts & string primitives ------------------------------------

    def string_cast(self, expr: str) -> str:
        return f"toString({expr})"

    def string_cast_default(self, expr: str) -> str:
        return f"toString(assumeNotNull({expr}))"

    def residual_string_predicate(self, type_expr: str) -> str:
        # 匹配 String / Nullable(String) / 无 LowCardinality 包装的 String 复合类型。
        return (
            f"{type_expr} IN ('String', 'Nullable(String)') OR ("
            f"position({type_expr}, 'String') > 0 "
            f"AND position({type_expr}, 'LowCardinality') = 0)"
        )

    def lowcard_cast(self, expr: str) -> str:
        return f"CAST({expr} AS LowCardinality(String))"

    def bool_to_int(self, bool_expr: str) -> str:
        return f"toUInt8({bool_expr})"

    def try_numeric(self, expr: str) -> str:
        return f"toFloat64OrNull(trimBoth(toString({expr})))"

    def parse_datetime(self, expr: str) -> str:
        return f"parseDateTimeBestEffortOrNull({expr})"

    def stable_hash(self, expr: str) -> str:
        return f"cityHash64({expr})"

    def regex_match(self, text: str, pattern: str, *, ignore_case: bool = False) -> str:
        body = f"(?i){pattern}" if ignore_case else pattern
        return f"match({text}, {_quote(body)})"

    def starts_with(self, text: str, prefix: str) -> str:
        return f"startsWith({text}, {_quote(prefix)})"

    def ends_with(self, text: str, suffix: str) -> str:
        return f"endsWith({text}, {_quote(suffix)})"

    def position_of(self, haystack: str, needle: str) -> str:
        return f"position({haystack}, {_quote(needle)})"

    def join_key_equality(self, left: str, right: str) -> str:
        return f"{left} = {right}"

    # -- delimited list fields (the suite's multi-value convention) -----------

    def term_indicator(self, col_ref: str, delimiter: str, term: str) -> str:
        return f"has(splitByChar({_quote(delimiter)}, assumeNotNull({col_ref})), {_quote(term)})"

    def list_length(self, col_ref: str, delimiter: str) -> str:
        return f"length(splitByChar({_quote(delimiter)}, assumeNotNull({col_ref})))"

    def list_is_empty(self, col_ref: str) -> str:
        return f"{col_ref} IS NULL OR toString({col_ref}) = ''"

    def explode_terms(self, col_ref: str, delimiter: str, term_alias: str = "term") -> str:
        return f"ARRAY JOIN splitByChar({_quote(delimiter)}, assumeNotNull({col_ref})) AS {term_alias}"

    # -- projection & DDL ----------------------------------------------------

    def create_head(
        self,
        target: str,
        *,
        order_by: list[str] | tuple[str, ...] = (),
        settings: list[str] | tuple[str, ...] = (),
        column_ddl: list[str] | tuple[str, ...] | None = None,
    ) -> list[str]:
        """``CREATE OR REPLACE TABLE ... ENGINE = MergeTree``（CTAS 无行宽限制，忽略 ``column_ddl``）。
        ``SETTINGS`` 透传（如 Nullable 排序键需要``allow_nullable_key = 1``）。
        """
        head = f"CREATE OR REPLACE TABLE {target}\nENGINE = MergeTree"
        if order_by:
            columns = [str(col) for col in order_by]
            sorting_key = ", ".join(columns)
            if len(columns) > 1:
                sorting_key = f"({sorting_key})"
            head += f"\nORDER BY {sorting_key}"
        if settings:
            head += f"\nSETTINGS {', '.join(str(item) for item in settings)}"
        return [head]

    def collect_output_tail(self) -> str:
        return "FORMAT JSON"

    # -- 列对账（建表自检 gate） ----------------------------------------------

    def column_reconciliation_sql(
        self,
        database: str,
        table: str,
        expected_columns: list[str] | tuple[str, ...],
    ) -> str:
        # 实际列集合 == 预期集合：两侧各自 arraySort 后比相等。
        return (
            f"arraySort((SELECT groupUniqArray({self.catalog.column_name_column}) "
            f"FROM <catalog_columns> WHERE {self._catalog_where(database, table)})) "
            f"= arraySort({self._string_array_literal(expected_columns)})"
        )

    def _string_array_literal(self, values: list[str] | tuple[str, ...]) -> str:
        """ClickHouse array-of-strings literal（内联预期列名清单用）。"""
        return "[" + ", ".join(_quote(value) for value in values) + "]"


class MySQLProfile(WarehouseProfile):
    """MySQL 方言渲染"""

    dialect = "mysql"
    warehouse = "MySQL"
    uri_scheme = "mysql"
    catalog = Catalog(
        tables="information_schema.tables",
        columns="information_schema.columns",
        database_column="table_schema",
        table_name_column="table_name",
        column_table_column="table_name",
        column_name_column="column_name",
        type_column="data_type",
        position_column="ordinal_position",
    )
    capabilities = WarehouseCapabilities(
        create_or_replace=False,
        quantile_aggregate=False,
        except_select=False,
        settings_clause=False,
        identifier_max_len=64,
        row_overflow_mechanism="execution_time_hint",
        execution_time_hint="MAX_EXECUTION_TIME({ms})",
    )

    # -- identifiers ---------------------------------------------------------

    def quote_ident(self, name: str) -> str:
        return "`" + str(name).replace("`", "``") + "`"

    # -- aggregation primitives ----------------------------------------------

    def count_all(self) -> str:
        return "COUNT(*)"

    @property
    def list_term_marker(self) -> str:
        return "FIND_IN_SET("

    def count_distinct(self, expr: str) -> str:
        return f"COUNT(DISTINCT {expr})"

    def replace_all(self, expr: str, needle: str, replacement: str) -> str:
        return f"REPLACE({expr}, {_quote(needle)}, {_quote(replacement)})"

    def replace_regex(self, expr: str, pattern: str, replacement: str) -> str:
        return f"REGEXP_REPLACE({expr}, {_quote(pattern)}, {_quote(replacement)})"

    def multi_if(self, branches: list[tuple[str, str]], else_value: str) -> str:
        whens = " ".join(
            f"WHEN {cond} THEN {value}" for cond, value in branches
        )
        return f"CASE {whens} ELSE {else_value} END"

    def sum_of_branches(self, branches: list[str] | tuple[str, ...]) -> str:
        # 无 arraySum，也无 CH 的 AST 深度限制：括号 ``+`` 链语义相同。
        return "(\n      " + "\n    + ".join(f"({branch})" for branch in branches) + "\n    )"

    def lowcard_type_name(self) -> str:
        return "CHAR"

    def float_type_name(self) -> str:
        return "DOUBLE"

    def sample_distinct_values(
        self, expr: str, limit: int = 5, from_table: str | None = None
    ) -> str:
        """Aggregate: up to *limit* distinct stringified values, comma-joined.

        MySQL bounds the aggregation inside a derived table first: GROUP_CONCAT over an
        unbounded DISTINCT set is cut at ``group_concat_max_len`` (default 1024) and
        escalates to error 1260 in strict mode, so the rows are limited *before*
        concatenation and each value is capped at 128 characters to stay under the
        default budget.
        """
        if not from_table:
            raise ValueError(
                "MySQL sample_distinct_values 需要 from_table：无界的 GROUP_CONCAT(DISTINCT ...) "
                "会被 group_concat_max_len 截断报错"
            )
        #按一个字符 4 字节预算：5 个样本 × 48 字符 × 4 字节 + 4 个逗号分隔符 = 964 < 1024（默认group_concat_max_len）
        cast = f"LEFT(CAST({expr} AS CHAR), 48)"
        return (
            f"(SELECT GROUP_CONCAT(val SEPARATOR ',') FROM "
            f"(SELECT DISTINCT {cast} AS val FROM {from_table} "
            f"ORDER BY val LIMIT {int(limit)}) AS sample_values)"
        )

    def string_coalesce(self, expr: str, default: str) -> str:
        return f"COALESCE(CAST({expr} AS CHAR), {default})"

    def any_value(self, expr: str) -> str:
        return f"MAX({expr})"

    def try_numeric_or_zero(self, expr: str) -> str:
        return f"COALESCE({self.try_numeric(expr)}, 0)"

    def to_float(self, expr: str) -> str:
        return f"CAST({expr} AS DOUBLE)"

    def trim(self, expr: str) -> str:
        return f"TRIM({expr})"

    def count_if(self, predicate: str) -> str:
        return f"COUNT(CASE WHEN {predicate} THEN 1 END)"

    def count_distinct_if(self, expr: str, predicate: str) -> str:
        return f"COUNT(DISTINCT CASE WHEN {predicate} THEN {expr} END)"

    def sum_if(self, expr: str, predicate: str) -> str:
        return f"SUM(CASE WHEN {predicate} THEN {expr} ELSE 0 END)"

    def safe_divide(self, numerator: str, denominator: str) -> str:
        return f"IF(({denominator}) = 0, NULL, ({numerator}) / ({denominator}))"

    def quantile(self, expr: str, q: float) -> str:
        if not self.capabilities.quantile_aggregate:
            raise UnsupportedWarehouseFeature(
                f"{self.warehouse} 没有 quantile 聚合函数：改走 profile 收集侧"
                "（拉原始值后本地算分位数）"
            )
        return f"quantile({q})({expr})"  # pragma: no cover - capabilities 恒为 False

    # -- scalar casts & string primitives ------------------------------------

    def string_cast(self, expr: str) -> str:
        return f"CAST({expr} AS CHAR)"

    def string_cast_default(self, expr: str) -> str:
        return f"CAST(IFNULL({expr}, '') AS CHAR)"

    def residual_string_predicate(self, type_expr: str) -> str:
        # char/text 家族加 enum（MySQL 的 enum 可被 max() 直接聚合，是普通字符串列）。
        family = (
            "'char', 'varchar', 'binary', 'varbinary', "
            "'tinytext', 'text', 'mediumtext', 'longtext', 'enum'"
        )
        return f"{type_expr} IN ({family})"

    def lowcard_cast(self, expr: str) -> str:
        return expr

    def bool_to_int(self, bool_expr: str) -> str:
        return f"IF({bool_expr}, 1, 0)"

    def try_numeric(self, expr: str) -> str:
        cast = self.string_cast(expr)
        trimmed = f"TRIM({cast})"
        pattern = (
            r"^[+-]?([0-9]+\\.?[0-9]*|\\.[0-9]+)([eE][+-]?[0-9]+)?$"
        )
        return (
            f"CASE WHEN {trimmed} REGEXP '{pattern}' "
            f"THEN CAST({trimmed} AS DOUBLE) ELSE NULL END"
        )

    def parse_datetime(self, expr: str) -> str:
        return f"CAST(TRIM(CAST({expr} AS CHAR)) AS DATETIME)"

    def stable_hash(self, expr: str) -> str:
        return f"MD5({expr})"

    def regex_match(self, text: str, pattern: str, *, ignore_case: bool = False) -> str:
        flags = "i" if ignore_case else "c"
        return f"REGEXP_LIKE({text}, {_quote(pattern)}, '{flags}')"

    def starts_with(self, text: str, prefix: str) -> str:
        return f"LEFT({text}, {len(prefix)}) = {_quote(prefix)}"

    def ends_with(self, text: str, suffix: str) -> str:
        return f"RIGHT({text}, {len(suffix)}) = {_quote(suffix)}"

    def position_of(self, haystack: str, needle: str) -> str:
        return f"LOCATE({_quote(needle)}, {haystack})"

    def join_key_equality(self, left: str, right: str) -> str:
        return f"{left} = CONVERT({right} USING utf8mb4) COLLATE utf8mb4_bin"

    # -- delimited list fields (the suite's multi-value convention) -----------

    def _mysql_list_parts(self, col_ref: str, delimiter: str) -> tuple[str, str]:
        """Return ``(quoted_delimiter, comma_view)``; comma view = delimiter as ','."""
        quoted = _quote(delimiter)
        return quoted, f"REPLACE({col_ref}, {quoted}, ',')"

    def term_indicator(self, col_ref: str, delimiter: str, term: str) -> str:
        # ``IF(NULL, 1, 0)`` 把 FIND_IN_SET 的 NULL 折成 0，与 ClickHouse ``has`` 对 NULL 输入的结果对齐。
        _quoted, comma_view = self._mysql_list_parts(col_ref, delimiter)
        return f"IF(FIND_IN_SET({_quote(term)}, {comma_view}) > 0, 1, 0)"

    def list_length(self, col_ref: str, delimiter: str) -> str:
        # 不把空串/NULL 的历史 1 修成 0（与 ClickHouse assumeNotNull 语义对齐）。
        quoted, _ = self._mysql_list_parts(col_ref, delimiter)
        return (
            f"IF({col_ref} IS NULL OR CHAR_LENGTH({col_ref}) = 0, 1, "
            f"CHAR_LENGTH({col_ref}) - CHAR_LENGTH(REPLACE({col_ref}, {quoted}, '')) + 1)"
        )

    def list_is_empty(self, col_ref: str) -> str:
        return f"{col_ref} IS NULL OR CAST({col_ref} AS CHAR) = ''"

    def explode_terms(self, col_ref: str, delimiter: str, term_alias: str = "term") -> str:
        if len(delimiter) != 1:
            raise ValueError("MySQL 列表分隔符必须是单字符（与 ClickHouse splitByChar 对齐）")
        cast = self.string_cast(f"IFNULL({col_ref}, '')")
        escaped = (
            f"REPLACE(REPLACE(REPLACE({cast}, '\\\\', '\\\\\\\\'), '\"', '\\\\\"'), "
            f"{_quote(delimiter)}, '\",\"')"
        )
        json_array = f"CONCAT('[\"', {escaped}, '\"]')"
        return (
            f", JSON_TABLE({json_array}, '$[*]' "
            f"COLUMNS({term_alias} VARCHAR(255) PATH '$')) AS jt"
        )

    # -- projection & DDL ----------------------------------------------------

    def create_head(
        self,
        target: str,
        *,
        order_by: list[str] | tuple[str, ...] = (),
        settings: list[str] | tuple[str, ...] = (),
        column_ddl: list[str] | tuple[str, ...] | None = None,
    ) -> list[str]:
        """``DROP TABLE IF EXISTS`` + ``CREATE TABLE``。
        *column_ddl*（形如``"``col` TEXT"`` 的行）切换成显式类型建表。
        ``order_by`` / ``settings`` 忽略。
        """
        if column_ddl:
            body = (
                f"CREATE TABLE {target} (\n    "
                + ",\n    ".join(str(line) for line in column_ddl)
                + "\n)"
            )
            return [f"DROP TABLE IF EXISTS {target}", body]
        return [f"DROP TABLE IF EXISTS {target}", f"CREATE TABLE {target}"]

    def collect_output_tail(self) -> str:
        # 没有输出格式子句，模板里的 FORMAT JSON 记号由 ormalize_collect_format 剥离，否则报错。
        return ""

    # -- 列对账（建表自检 gate） ----------------------------------------------

    def column_reconciliation_sql(
        self,
        database: str,
        table: str,
        expected_columns: list[str] | tuple[str, ...],
    ) -> str:
        """由于MySQL同表列名天然唯一，实际列数 == 预期列数 且 预期清单全部存在，列对账即通过。
        不使用宽表几百列做 GROUP_CONCAT : 会被 group_concat_max_len 截断报错。"""
        where = self._catalog_where(database, table)
        expected_quoted = ", ".join(_quote(name) for name in expected_columns)
        n_columns = len(expected_columns)
        return (
            f"(SELECT COUNT(*) FROM <catalog_columns> WHERE {where}) = {n_columns} "
            f"AND (SELECT COUNT(*) FROM <catalog_columns> WHERE {where} "
            f"AND {self.catalog.column_name_column} IN ({expected_quoted})) = {n_columns}"
        )


SUPPORTED_DIALECTS = tuple(_DIALECT_REGISTRY)

_INSTANCES: dict[str, WarehouseProfile] = {}


def get_profile(dialect: str) -> WarehouseProfile:
    key = str(dialect or "").strip().lower()
    cls = _DIALECT_REGISTRY.get(key)
    if cls is None:
        raise ValueError(
            f"未知仓方言 {dialect!r}；支持：{', '.join(_DIALECT_REGISTRY)}。"
            "新仓在 sql_dialect.py 定义 WarehouseProfile 子类（声明 dialect 即自动登记），"
            "再通过 --warehouse 参数启用。"
        )
    profile = _INSTANCES.get(key)
    if profile is None:
        profile = cls()
        _INSTANCES[key] = profile
    return profile


def profile_from_data_source(data_source: dict[str, Any]) -> WarehouseProfile:
    """Resolve the profile from a ``data_source.json`` body.

    ``dialect`` is authoritative; older bodies are inferred from ``uri_scheme`` /
    ``warehouse``. Unknown values fail loudly — never a silent ClickHouse default.
    """
    if not isinstance(data_source, dict):
        raise ValueError("data_source.json 必须是 JSON 对象")
    dialect = str(data_source.get("dialect") or "").strip().lower()
    if not dialect:
        for key in (data_source.get("uri_scheme"), data_source.get("warehouse")):
            candidate = str(key or "").strip().lower()
            if candidate in _DIALECT_REGISTRY:
                dialect = candidate
                break
    if not dialect:
        raise ValueError(
            "data_source.json 缺少 dialect/uri_scheme/warehouse，无法确定仓方言；"
            f"重新运行 materialize_scene.py（--warehouse 取值：{', '.join(_DIALECT_REGISTRY)}）"
        )
    return get_profile(dialect)


# ---------------------------------------------------------------------------
# Logical types (contract level, shared by both dialects)
# ---------------------------------------------------------------------------

_LOGICAL_TYPES = ("numeric", "datetime", "bool", "string", "complex")

_CH_TYPE_RE = re.compile(r"^(Nullable|LowCardinality)\((.+)\)$", re.I)

_CH_NUMERIC = re.compile(r"^(U?Int\d+|Float\d+|BFloat16|Decimal)", re.I)
_CH_DATETIME = re.compile(r"^(Date|DateTime)", re.I)
_CH_BOOL = re.compile(r"^(Bool|Boolean)$", re.I)
_CH_STRING = re.compile(r"^(String|FixedString)", re.I)
_CH_COMPLEX = re.compile(r"^(Array|Map|Tuple|Nested|Enum|AggregateFunction|SimpleAggregateFunction|JSON)", re.I)

_MYSQL_NUMERIC = re.compile(r"^(tinyint|smallint|mediumint|int|integer|bigint|float|double|decimal|numeric)\b", re.I)
_MYSQL_DATETIME = re.compile(r"^(date|datetime|timestamp|time|year)\b", re.I)
_MYSQL_STRING = re.compile(r"^(char|varchar|binary|varbinary|text|tinytext|mediumtext|longtext|enum)\b", re.I)
_MYSQL_COMPLEX = re.compile(r"^(json|set|bit|geometry|blob|tinyblob|mediumblob|longblob)\b", re.I)


def logical_type(data_type: str) -> str:
    """Map a physical column type (any supported dialect) to a logical category.

    Contracts and gates compare these categories, never brand type names. 
    """
    text = str(data_type or "").strip()
    if not text:
        return "complex"
    # Peel wrapper constructors (ClickHouse): Nullable(x), LowCardinality(x), Decimal(18, 4).
    while True:
        match = _CH_TYPE_RE.match(text)
        if match is None:
            break
        text = match.group(2).strip()
    text = re.split(r"\(", text, 1)[0].strip()

    if _CH_NUMERIC.match(text) or _MYSQL_NUMERIC.match(text):
        return "numeric"
    if _CH_DATETIME.match(text) or _MYSQL_DATETIME.match(text):
        return "datetime"
    if _CH_BOOL.match(text):
        return "bool"
    if _CH_STRING.match(text) or _MYSQL_STRING.match(text):
        return "string"
    if _CH_COMPLEX.match(text) or _MYSQL_COMPLEX.match(text):
        return "complex"
    return "complex"


_DDL_FLOAT_RE = re.compile(r"^(float|double|real|decimal|numeric|bfloat)", re.IGNORECASE)
_DDL_INT_RE = re.compile(r"^(u?int\d*|tinyint|smallint|mediumint|bigint|integer)", re.IGNORECASE)


def ddl_type(data_type: str) -> str:
    """MySQL DDL column type for a source or feature output type.

    Wide-table safe by design: floats map to DOUBLE, integer-ish types to BIGINT (CSV
    renders ``1`` not ``1.0``, which downstream label parsing depends on), datetimes to
    DATETIME, booleans to TINYINT, and everything string-ish / unknown to TEXT — the
    only column family that keeps a several-hundred-column table under the 65535-byte
    row-definition limit. ClickHouse callers never need this (CTAS has no row limit).
    """
    text = str(data_type or "").strip()
    while True:
        match = _CH_TYPE_RE.match(text)
        if match is None:
            break
        text = match.group(2).strip()
    text = re.split(r"\(", text, 1)[0].strip()
    if _DDL_FLOAT_RE.match(text):
        return "DOUBLE"
    if _DDL_INT_RE.match(text):
        return "BIGINT"
    if _CH_DATETIME.match(text) or _MYSQL_DATETIME.match(text):
        return "DATETIME"
    if _CH_BOOL.match(text):
        return "TINYINT"
    return "TEXT"


_COLLECT_FORMAT_RE = re.compile(r"\s*\bFORMAT\s+JSON\b\s*(?=;)", re.IGNORECASE)


def normalize_collect_format(sql: str, profile: WarehouseProfile) -> str:
    """Strip ClickHouse ``FORMAT JSON`` tails from *sql* unless the profile uses them."""
    if profile.collect_output_tail():
        return sql
    return _COLLECT_FORMAT_RE.sub("", sql)


# ---------------------------------------------------------------------------
# Materialization helpers
# ---------------------------------------------------------------------------


def render_data_source_md(profile: WarehouseProfile) -> str:
    """Render the workspace ``data_source.md`` from a profile (no brand prose)."""
    c = profile.catalog
    lines = [
        "# 仓占位符",
        "",
        f"本文件由 `materialize_scene.py --warehouse {profile.dialect}` 从仓 profile 渲染，"
        "不要手改；换仓改参数后重新物化。",
        "Skill 只使用占位符，不绑定仓品牌；逻辑算子的方言编译见工作区 `sql_cookbook.md`。",
        "",
        "## 占位符",
        "",
        "| 占位符 | 含义 | 当前取值 |",
        "|---|---|---|",
        f"| `<resource_id>` | SQL MCP 资源 id | `{profile.resource_id}` |",
        f"| `<warehouse>` | 仓显示名，仅供方言编译 | `{profile.warehouse}` |",
        f"| `<table_kind>` | receipt 表产物 kind | `{profile.table_kind}` |",
        f"| `<uri_scheme>` | receipt URI 协议 | `{profile.uri_scheme}` |",
        f"| `<catalog_tables>` | 表清单关系 | `{c.tables}` |",
        f"| `<catalog_columns>` | 列清单关系 | `{c.columns}` |",
        "| `{{source_database}}` | 只读源库 | 任务参数 |",
        "| `{{output_database}}` | 产物库 | 任务参数 |",
        "",
        "## 元数据映射",
        "",
        "| 字段 | 当前映射 |",
        "|---|---|",
        f"| 库名列 `<database_expr>` | `{c.database_column}` |",
        f"| tables 表名列 `<table_name_expr>` | `{c.table_name_column}` |",
        f"| columns 表名列 `<table_name_expr>` | `{c.column_table_column}` |",
        f"| 列名列 `<column_name_expr>` | `{c.column_name_column}` |",
        f"| 类型列 `<data_type_expr>` | `{c.type_column}` |",
        f"| 列顺序号 `<column_position_expr>` | `{c.position_column or '（无，ORDER BY 只保留 table_name）'}` |",
        "",
        f"URI 格式为 `<uri_scheme>://<output_database>/<table>`。",
    ]
    return "\n".join(lines) + "\n"


def _quote(value: str) -> str:
    return "'" + str(value).replace("\\", "\\\\").replace("'", "''") + "'"
