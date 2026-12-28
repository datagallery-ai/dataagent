"""Tests for the multi-table validation plan, ledger and rewrite helpers."""

import json
import sys
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1] / "dataagent/plugins/de-agent"
if str(PLUGIN) not in sys.path:
    sys.path.insert(0, str(PLUGIN))

from utils.sql_validation_plan import (  # noqa: E402
    MODE_FULL,
    MODE_SCHEMA_ONLY,
    PlanError,
    build_plan,
    decide_upstream_mode,
    declared_columns,
    dependency_closure,
    derive_edges,
    discover_units,
    find_duplicate_targets,
    last_segment,
    load_manifest,
    projected_columns,
    referenced_columns,
    source_references,
    temp_table_name_for,
    topological_order,
)
from utils.sql_validation_rewrite import (  # noqa: E402
    check_rewrite_complete,
    has_range_partition_filter,
    inject_partition_filter,
    is_temp_table,
    partition_predicates,
    rewrite_source_references,
)
from utils.sql_validation_state import Ledger, UnitLedger  # noqa: E402

DDL_A = """CREATE EXTERNAL TABLE IF NOT EXISTS biads.ads_profile (
user_id STRING COMMENT '用户', age INT COMMENT '年龄'
) COMMENT '画像' PARTITIONED BY (pt_d STRING COMMENT '天分区') STORED AS ORC"""

DDL_B = """CREATE EXTERNAL TABLE IF NOT EXISTS biads.ads_feature (
user_id STRING COMMENT '用户', age_v2 INT COMMENT '年龄'
) COMMENT '特征' PARTITIONED BY (pt_d STRING COMMENT '天分区') STORED AS ORC"""

DML_A = (
    "INSERT OVERWRITE biads.ads_profile PARTITION (pt_d='$date') SELECT user_id, age FROM dwd.src"
)

DML_B = (
    "INSERT OVERWRITE biads.ads_feature PARTITION (pt_d='$date') "
    "SELECT user_id, age_v2 FROM biads.ads_profile"
)

DML_B_PLAIN = (
    "INSERT OVERWRITE biads.ads_feature PARTITION (pt_d='$date') "
    "SELECT user_id, age FROM biads.ads_profile"
)


def write_pair(folder: Path, ddl_name: str, ddl: str, dml_name: str, dml: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / ddl_name).write_text(ddl, encoding="utf-8")
    (folder / dml_name).write_text(dml, encoding="utf-8")


# ---------------------------------------------------------------------------
# Unit discovery
# ---------------------------------------------------------------------------


def test_discover_units_pairs_by_target_table(tmp_path):
    write_pair(tmp_path, "create_ads_profile.sql", DDL_A, "insert_ads_profile.sql", DML_A)
    units = discover_units(tmp_path)
    assert list(units) == ["biads_ads_profile"]
    unit = units["biads_ads_profile"]
    assert unit.target_table == "biads.ads_profile"
    assert unit.is_complete is True


def test_discover_units_reports_unpaired_deliverables(tmp_path):
    (tmp_path / "create_ads_profile.sql").write_text(DDL_A, encoding="utf-8")
    units = discover_units(tmp_path)
    unit = units["biads_ads_profile"]
    assert unit.is_complete is False
    assert "缺少配对的 INSERT" in unit.note


def test_discover_units_reads_from_sql_folder(tmp_path):
    write_pair(tmp_path / "sql", "create_ads_profile.sql", DDL_A, "insert_ads_profile.sql", DML_A)
    units = discover_units(tmp_path)
    assert "biads_ads_profile" in units


def test_discover_units_pairs_dml_without_ddl(tmp_path):
    (tmp_path / "insert_ads_feature.sql").write_text(DML_B, encoding="utf-8")
    units = discover_units(tmp_path)
    assert "biads_ads_feature" in units
    assert "缺少配对的 CREATE TABLE" in units["biads_ads_feature"].note


# ---------------------------------------------------------------------------
# Dependency edges
# ---------------------------------------------------------------------------


