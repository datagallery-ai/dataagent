"""Integration tests for the multi-table plan execution path."""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PLUGIN = Path(__file__).resolve().parents[1] / "dataagent/plugins/de-agent"
if str(PLUGIN) not in sys.path:
    sys.path.insert(0, str(PLUGIN))

from utils.sql_validation_plan import build_plan, discover_units  # noqa: E402
from utils.sql_validation_plan_runner import (  # noqa: E402
    STATUS_NOT_EXECUTED,
    STATUS_PASSED,
    UnitOutcome,
    build_source_replacements,
    rewrite_unit_artifacts,
    rewrite_unit_sql,
    scratch_table_for,
    scratch_tables_to_clean,
)

DDL_A = """CREATE EXTERNAL TABLE IF NOT EXISTS biads.ads_profile (
user_id STRING COMMENT '用户', age INT COMMENT '年龄'
) COMMENT '画像' PARTITIONED BY (pt_d STRING COMMENT '天分区') STORED AS ORC"""

DDL_B = """CREATE EXTERNAL TABLE IF NOT EXISTS biads.ads_feature (
user_id STRING COMMENT '用户', age INT COMMENT '年龄'
) COMMENT '特征' PARTITIONED BY (pt_d STRING COMMENT '天分区') STORED AS ORC"""

DML_A = (
    "INSERT OVERWRITE biads.ads_profile PARTITION (pt_d='$date') SELECT user_id, age FROM dwd.src"
)

DML_B = (
    "INSERT OVERWRITE biads.ads_feature PARTITION (pt_d='$date') "
    "SELECT user_id, age FROM biads.ads_profile"
)


def write_pair(folder: Path, ddl_name: str, ddl: str, dml_name: str, dml: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / ddl_name).write_text(ddl, encoding="utf-8")
    (folder / dml_name).write_text(dml, encoding="utf-8")


@pytest.fixture
def two_unit_workspace(tmp_path):
    write_pair(tmp_path, "create_ads_profile.sql", DDL_A, "insert_ads_profile.sql", DML_A)
    write_pair(tmp_path, "create_ads_feature.sql", DDL_B, "insert_ads_feature.sql", DML_B)
    return tmp_path


# ---------------------------------------------------------------------------
# Source replacements
# ---------------------------------------------------------------------------


def test_build_source_replacements_maps_upstream_to_scratch(two_unit_workspace):
    plan = build_plan(two_unit_workspace)
    replacements = build_source_replacements(
        plan,
        user_account="alice",
        partition_date="20270101",
        table_suffix="",
    )
    assert replacements["biads_ads_profile"] == {}
    mapped = replacements["biads_ads_feature"]
    assert mapped["ads_profile"].startswith("adhoctemp.tmp_alice_20270101_")


def test_scratch_tables_to_clean_is_reverse_topological(two_unit_workspace):
    plan = build_plan(two_unit_workspace)
    names = scratch_tables_to_clean(
        plan,
        user_account="alice",
        partition_date="20270101",
        table_suffix="",
    )
    assert len(names) == 2
    assert "ads_feature" in names[0]
    assert "ads_profile" in names[1]


# ---------------------------------------------------------------------------
# Rewrite
# ---------------------------------------------------------------------------


def test_rewrite_unit_sql_replaces_upstream_source(two_unit_workspace):
    plan = build_plan(two_unit_workspace)
    unit = plan.units["biads_ads_feature"]
    replacements = build_source_replacements(
        plan, user_account="alice", partition_date="20270101", table_suffix=""
    )["biads_ads_feature"]
    rewritten, applied, problems = rewrite_unit_sql(
        unit, replacements=replacements, partition_date="20270101"
    )
    assert problems == []
    assert "biads.ads_profile" not in rewritten
    assert "adhoctemp.tmp_alice_20270101_ads_profile" in rewritten
    assert applied and applied[0]["from"] == "ads_profile"


def test_rewrite_unit_sql_leaves_leaf_unit_untouched(two_unit_workspace):
    plan = build_plan(two_unit_workspace)
    unit = plan.units["biads_ads_profile"]
    rewritten, applied, problems = rewrite_unit_sql(
        unit, replacements={}, partition_date="20270101"
    )
    assert problems == []
    assert applied == []
    assert "dwd.src" in rewritten


