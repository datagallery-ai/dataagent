"""sql_dialect.py 的基础契约测试：方言登记/解析 + 每方言代表性渲染。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_SUITE_ROOT = (
    Path(__file__).resolve().parents[3]
    / "dataagent"
    / "core"
    / "suite"
    / "builtin_suites"
    / "data_analysis"
)
_SCRIPT = _SUITE_ROOT / "sql_dialect.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("sql_dialect_under_test", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("sql_dialect_under_test", module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def sd():
    return _load_module()


@pytest.fixture(scope="module")
def ch(sd):
    return sd.get_profile("clickhouse")


@pytest.fixture(scope="module")
def my(sd):
    return sd.get_profile("mysql")


# ---------------------------------------------------------------------------
# 方言登记与 data_source 解析
# ---------------------------------------------------------------------------


def test_get_profile_registry_and_singleton(sd) -> None:
    for dialect in sd.SUPPORTED_DIALECTS:
        profile = sd.get_profile(dialect)
        assert profile.dialect == dialect
        # 登记键大小写归一，实例是单例。
        assert sd.get_profile(dialect.upper()) is profile
    with pytest.raises(ValueError, match="未知仓方言"):
        sd.get_profile("oracle")


def test_profile_from_data_source(sd) -> None:
    assert sd.profile_from_data_source({"dialect": "mysql"}).dialect == "mysql"
    # 旧版包体没有 dialect 键：按 warehouse / uri_scheme 推断。
    legacy = sd.profile_from_data_source({"warehouse": "ClickHouse", "uri_scheme": "clickhouse"})
    assert legacy.dialect == "clickhouse"
    with pytest.raises(ValueError):
        sd.profile_from_data_source({"resource_id": "sql_warehouse"})


def test_data_source_payload_identity(ch, my) -> None:
    payload = my.data_source_payload()
    for key in (
        "dialect",
        "resource_id",
        "warehouse",
        "table_kind",
        "uri_scheme",
        "catalog_tables",
        "catalog_columns",
    ):
        assert key in payload, key
    assert payload["dialect"] == "mysql"
    assert payload["catalog_columns"] == "information_schema.columns"
    ch_payload = ch.data_source_payload()
    assert ch_payload["dialect"] == "clickhouse"
    assert ch_payload["catalog_columns"] == "system.columns"


# ---------------------------------------------------------------------------
# 代表性渲染（每方言挑一组最有区分度的方法）
# ---------------------------------------------------------------------------


def test_clickhouse_rendering(ch) -> None:
    assert ch.quote_ident("user_id") == "user_id"
    assert ch.count_all() == "count()"
    assert ch.count_if("a > 1") == "countIf(a > 1)"
    assert ch.string_cast("x") == "toString(x)"
    assert ch.bool_to_int("x IS NULL") == "toUInt8(x IS NULL)"
    assert ch.stable_hash("x") == "cityHash64(x)"
    assert ch.collect_output_tail() == "FORMAT JSON"
    stmts = ch.materialize_statements("db.t", "SELECT 1", order_by=("x",))
    assert len(stmts) == 1
    assert stmts[0].startswith("CREATE OR REPLACE TABLE db.t")
    assert "ENGINE = MergeTree" in stmts[0]


def test_mysql_rendering(my) -> None:
    assert my.quote_ident("select") == "`select`"
    assert my.quote_ident("we`ird") == "`we``ird`"
    assert my.count_all() == "COUNT(*)"
    assert my.count_if("a > 1") == "COUNT(CASE WHEN a > 1 THEN 1 END)"
    assert my.string_cast("x") == "CAST(x AS CHAR)"
    assert my.stable_hash("x") == "MD5(x)"
    assert my.collect_output_tail() == ""
    stmts = my.materialize_statements("db.t", "SELECT 1")
    assert stmts == ["DROP TABLE IF EXISTS db.t", "CREATE TABLE db.t\nAS\nSELECT 1"]


# ---------------------------------------------------------------------------
# 标识符限长与能力开关
# ---------------------------------------------------------------------------


def test_safe_identifier_respects_identifier_max_len(ch, my) -> None:
    long_name = "w_user_interest_models_term_" + "x" * 60
    short = my.safe_identifier(long_name)
    assert short != long_name
    assert len(short) <= 64
    assert my.safe_identifier(long_name) == short  # 截断是确定性的
    assert my.safe_identifier("age") == "age"
    assert ch.safe_identifier(long_name) == long_name  # CH 无标识符长度限制


def test_unsupported_feature_raises_loudly(sd, my, ch) -> None:
    with pytest.raises(sd.UnsupportedWarehouseFeature):
        my.quantile("x", 0.9)  # MySQL 没有分位数聚合原语
    assert ch.quantile("x", 0.9) == "quantile(0.9)(x)"


# ---------------------------------------------------------------------------
# 类型映射（逻辑类型与 DDL 类型，数据驱动）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("String", "string"),
        ("LowCardinality(String)", "string"),
        ("FixedString(16)", "string"),
        ("Nullable(Int64)", "numeric"),
        ("UInt8", "numeric"),
        ("Float64", "numeric"),
        ("Decimal(18, 4)", "numeric"),
        ("DateTime64(3)", "datetime"),
        ("Date32", "datetime"),
        ("Bool", "bool"),
        ("Array(String)", "complex"),
        ("Enum8('a' = 1)", "complex"),
        ("Map(String, String)", "complex"),
        ("varchar(255)", "string"),
        ("TEXT", "string"),
        ("bigint", "numeric"),
        ("DOUBLE", "numeric"),
        ("datetime", "datetime"),
        ("timestamp", "datetime"),
        ("enum", "string"),
        ("json", "complex"),
        ("set", "complex"),
        ("", "complex"),
        ("weirdtype", "complex"),
    ],
)
def test_logical_type_mapping(sd, raw: str, expected: str) -> None:
    assert sd.logical_type(raw) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Float64", "DOUBLE"),
        ("Nullable(Float64)", "DOUBLE"),
        ("Double", "DOUBLE"),
        ("Decimal(18,4)", "DOUBLE"),
        ("double", "DOUBLE"),
        ("UInt8", "BIGINT"),
        ("UInt64", "BIGINT"),
        ("Int32", "BIGINT"),
        ("bigint", "BIGINT"),
        ("tinyint(1)", "BIGINT"),
        ("DateTime", "DATETIME"),
        ("Nullable(DateTime)", "DATETIME"),
        ("datetime", "DATETIME"),
        ("Date", "DATETIME"),
        ("timestamp", "DATETIME"),
        ("Bool", "TINYINT"),
        ("String", "TEXT"),
        ("Nullable(String)", "TEXT"),
        ("varchar(255)", "TEXT"),
        ("text", "TEXT"),
        ("LowCardinality(String)", "TEXT"),
        ("enum('a','b')", "TEXT"),
        ("Unknown", "TEXT"),
        ("", "TEXT"),
    ],
)
def test_ddl_type_mapping(sd, raw: str, expected: str) -> None:
    assert sd.ddl_type(raw) == expected