def test_derive_edges_links_downstream_to_upstream(tmp_path):
    write_pair(tmp_path, "create_ads_profile.sql", DDL_A, "insert_ads_profile.sql", DML_A)
    write_pair(tmp_path, "create_ads_feature.sql", DDL_B, "insert_ads_feature.sql", DML_B)
    units = discover_units(tmp_path)
    edges = derive_edges(units)
    assert edges["biads_ads_feature"] == ("biads_ads_profile",)
    assert edges["biads_ads_profile"] == ()


def test_topological_order_puts_upstream_first(tmp_path):
    write_pair(tmp_path, "create_ads_profile.sql", DDL_A, "insert_ads_profile.sql", DML_A)
    write_pair(tmp_path, "create_ads_feature.sql", DDL_B, "insert_ads_feature.sql", DML_B)
    units = discover_units(tmp_path)
    order = topological_order(derive_edges(units))
    assert order.index("biads_ads_profile") < order.index("biads_ads_feature")


def test_topological_order_rejects_cycles():
    with pytest.raises(PlanError, match="循环依赖"):
        topological_order({"a": ("b",), "b": ("a",)})


def test_dependency_closure_expands_upstream():
    edges = {"c": ("b",), "b": ("a",), "a": ()}
    assert dependency_closure(["c"], edges) == ["a", "b", "c"]


def test_find_duplicate_targets_detects_last_segment_collision(tmp_path):
    write_pair(
        tmp_path,
        "create_ads_x.sql",
        DDL_A.replace("biads.ads_profile", "biads.ads_x"),
        "insert_ads_x.sql",
        DML_A.replace("biads.ads_profile", "biads.ads_x"),
    )
    write_pair(
        tmp_path,
        "create_ads_y.sql",
        DDL_B.replace("biads.ads_feature", "other.ads_x"),
        "insert_ads_y.sql",
        DML_B.replace("biads.ads_feature", "other.ads_x"),
    )
    units = discover_units(tmp_path)
    assert find_duplicate_targets(units) == ["ads_x"]


# ---------------------------------------------------------------------------
# Upstream execution mode
# ---------------------------------------------------------------------------


def test_upstream_runs_ddl_only_when_consumer_reads_declared_columns(tmp_path):
    write_pair(tmp_path, "create_ads_profile.sql", DDL_A, "insert_ads_profile.sql", DML_A)
    write_pair(tmp_path, "create_ads_feature.sql", DDL_B, "insert_ads_feature.sql", DML_B_PLAIN)
    units = discover_units(tmp_path)
    edges = derive_edges(units)
    decide_upstream_mode(units, edges)
    assert units["biads_ads_profile"].mode == MODE_SCHEMA_ONLY
    assert units["biads_ads_feature"].mode == MODE_FULL


def test_upstream_runs_dml_when_consumer_reads_projected_alias(tmp_path):
    write_pair(tmp_path, "create_ads_profile.sql", DDL_A, "insert_ads_profile.sql", DML_A)
    write_pair(tmp_path, "create_ads_feature.sql", DDL_B, "insert_ads_feature.sql", DML_B)
    units = discover_units(tmp_path)
    edges = derive_edges(units)
    decide_upstream_mode(units, edges)
    assert units["biads_ads_profile"].mode == MODE_FULL


def test_leaf_unit_always_runs_full(tmp_path):
    write_pair(tmp_path, "create_ads_profile.sql", DDL_A, "insert_ads_profile.sql", DML_A)
    units = discover_units(tmp_path)
    edges = derive_edges(units)
    decide_upstream_mode(units, edges)
    assert units["biads_ads_profile"].mode == MODE_FULL


def test_star_projection_forces_full_mode(tmp_path):
    write_pair(tmp_path, "create_ads_profile.sql", DDL_A, "insert_ads_profile.sql", DML_A)
    write_pair(
        tmp_path,
        "create_ads_feature.sql",
        DDL_B,
        "insert_ads_feature.sql",
        "INSERT OVERWRITE biads.ads_feature PARTITION (pt_d='$date') "
        "SELECT * FROM biads.ads_profile",
    )
    units = discover_units(tmp_path)
    edges = derive_edges(units)
    decide_upstream_mode(units, edges)
    assert units["biads_ads_profile"].mode == MODE_FULL