def test_rewrite_unit_sql_reports_partition_mismatch(two_unit_workspace):
    plan = build_plan(two_unit_workspace)
    unit = plan.units["biads_ads_feature"]
    sql = (
        "INSERT OVERWRITE biads.ads_feature PARTITION (pt_d='$date') "
        "SELECT user_id, age FROM biads.ads_profile WHERE pt_d = '20260101'"
    )
    object.__setattr__(unit, "dml_sql", sql)
    replacements = build_source_replacements(
        plan, user_account="alice", partition_date="20270101", table_suffix=""
    )["biads_ads_feature"]
    _, _, problems = rewrite_unit_sql(unit, replacements=replacements, partition_date="20270101")
    assert any("分区不一致" in item for item in problems)


def test_rewrite_unit_sql_accepts_matching_partition(two_unit_workspace):
    plan = build_plan(two_unit_workspace)
    unit = plan.units["biads_ads_feature"]
    sql = (
        "INSERT OVERWRITE biads.ads_feature PARTITION (pt_d='$date') "
        "SELECT user_id, age FROM biads.ads_profile WHERE pt_d = '20270101'"
    )
    object.__setattr__(unit, "dml_sql", sql)
    replacements = build_source_replacements(
        plan, user_account="alice", partition_date="20270101", table_suffix=""
    )["biads_ads_feature"]
    _, _, problems = rewrite_unit_sql(unit, replacements=replacements, partition_date="20270101")
    assert not any("分区不一致" in item for item in problems)


# ---------------------------------------------------------------------------
# Execution mode in a plan
# ---------------------------------------------------------------------------


def test_plan_marks_upstream_schema_only(two_unit_workspace):
    plan = build_plan(two_unit_workspace)
    assert plan.units["biads_ads_profile"].mode == "schema_only"
    assert plan.units["biads_ads_feature"].mode == "full"


def test_plan_order_puts_upstream_first(two_unit_workspace):
    plan = build_plan(two_unit_workspace)
    assert plan.order.index("biads_ads_profile") < plan.order.index("biads_ads_feature")


def test_plan_with_single_unit_has_no_upstream(two_unit_workspace):
    units = discover_units(two_unit_workspace)
    assert units["biads_ads_profile"].upstream == ()


# ---------------------------------------------------------------------------
# Tool integration
# ---------------------------------------------------------------------------


def _load_tool():
    from dataagent.extensions.loading import PythonLoader

    loader = PythonLoader()
    tool = loader.load(PLUGIN, "tools/sql_checkers.py:check_and_repair_sql")
    return tool, sys.modules[tool.__module__]


@pytest.fixture
def tool_env(tmp_path):
    tool, module = _load_tool()
    context = SimpleNamespace(
        session=SimpleNamespace(outputs=tmp_path),
        get_plugin_config=lambda _: {"dataops": {"enabled": False}},
        get_model=lambda alias: pytest.fail("No model expected in these tests"),
    )
    return tool, module, SimpleNamespace(context=context)


async def test_no_argument_call_checks_every_unit(tool_env, two_unit_workspace):
    tool, _, runtime = tool_env
    result = await tool(runtime=runtime)
    assert result["status"] == "PASS"
    assert len(result["units"]) == 2
    assert {unit["id"] for unit in result["units"]} == {
        "biads_ads_profile",
        "biads_ads_feature",
    }


async def test_no_argument_call_reports_units_in_dependency_order(tool_env, two_unit_workspace):
    tool, _, runtime = tool_env
    result = await tool(runtime=runtime)
    ids = [unit["id"] for unit in result["units"]]
    assert ids.index("biads_ads_profile") < ids.index("biads_ads_feature")


async def test_plan_call_keeps_verified_files_unchanged(tool_env, two_unit_workspace):
    tool, _, runtime = tool_env
    before = {
        path.name: path.read_text(encoding="utf-8") for path in two_unit_workspace.glob("*.sql")
    }
    result = await tool(runtime=runtime)
    assert result["status"] == "PASS"
    after = {
        path.name: path.read_text(encoding="utf-8") for path in two_unit_workspace.glob("*.sql")
    }
    assert after == before


async def test_plan_call_blocks_on_duplicate_target_names(tool_env, tmp_path):
    tool, _, runtime = tool_env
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
    result = await tool(runtime=runtime)
    assert result["status"] == "BLOCKED"
    assert "冲突" in result["original_msg"]


async def test_plan_call_without_deliverables_is_blocked(tool_env, tmp_path):
    tool, _, runtime = tool_env
    result = await tool(runtime=runtime)
    assert result["status"] == "BLOCKED"
    assert "没有找到" in result["original_msg"]


async def test_single_pair_call_still_works(tool_env, tmp_path):
    tool, _, runtime = tool_env
    (tmp_path / "ddl.sql").write_text(DDL_A, encoding="utf-8")
    (tmp_path / "dml.sql").write_text(DML_A, encoding="utf-8")
    result = await tool("ddl.sql", "dml.sql", runtime)
    assert result["status"] == "PASS"


# ---------------------------------------------------------------------------
# NL2SQL schema injection
# ---------------------------------------------------------------------------


def test_ddl_to_schema_ir_reads_columns():
    from utils.schema_ddl import ddl_to_schema_ir

    schemas = ddl_to_schema_ir(DDL_A)
    assert "biads.ads_profile" in schemas
    columns = schemas["biads.ads_profile"]
    assert set(columns) == {"user_id", "age"}
    assert columns["user_id"]["value_type"] == "STRING"
    assert columns["user_id"]["description"] == "用户"


def test_ddl_to_schema_ir_excludes_partition_columns():
    from utils.schema_ddl import ddl_to_schema_ir

    schemas = ddl_to_schema_ir(DDL_A)
    assert "pt_d" not in schemas["biads.ads_profile"]


def test_ddl_to_schema_ir_rejects_non_create():
    from utils.schema_ddl import ddl_to_schema_ir

    assert ddl_to_schema_ir(DML_A) == {}


def test_ddl_to_schema_ir_handles_broken_sql():
    from utils.schema_ddl import ddl_to_schema_ir

    assert ddl_to_schema_ir("not sql at all (((") == {}


# ---------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------


def test_unit_outcome_serializes():
    outcome = UnitOutcome(
        id="a",
        target_table="biads.a",
        mode="full",
        status=STATUS_PASSED,
        note="ok",
    )
    payload = outcome.to_dict()
    assert payload["id"] == "a"
    assert payload["status"] == STATUS_PASSED


def test_unit_outcome_not_executed_status():
    outcome = UnitOutcome(id="a", target_table="biads.a", mode="full", status=STATUS_NOT_EXECUTED)
    assert outcome.to_dict()["status"] == STATUS_NOT_EXECUTED


# ---------------------------------------------------------------------------
# Regression tests for the review fixes
# ---------------------------------------------------------------------------


def test_business_filters_are_not_partition_mismatches(two_unit_workspace):
    plan = build_plan(two_unit_workspace)
    unit = plan.units["biads_ads_feature"]
    sql = (
        "INSERT OVERWRITE biads.ads_feature PARTITION (pt_d='$date') "
        "SELECT user_id, age FROM biads.ads_profile "
        "WHERE status = 'A' AND is_deleted = 0 AND pt_d = '$date'"
    )
    object.__setattr__(unit, "dml_sql", sql)
    replacements = build_source_replacements(
        plan, user_account="alice", partition_date="20270101", table_suffix=""
    )["biads_ads_feature"]
    _, _, problems = rewrite_unit_sql(unit, replacements=replacements, partition_date="20270101")
    assert problems == []


def test_custom_partition_column_mismatch_is_still_reported(two_unit_workspace):
    plan = build_plan(two_unit_workspace)
    unit = plan.units["biads_ads_feature"]
    sql = (
        "INSERT OVERWRITE biads.ads_feature PARTITION (pt_d='$date') "
        "SELECT user_id, age FROM biads.ads_profile WHERE biz_date = '20260101'"
    )
    object.__setattr__(unit, "dml_sql", sql)
    replacements = build_source_replacements(
        plan, user_account="alice", partition_date="20270101", table_suffix=""
    )["biads_ads_feature"]
    partition_columns = {
        "biads.ads_profile": {"biz_date"},
        "ads_profile": {"biz_date"},
    }
    _, _, problems = rewrite_unit_sql(
        unit,
        replacements=replacements,
        partition_date="20270101",
        partition_columns=partition_columns,
    )
    assert any("分区不一致" in item for item in problems)

    matching = sql.replace("'20260101'", "'20270101'")
    object.__setattr__(unit, "dml_sql", matching)
    _, _, problems = rewrite_unit_sql(
        unit,
        replacements=replacements,
        partition_date="20270101",
        partition_columns=partition_columns,
    )
    assert not any("分区不一致" in item for item in problems)