def test_consumer_reading_unknown_column_forces_full_mode(tmp_path):
    write_pair(tmp_path, "create_ads_profile.sql", DDL_A, "insert_ads_profile.sql", DML_A)
    write_pair(
        tmp_path,
        "create_ads_feature.sql",
        DDL_B,
        "insert_ads_feature.sql",
        "INSERT OVERWRITE biads.ads_feature PARTITION (pt_d='$date') "
        "SELECT user_id, missing_col FROM biads.ads_profile",
    )
    units = discover_units(tmp_path)
    edges = derive_edges(units)
    decide_upstream_mode(units, edges)
    assert units["biads_ads_profile"].mode == MODE_FULL


# ---------------------------------------------------------------------------
# Column extraction
# ---------------------------------------------------------------------------


def test_declared_columns_excludes_partition_columns():
    assert declared_columns(DDL_A) == {"user_id", "age"}


def test_projected_columns_reads_aliases():
    assert projected_columns(DML_B) == {"user_id", "age_v2"}


def test_referenced_columns_scopes_by_table():
    sql = "INSERT OVERWRITE t SELECT a.x, b.y FROM biads.ads_profile a JOIN dwd.src b ON 1=1"
    assert referenced_columns(sql, "ads_profile") == {"x"}


def test_source_references_finds_every_table():
    sql = "INSERT OVERWRITE t SELECT a FROM dwd.src JOIN biads.ads_profile ON 1=1"
    assert source_references(sql) == {"src", "ads_profile"}


# ---------------------------------------------------------------------------
# Identifier helpers
# ---------------------------------------------------------------------------


def test_temp_table_name_uses_last_segment():
    name = temp_table_name_for(
        "biads.ads_user_profile_ds",
        user_account="alice",
        partition_date="20270101",
        table_suffix="",
    )
    assert name == "adhoctemp.tmp_alice_20270101_ads_user_profile_ds"


def test_last_segment_strips_backticks():
    assert last_segment("`biads`.`ads_x`") == "ads_x"


# ---------------------------------------------------------------------------
# Rewrite
# ---------------------------------------------------------------------------


def test_rewrite_source_references_replaces_table():
    sql, applied = rewrite_source_references(
        DML_B, replacements={"ads_profile": "adhoctemp.tmp_alice_20270101_ads_profile"}
    )
    assert "adhoctemp.tmp_alice_20270101_ads_profile" in sql
    assert "biads.ads_profile" not in sql
    assert len(applied) == 1


def test_rewrite_keeps_unrelated_sources():
    sql, _ = rewrite_source_references(
        "INSERT OVERWRITE t SELECT a FROM dwd.src JOIN biads.ads_profile ON 1=1",
        replacements={"ads_profile": "adhoctemp.tmp_x"},
    )
    assert "dwd.src" in sql
    assert "adhoctemp.tmp_x" in sql


def test_rewrite_leaves_sql_untouched_without_matches():
    sql, applied = rewrite_source_references(
        "INSERT OVERWRITE t SELECT a FROM dwd.src", replacements={"ads_profile": "x"}
    )
    assert sql == "INSERT OVERWRITE t SELECT a FROM dwd.src"
    assert applied == []


def test_check_rewrite_complete_flags_production_target():
    problems = check_rewrite_complete(
        "CREATE EXTERNAL TABLE biads.ads_feature (a STRING)",
        forbidden_sources=set(),
    )
    assert problems == []


def test_check_rewrite_complete_flags_unrewritten_source():
    problems = check_rewrite_complete(
        "INSERT OVERWRITE adhoctemp.tmp_x SELECT a FROM biads.ads_profile",
        forbidden_sources={"ads_profile"},
    )
    assert problems


def test_check_rewrite_complete_accepts_rewritten_sql():
    problems = check_rewrite_complete(
        "INSERT OVERWRITE adhoctemp.tmp_x SELECT a FROM adhoctemp.tmp_y",
        forbidden_sources={"ads_profile"},
    )
    assert problems == []


def test_is_temp_table_accepts_only_scratch_namespace():
    assert is_temp_table("adhoctemp.tmp_alice_20270101_ads_x")
    assert not is_temp_table("biads.ads_x")


def test_partition_predicates_read_equality_only():
    values = partition_predicates(
        "SELECT a FROM biads.ads_profile WHERE pt_d = '20270101'", "ads_profile"
    )
    assert values == {"pt_d": "20270101"}


def test_has_range_partition_filter_detects_range():
    assert has_range_partition_filter(
        "SELECT a FROM biads.ads_profile WHERE pt_d <= '20270101'", "ads_profile"
    )


def test_has_range_partition_filter_ignores_equality():
    assert not has_range_partition_filter(
        "SELECT a FROM biads.ads_profile WHERE pt_d = '20270101'", "ads_profile"
    )


def test_inject_partition_filter_adds_where():
    sql = inject_partition_filter(
        "INSERT OVERWRITE t SELECT a FROM biads.ads_profile",
        table_name="ads_profile",
        column="pt_d",
        value="20270101",
    )
    assert "pt_d = '20270101'" in sql


# ---------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------


def test_ledger_records_validation_result(tmp_path):
    ledger = Ledger.load(tmp_path, turn=1)
    ledger.record(
        UnitLedger(
            id="biads_ads_profile",
            target_table="biads.ads_profile",
            digest={"ddl": "d1", "dml": "d2"},
            last_validated_digest={"ddl": "d1", "dml": "d2"},
        )
    )
    ledger.save()

    reloaded = Ledger.load(tmp_path, turn=2)
    assert reloaded.is_validated("biads_ads_profile", {"ddl": "d1", "dml": "d2"})
    assert not reloaded.is_validated("biads_ads_profile", {"ddl": "d1", "dml": "changed"})


def test_ledger_detects_upstream_change(tmp_path):
    ledger = Ledger.load(tmp_path, turn=1)
    ledger.record(
        UnitLedger(
            id="biads_ads_profile",
            target_table="biads.ads_profile",
            digest={"ddl": "d1", "dml": "d2"},
            last_validated_digest={"ddl": "d1", "dml": "d2"},
            mode="full",
        )
    )
    ledger.record(
        UnitLedger(
            id="biads_ads_feature",
            target_table="biads.ads_feature",
            digest={"ddl": "e1", "dml": "e2"},
            last_validated_digest={"ddl": "e1", "dml": "e2"},
            mode="full",
            upstream=["biads_ads_profile"],
        )
    )
    ledger.save()

    reloaded = Ledger.load(tmp_path, turn=2)
    assert not reloaded.upstream_changed("biads_ads_feature")
    reloaded.units["biads_ads_profile"].digest = {"ddl": "changed", "dml": "d2"}
    assert reloaded.upstream_changed("biads_ads_feature")


def test_ledger_ignores_dml_change_of_schema_only_upstream(tmp_path):
    ledger = Ledger.load(tmp_path, turn=1)
    ledger.record(
        UnitLedger(
            id="biads_ads_profile",
            target_table="biads.ads_profile",
            digest={"ddl": "d1", "dml": "d2"},
            last_validated_digest={"ddl": "d1", "dml": "d2"},
            mode="schema_only",
        )
    )
    ledger.record(
        UnitLedger(
            id="biads_ads_feature",
            target_table="biads.ads_feature",
            digest={"ddl": "e1", "dml": "e2"},
            last_validated_digest={"ddl": "e1", "dml": "e2"},
            mode="full",
            upstream=["biads_ads_profile"],
        )
    )
    ledger.save()

    reloaded = Ledger.load(tmp_path, turn=2)
    reloaded.units["biads_ads_profile"].digest = {"ddl": "d1", "dml": "changed"}
    assert not reloaded.upstream_changed("biads_ads_feature")


def test_ledger_missing_entry_is_not_validated(tmp_path):
    ledger = Ledger.load(tmp_path, turn=1)
    assert not ledger.is_validated("unknown", {"ddl": "x", "dml": "y"})


def test_ledger_load_with_zero_turn_resumes_the_saved_turn(tmp_path):
    first = Ledger.load(tmp_path, turn=0)
    assert first.turn == 0
    first.turn += 1
    first.save()

    second = Ledger.load(tmp_path, turn=0)
    assert second.turn == 1
    second.turn += 1
    second.save()

    assert Ledger.load(tmp_path, turn=0).turn == 2
    # An explicit turn still wins when the caller supplies one.
    assert Ledger.load(tmp_path, turn=5).turn == 5


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def test_load_manifest_tolerates_missing_file(tmp_path):
    assert load_manifest(tmp_path) == {}