def test_ctas_and_like_ddl_targets_are_rewritten_to_scratch(tmp_path):
    write_pair(tmp_path, "create_ads_profile.sql", DDL_A, "insert_ads_profile.sql", DML_A)
    (tmp_path / "create_ads_ctas.sql").write_text(
        "CREATE EXTERNAL TABLE biads.ads_ctas COMMENT 'ctas' AS "
        "SELECT user_id, age FROM biads.ads_profile WHERE pt_d = '$date'",
        encoding="utf-8",
    )
    (tmp_path / "create_ads_like.sql").write_text(
        "CREATE EXTERNAL TABLE biads.ads_like LIKE biads.ads_profile",
        encoding="utf-8",
    )
    plan = build_plan(tmp_path)
    replacements = build_source_replacements(
        plan, user_account="alice", partition_date="20270101", table_suffix=""
    )
    for unit_id, target in (
        ("biads_ads_ctas", "biads.ads_ctas"),
        ("biads_ads_like", "biads.ads_like"),
    ):
        unit = plan.units[unit_id]
        assert "biads_ads_profile" in unit.upstream
        scratch = scratch_table_for(
            unit, user_account="alice", partition_date="20270101", table_suffix=""
        )
        artifacts, _applied, problems = rewrite_unit_artifacts(
            unit,
            replacements=replacements[unit_id],
            partition_date="20270101",
            scratch_table=scratch,
        )
        assert problems == []
        ddl = artifacts["ddl"]
        assert scratch in ddl
        assert target not in ddl
        assert "biads.ads_profile" not in ddl
        assert "adhoctemp.tmp_alice_20270101_ads_profile" in ddl

        from utils import dataops_validate_tool

        submitted = dataops_validate_tool._replace_target_table(ddl, "alice", "", "20270101")
        assert scratch in submitted
        assert target not in submitted
        drop = dataops_validate_tool._build_drop_sql(ddl, "alice", "", "20270101")
        assert drop is not None
        assert scratch in drop


async def test_single_path_call_is_an_error_not_a_full_plan(tool_env, two_unit_workspace):
    tool, _, runtime = tool_env
    result = await tool("create_ads_profile.sql", runtime=runtime)
    assert result["status"] == "ERROR"
    assert result["units"] == []
    assert "ValueError" in result["original_msg"]


async def test_incomplete_upstream_does_not_submit_downstream(tool_env, two_unit_workspace):
    tool, _, runtime = tool_env
    (two_unit_workspace / "insert_ads_profile.sql").unlink()
    result = await tool(runtime=runtime)
    assert result["status"] == "BLOCKED"
    statuses = {unit["id"]: unit for unit in result["units"]}
    assert statuses["biads_ads_profile"]["status"] == "NOT_EXECUTED"
    downstream = statuses["biads_ads_feature"]
    assert downstream["status"] == "NOT_EXECUTED"
    assert "上游单元" in downstream["note"]


async def test_plan_ledger_records_an_incrementing_turn(tool_env, two_unit_workspace):
    from utils.sql_validation_state import Ledger

    tool, _, runtime = tool_env
    first = await tool(runtime=runtime)
    assert first["status"] == "PASS"
    ledger = Ledger.load(two_unit_workspace, turn=0)
    assert ledger.turn == 1
    assert ledger.entry("biads_ads_profile").last_validated_turn == 1

    second = await tool(runtime=runtime)
    assert second["status"] == "PASS"
    ledger = Ledger.load(two_unit_workspace, turn=0)
    assert ledger.turn == 2
    assert ledger.entry("biads_ads_profile").last_validated_turn == 2


async def test_plan_cleanup_runs_when_a_unit_raises(tool_env, two_unit_workspace, monkeypatch):
    tool, module, runtime = tool_env
    from utils import sql_checkers

    # Cleanup only exists when DataOps validation is enabled; this test is
    # about the exception path, not the disabled-DataOps skip.
    runtime.context.get_plugin_config = lambda _: {"dataops": {"enabled": True}}
    cleaned = []

    async def fake_cleanup(sqls, **kwargs):
        cleaned.append(kwargs.get("table_names"))
        return ["job"]

    async def explode(self, *args, **kwargs):
        raise RuntimeError("unit exploded")

    monkeypatch.setattr(sql_checkers.dataops_validate_tool, "cleanup_temp_tables", fake_cleanup)
    monkeypatch.setattr(sql_checkers.SQLCheckerPipeline, "_run_unit", explode)
    result = await tool(runtime=runtime)
    assert result["status"] == "ERROR"
    assert cleaned and cleaned[0]
    assert any("ads_profile" in name for name in cleaned[0])


def test_session_ddl_schemas_matches_table_names_case_insensitively(tmp_path):
    from hooks.nl2sql import _session_ddl_schemas

    (tmp_path / "create_ads_profile.sql").write_text(
        DDL_A.replace("biads.ads_profile", "BIADS.ADS_PROFILE"), encoding="utf-8"
    )
    context = SimpleNamespace(session=SimpleNamespace(outputs=tmp_path))

    lowered = _session_ddl_schemas(context, ["biads.ads_profile"])
    assert set(lowered) == {"biads.ads_profile"}
    assert set(lowered["biads.ads_profile"]) == {"user_id", "age"}

    mixed = _session_ddl_schemas(context, ["BiADS.ads_profile"])
    assert set(mixed) == {"BiADS.ads_profile"}
    assert set(mixed["BiADS.ads_profile"]) == {"user_id", "age"}


def test_contract_findings_are_attached_to_the_plan_report(tmp_path):
    import asyncio

    from utils import sql_checkers

    write_pair(tmp_path, "create_ads_profile.sql", DDL_A, "insert_ads_profile.sql", DML_A)
    (tmp_path / "contract.json").write_text(
        json.dumps({"output_columns": ["only_one"]}), encoding="utf-8"
    )
    context = SimpleNamespace(
        session=SimpleNamespace(outputs=tmp_path),
        get_plugin_config=lambda _: {"dataops": {"enabled": False}},
        get_model=lambda alias: pytest.fail("No model expected in these tests"),
    )
    pipeline = sql_checkers.SQLCheckerPipeline(
        tmp_path,
        lambda: pytest.fail("No model expected in these tests"),
        PLUGIN / "skills/sql-rules/references",
        {"dataops_validation_enabled": False},
        context=context,
    )
    result = asyncio.run(pipeline.run_plan(repair=False))
    assert result["status"] == "BLOCKED"
    assert result["units"][0]["status"] == "BLOCKED"
    assert result["contract_issues"]
    assert result["contract_issues"][0]["unit_id"] == "biads_ads_profile"


# ---------------------------------------------------------------------------
# Review regressions: suffix consistency, per-round namespaces, cleanup scope,
# explicit path validation and chain-mode repair
# ---------------------------------------------------------------------------


def _plan_pipeline(workspace: Path, context: SimpleNamespace, **config):
    from utils import sql_checkers

    return sql_checkers.SQLCheckerPipeline(
        workspace,
        lambda: pytest.fail("No model expected in these tests"),
        PLUGIN / "skills/sql-rules/references",
        {"dataops_validation_enabled": True, **config},
        context=context,
    )


def _plan_context(workspace: Path, **dataops):
    return SimpleNamespace(
        session=SimpleNamespace(outputs=workspace),
        get_plugin_config=lambda _: {"dataops": {"enabled": True, **dataops}},
        get_model=lambda alias: pytest.fail("No model expected in these tests"),
    )


def test_plan_rewrites_every_artifact_with_the_configured_table_suffix(
    two_unit_workspace, monkeypatch
):
    from utils import sql_checkers

    submitted = []
    final = []
    cleaned = []
    submit_replace = sql_checkers.dataops_validate_tool._replace_target_table

    async def fake_validate(
        sql, *, attempt, prior_attempts, context, _enable_thinking=False, **kwargs
    ):
        submitted.append(sql)
        user = sql_checkers.dataops_validate_tool._get_user_account(context)
        # Simulate the submit side rewriting with the configured suffix. The
        # plan-side SQL must already carry the exact same scratch targets.
        final.append(submit_replace(sql, user, "team_a", kwargs.get("_partition_date")))
        return {"passed": True, "job_id": "j"}

    async def fake_cleanup(sqls, **kwargs):
        cleaned.extend(kwargs.get("table_names") or [])
        return []

    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool,
        "dataops_validate_sql_with_log_analysis",
        fake_validate,
    )
    monkeypatch.setattr(sql_checkers.dataops_validate_tool, "cleanup_temp_tables", fake_cleanup)
    context = _plan_context(two_unit_workspace, table_suffix="team_a", exec_user="alice")
    result = asyncio.run(_plan_pipeline(two_unit_workspace, context).run_plan(repair=False))

    assert result["status"] == "PASS"
    assert len(submitted) == 3
    extract_target = sql_checkers.dataops_validate_tool.extract_sql_target_table
    targets = {extract_target(sql) for sql in submitted}
    assert len(targets) == 2
    assert all(target and target.endswith("_team_a") for target in targets)
    # The submit-side normalizes syntax (e.g. drops EXTERNAL) but must keep
    # every plan-side scratch target exactly once.
    assert {extract_target(sql) for sql in final} == targets
    assert all("_team_a_team_a" not in sql for sql in final)
    assert set(cleaned) == targets
    downstream_dml = next(sql for sql in submitted if sql.lstrip().upper().startswith("INSERT"))
    assert any(target in downstream_dml.split("FROM", 1)[1] for target in targets)