def test_load_manifest_reads_units(tmp_path):
    (tmp_path / "validation_plan.json").write_text(
        json.dumps({"version": 1, "units": [{"id": "a", "read_from": {"b": "temp"}}]}),
        encoding="utf-8",
    )
    manifest = load_manifest(tmp_path)
    assert manifest["a"]["read_from"] == {"b": "temp"}


def test_load_manifest_rejects_bad_shape(tmp_path):
    (tmp_path / "validation_plan.json").write_text(
        json.dumps({"version": 1, "units": "nope"}), encoding="utf-8"
    )
    with pytest.raises(PlanError):
        load_manifest(tmp_path)


def test_build_plan_rejects_a_manifest_that_names_an_unknown_unit(tmp_path):
    """A manifest that contradicts the workspace must fail closed.

    The manifest may only name units the workspace actually holds. A unit it
    invents would otherwise be silently ignored, and the plan would run with
    a dependency the manifest promised.
    """
    (tmp_path / "create_ads_manifest_unit.sql").write_text(
        "CREATE EXTERNAL TABLE IF NOT EXISTS biads.ads_manifest_unit ("
        "udid STRING COMMENT '设备') COMMENT '单元' "
        "PARTITIONED BY (pt_d STRING COMMENT '天分区') STORED AS ORC",
        encoding="utf-8",
    )
    (tmp_path / "validation_plan.json").write_text(
        json.dumps({"version": 1, "units": [{"id": "biads_ads_absent", "read_from": {}}]}),
        encoding="utf-8",
    )
    with pytest.raises(PlanError):
        build_plan(tmp_path)