def test_two_workspaces_have_disjoint_per_round_scratch_tables(tmp_path, monkeypatch):
    from utils import sql_checkers

    workspace_a = tmp_path / "a"
    workspace_b = tmp_path / "b"
    for workspace in (workspace_a, workspace_b):
        write_pair(workspace, "create_ads_profile.sql", DDL_A, "insert_ads_profile.sql", DML_A)
        write_pair(workspace, "create_ads_feature.sql", DDL_B, "insert_ads_feature.sql", DML_B)
    submitted = {}
    dropped = {}

    async def main():
        started = asyncio.Event()
        release = asyncio.Event()

        async def fake_validate(
            sql, *, attempt, prior_attempts, context, _enable_thinking=False, **kwargs
        ):
            workspace = Path(context.session.outputs)
            submitted.setdefault(workspace, []).append(sql)
            if workspace == workspace_a and sql.lstrip().upper().startswith("INSERT"):
                if not started.is_set():
                    started.set()
                    await release.wait()
                for name in dropped.get(workspace_b, []):
                    if name in sql:
                        return {"passed": False, "error": f"table not found: {name}"}
            return {"passed": True, "job_id": "j"}

        async def fake_cleanup(sqls, **kwargs):
            context = kwargs["context"]
            workspace = Path(context.session.outputs)
            dropped.setdefault(workspace, []).extend(kwargs.get("table_names") or [])
            return []

        monkeypatch.setattr(
            sql_checkers.dataops_validate_tool,
            "dataops_validate_sql_with_log_analysis",
            fake_validate,
        )
        monkeypatch.setattr(sql_checkers.dataops_validate_tool, "cleanup_temp_tables", fake_cleanup)
        pipeline_a = _plan_pipeline(workspace_a, _plan_context(workspace_a))
        pipeline_b = _plan_pipeline(workspace_b, _plan_context(workspace_b))

        task_a = asyncio.create_task(pipeline_a.run_plan(repair=False))
        await started.wait()
        result_b = await pipeline_b.run_plan(repair=False)
        release.set()
        result_a = await task_a
        return result_a, result_b

    result_a, result_b = asyncio.run(main())
    assert result_a["status"] == "PASS", result_a.get("original_msg")
    assert result_b["status"] == "PASS", result_b.get("original_msg")
    a_names = {
        name
        for sql in submitted[workspace_a]
        for name in sql.split()
        if name.startswith("adhoctemp.tmp_")
    }
    b_names = {
        name
        for sql in submitted[workspace_b]
        for name in sql.split()
        if name.startswith("adhoctemp.tmp_")
    }
    assert a_names and b_names
    assert a_names.isdisjoint(dropped.get(workspace_b, []))
    assert a_names != b_names


def test_disabled_dataops_never_drops_plan_scratch_tables(two_unit_workspace, monkeypatch):
    from utils import sql_checkers

    drops = []

    async def fake_drop(client, temp_table, *args, **kwargs):
        drops.append(temp_table)
        return "job"

    monkeypatch.setattr(sql_checkers.dataops_validate_tool, "_drop_one_temp_table", fake_drop)
    context = SimpleNamespace(
        session=SimpleNamespace(outputs=two_unit_workspace),
        get_plugin_config=lambda _: {
            "dataops": {
                "enabled": False,
                "integration_url": "http://dataops.invalid",
                "table_suffix": "team_a",
            }
        },
        get_model=lambda alias: pytest.fail("No model expected in these tests"),
    )
    pipeline = sql_checkers.SQLCheckerPipeline(
        two_unit_workspace,
        lambda: pytest.fail("No model expected in these tests"),
        PLUGIN / "skills/sql-rules/references",
        {"dataops_validation_enabled": False},
        context=context,
    )
    result = asyncio.run(pipeline.run_plan(repair=False))

    assert result["status"] == "PASS"
    assert result["dataops"]["status"] == "DISABLED"
    assert drops == []