def test_build_plan_rejects_an_illegal_read_from_mode(tmp_path):
    """An unreadable manifest mode must fail closed."""
    (tmp_path / "create_ads_manifest_unit.sql").write_text(
        "CREATE EXTERNAL TABLE IF NOT EXISTS biads.ads_manifest_unit ("
        "udid STRING COMMENT '设备') COMMENT '单元' "
        "PARTITIONED BY (pt_d STRING COMMENT '天分区') STORED AS ORC",
        encoding="utf-8",
    )
    (tmp_path / "validation_plan.json").write_text(
        json.dumps(
            {
                "version": 1,
                "units": [{"id": "biads_ads_manifest_unit", "read_from": {"other": "maybe"}}],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(PlanError):
        build_plan(tmp_path)


def test_build_plan_accepts_a_manifest_that_agrees_with_the_workspace(tmp_path):
    """A consistent manifest must not block the plan."""
    (tmp_path / "create_ads_manifest_unit.sql").write_text(
        "CREATE EXTERNAL TABLE IF NOT EXISTS biads.ads_manifest_unit ("
        "udid STRING COMMENT '设备') COMMENT '单元' "
        "PARTITIONED BY (pt_d STRING COMMENT '天分区') STORED AS ORC",
        encoding="utf-8",
    )
    (tmp_path / "validation_plan.json").write_text(
        json.dumps({"version": 1, "units": [{"id": "biads_ads_manifest_unit"}]}),
        encoding="utf-8",
    )
    plan = build_plan(tmp_path)
    assert "biads_ads_manifest_unit" in plan.units


def test_load_manifest_rejects_duplicate_unit_ids(tmp_path):
    (tmp_path / "validation_plan.json").write_text(
        json.dumps(
            {
                "version": 1,
                "units": [{"id": "a"}, {"id": "a"}],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(PlanError, match="重复"):
        load_manifest(tmp_path)


def test_manifest_read_from_overrides_dependency_edges(tmp_path):
    write_pair(tmp_path, "create_ads_profile.sql", DDL_A, "insert_ads_profile.sql", DML_A)
    write_pair(tmp_path, "create_ads_feature.sql", DDL_B, "insert_ads_feature.sql", DML_B)

    (tmp_path / "validation_plan.json").write_text(
        json.dumps(
            {
                "version": 1,
                "units": [
                    {
                        "id": "biads_ads_feature",
                        "read_from": {"biads_ads_profile": "production"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    plan = build_plan(tmp_path)
    assert plan.units["biads_ads_feature"].upstream == ()

    (tmp_path / "validation_plan.json").write_text(
        json.dumps(
            {
                "version": 1,
                "units": [
                    {
                        "id": "biads_ads_feature",
                        "read_from": {"biads_ads_profile": "temp"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    plan = build_plan(tmp_path)
    assert plan.units["biads_ads_feature"].upstream == ("biads_ads_profile",)


def test_discover_units_keeps_qualified_and_bare_targets_distinct(tmp_path):
    (tmp_path / "create_qualified.sql").write_text(
        DDL_A.replace("biads.ads_profile", "biads.ads_x"), encoding="utf-8"
    )
    (tmp_path / "create_bare.sql").write_text(
        DDL_A.replace("biads.ads_profile", "biads_ads_x"), encoding="utf-8"
    )
    units = discover_units(tmp_path)
    assert len(units) == 2
    assert sorted(unit.target_table for unit in units.values()) == [
        "biads.ads_x",
        "biads_ads_x",
    ]


# ---------------------------------------------------------------------------
# Partition predicates, mixed-case names and column extraction
# ---------------------------------------------------------------------------


def test_partition_predicates_ignore_business_filters():
    sql = (
        "SELECT a FROM biads.ads_profile "
        "WHERE status = 'A' AND is_deleted = 0 AND pt_d = '20270101'"
    )
    assert partition_predicates(sql, "ads_profile") == {"pt_d": "20270101"}
    assert partition_predicates(sql, "ads_profile", partition_columns={"pt_d", "status"}) == {
        "pt_d": "20270101",
        "status": "A",
    }


def test_partition_predicates_use_the_upstreams_actual_partition_columns():
    sql = "SELECT a FROM biads.ads_profile WHERE biz_date = '20270101'"
    assert partition_predicates(sql, "ads_profile") == {}
    assert partition_predicates(sql, "ads_profile", partition_columns={"biz_date"}) == {
        "biz_date": "20270101"
    }


def test_rewrite_source_references_handles_mixed_case_qualified_names():
    replacements = {
        "biads.ads_profile": "adhoctemp.tmp_alice_auds_profile",
        "ads_profile": "adhoctemp.tmp_alice_ads_profile",
    }
    sql, applied = rewrite_source_references(
        "INSERT OVERWRITE t SELECT a FROM BIADS.ADS_PROFILE",
        replacements=replacements,
    )
    assert "adhoctemp.tmp_alice_auds_profile" in sql
    assert "BIADS.ADS_PROFILE" not in sql
    assert len(applied) == 1


def test_rewrite_source_references_does_not_cross_database_on_same_last_segment():
    sql, applied = rewrite_source_references(
        "INSERT OVERWRITE t SELECT a FROM dwd.ads_profile",
        replacements={"biads.ads_profile": "adhoctemp.tmp_alice_ads_profile"},
    )
    assert applied == []
    assert "dwd.ads_profile" in sql


def test_check_rewrite_complete_respects_database_qualification():
    assert (
        check_rewrite_complete(
            "INSERT OVERWRITE t SELECT a FROM dwd.ads_profile",
            forbidden_sources={"biads.ads_profile"},
        )
        == []
    )
    assert check_rewrite_complete(
        "INSERT OVERWRITE t SELECT a FROM biads.ads_profile",
        forbidden_sources={"biads.ads_profile"},
    )


def test_referenced_columns_covers_concat_where_and_join():
    sql = (
        "INSERT OVERWRITE t "
        "SELECT CONCAT(u.user_id, u.extra_col) AS merged "
        "FROM biads.ads_profile u "
        "JOIN dwd.other o ON u.join_key = o.id "
        "WHERE u.status = 'A'"
    )
    assert referenced_columns(sql, "ads_profile") == {
        "user_id",
        "extra_col",
        "join_key",
        "status",
    }
    assert referenced_columns(sql, "dwd.other") == {"id"}


def test_temp_table_name_counts_suffix_and_user_in_the_length_limit(tmp_path):
    from utils.sql_temp_names import build_temp_table_name, is_temp_table

    name = build_temp_table_name("a" * 120, "alice", "20270101", "b" * 30)
    assert len(name) <= 100
    assert is_temp_table(name)
    assert name.endswith("b" * 30)

    long_user = build_temp_table_name("ads_x", "u" * 120, "20270101", "")
    assert len(long_user) <= 100
    assert is_temp_table(long_user)