def test_cleanup_only_includes_units_that_created_a_scratch_table(two_unit_workspace, monkeypatch):
    from utils import sql_checkers

    # The downstream fails a static rule and is never submitted.
    (two_unit_workspace / "insert_ads_feature.sql").write_text(
        "INSERT OVERWRITE biads.ads_feature PARTITION (pt_d='$date') "
        "SELECT * FROM biads.ads_profile",
        encoding="utf-8",
    )
    cleaned = []

    async def fake_validate(
        sql, *, attempt, prior_attempts, context, _enable_thinking=False, **kwargs
    ):
        return {"passed": True, "job_id": "j"}

    async def fake_cleanup(sqls, **kwargs):
        cleaned.append(list(kwargs.get("table_names") or []))
        return []

    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool,
        "dataops_validate_sql_with_log_analysis",
        fake_validate,
    )
    monkeypatch.setattr(sql_checkers.dataops_validate_tool, "cleanup_temp_tables", fake_cleanup)
    context = _plan_context(two_unit_workspace)
    result = asyncio.run(_plan_pipeline(two_unit_workspace, context).run_plan(repair=False))

    assert result["status"] == "BLOCKED"
    names = [name for batch in cleaned for name in batch]
    assert any("ads_profile" in name for name in names)
    assert not any("ads_feature" in name for name in names)


def test_cleanup_skips_units_not_executed_after_upstream_failure(two_unit_workspace, monkeypatch):
    from utils import sql_checkers

    cleaned = []

    async def fake_validate(
        sql, *, attempt, prior_attempts, context, _enable_thinking=False, **kwargs
    ):
        return {"passed": False, "error": "simulated failure"}

    async def fake_cleanup(sqls, **kwargs):
        cleaned.extend(kwargs.get("table_names") or [])
        return []

    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool,
        "dataops_validate_sql_with_log_analysis",
        fake_validate,
    )
    monkeypatch.setattr(sql_checkers.dataops_validate_tool, "cleanup_temp_tables", fake_cleanup)
    context = _plan_context(two_unit_workspace)
    result = asyncio.run(_plan_pipeline(two_unit_workspace, context).run_plan(repair=False))

    assert result["status"] == "BLOCKED"
    statuses = {unit["id"]: unit["status"] for unit in result["units"]}
    assert statuses["biads_ads_feature"] == "NOT_EXECUTED"
    assert any("ads_profile" in name for name in cleaned)
    assert not any("ads_feature" in name for name in cleaned)


def test_a_cached_verdict_does_not_schedule_cleanup(tmp_path, monkeypatch):
    from utils import sql_checkers

    write_pair(tmp_path, "create_ads_profile.sql", DDL_A, "insert_ads_profile.sql", DML_A)
    submitted = []
    cleaned = []

    async def fake_validate(
        sql, *, attempt, prior_attempts, context, _enable_thinking=False, **kwargs
    ):
        submitted.append(sql)
        return {"passed": True, "job_id": "j"}

    async def fake_cleanup(sqls, **kwargs):
        cleaned.extend(kwargs.get("table_names") or [])
        return []

    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool,
        "dataops_validate_sql_with_log_analysis",
        fake_validate,
    )
    monkeypatch.setattr(sql_checkers.dataops_validate_tool, "cleanup_temp_tables", fake_cleanup)
    context = _plan_context(tmp_path)
    first = asyncio.run(_plan_pipeline(tmp_path, context).run_plan(repair=False))
    assert first["status"] == "PASS"
    assert cleaned
    submitted.clear()
    cleaned.clear()

    second = asyncio.run(_plan_pipeline(tmp_path, context).run_plan(repair=False))
    assert second["status"] == "PASS"
    unit_reports = second["dataops"]["units"]
    assert unit_reports["biads_ads_profile"]["reused"] is True
    assert submitted == []
    assert cleaned == []


async def test_explicit_pair_with_missing_file_is_an_error(tool_env, two_unit_workspace):
    tool, _, runtime = tool_env
    result = await tool("create_ads_feature.sql", "missing.sql", runtime=runtime)
    assert result["status"] == "ERROR"
    assert result["units"] == []


async def test_explicit_pair_with_mismatched_targets_is_an_error(tool_env, two_unit_workspace):
    tool, _, runtime = tool_env
    result = await tool("create_ads_feature.sql", "insert_ads_profile.sql", runtime=runtime)
    assert result["status"] == "ERROR"


async def test_explicit_pair_locks_the_requested_version(tool_env, two_unit_workspace):
    import os
    import time

    tool, _, runtime = tool_env
    history = two_unit_workspace / "sql"
    history.mkdir()
    (history / "create_ads_feature.sql").write_text(DDL_B, encoding="utf-8")
    (history / "insert_ads_feature.sql").write_text(
        "INSERT INTO biads.ads_feature PARTITION (pt_d='$date') "
        "SELECT user_id, age FROM biads.ads_profile",
        encoding="utf-8",
    )
    newer = time.time() + 10
    os.utime(history / "create_ads_feature.sql", (newer, newer))
    os.utime(history / "insert_ads_feature.sql", (newer, newer))

    # The workspace scan picks the newer historical files, but the explicit
    # pair points to the valid current version and must be the one checked.
    result = await tool("create_ads_feature.sql", "insert_ads_feature.sql", runtime=runtime)
    assert result["status"] == "PASS", result.get("original_msg")


async def test_chain_mode_repairs_and_submits_the_repaired_candidate(tmp_path, monkeypatch):
    from langchain_core.messages import AIMessage
    from utils import sql_checkers

    write_pair(tmp_path, "create_ads_profile.sql", DDL_A, "insert_ads_profile.sql", DML_A)
    write_pair(
        tmp_path,
        "create_ads_feature.sql",
        DDL_B,
        "insert_ads_feature.sql",
        "INSERT OVERWRITE biads.ads_feature PARTITION (pt_d='$date') "
        "SELECT * FROM biads.ads_profile",
    )
    submitted = []
    repairs = []

    async def fake_validate(
        sql, *, attempt, prior_attempts, context, _enable_thinking=False, **kwargs
    ):
        submitted.append(sql)
        return {"passed": True, "job_id": "j"}

    async def fake_cleanup(sqls, **kwargs):
        return []

    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool,
        "dataops_validate_sql_with_log_analysis",
        fake_validate,
    )
    monkeypatch.setattr(sql_checkers.dataops_validate_tool, "cleanup_temp_tables", fake_cleanup)

    async def repair(messages):
        payload = json.loads(messages[1]["content"])
        repairs.append(payload)
        return AIMessage(
            content=json.dumps(
                {
                    "issue_id": payload["issue_id"],
                    "edits": [
                        {
                            "file": "dml",
                            "old_text": "SELECT *",
                            "new_text": "SELECT user_id, age",
                        }
                    ],
                }
            )
        )

    model = SimpleNamespace(ainvoke=repair)

    async def stream(messages, **kwargs):
        yield await model.ainvoke(messages, **kwargs)

    model.astream = stream
    context = SimpleNamespace(
        session=SimpleNamespace(outputs=tmp_path),
        get_plugin_config=lambda _: {"dataops": {"enabled": True}},
        get_model=lambda alias: model,
    )
    pipeline = sql_checkers.SQLCheckerPipeline(
        tmp_path,
        lambda: model,
        PLUGIN / "skills/sql-rules/references",
        {"dataops_validation_enabled": True},
        context=context,
    )
    result = await pipeline.run_plan(
        "create_ads_feature.sql", "insert_ads_feature.sql", repair=True
    )

    assert result["status"] == "PASS", result.get("original_msg")
    assert result["model_calls"] == 1
    assert repairs, "chain mode never invoked the bounded repair model"
    published = (tmp_path / "insert_ads_feature.sql").read_text(encoding="utf-8")
    assert "SELECT user_id, age" in published
    assert "SELECT *" not in published
    downstream = [
        sql
        for sql in submitted
        if sql.lstrip().upper().startswith("INSERT") and "ads_feature" in sql
    ]
    assert downstream
    assert "SELECT user_id, age" in downstream[0]
    assert "SELECT *" not in downstream[0]
    assert "adhoctemp.tmp_" in downstream[0].split("FROM", 1)[1]
