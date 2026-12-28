"""Regression tests for the multi-table plan bugs found in live runs.

Each test pins one defect that made a dependent unit fail to validate:

* the AST span dropped the last character of the table name;
* a downstream filter written as ``$date`` was reported as a partition
  mismatch;
* the plan-side and submit-side computed the partition date separately;
* each unit dropped its scratch table as soon as it finished, so a
  downstream unit read a table that no longer existed;
* the submit wrapper dropped the upstream's scratch table on its own, so the
  downstream unit read a table that no longer existed;
* a LATERAL VIEW's output alias was mistaken for an upstream column, which
  forced the upstream to run its DML and put it on the broken path.
"""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PLUGIN = Path(__file__).resolve().parents[1] / "dataagent/plugins/de-agent"
if str(PLUGIN) not in sys.path:
    sys.path.insert(0, str(PLUGIN))

from utils.sql_validation_plan import build_plan  # noqa: E402
from utils.sql_validation_plan_runner import (  # noqa: E402
    build_source_replacements,
    rewrite_unit_sql,
)

DDL_UPSTREAM = """CREATE EXTERNAL TABLE IF NOT EXISTS biads.ads_noah_common_user_exposure_cnt_23days_dm (
imei STRING COMMENT '设备ID',
app_id STRING COMMENT '应用ID',
user_23d_exposure_appcnt BIGINT COMMENT '23天曝光次数'
) COMMENT '用户曝光计数23天' PARTITIONED BY (pt_d STRING COMMENT '天分区') STORED AS ORC"""

DML_UPSTREAM = """INSERT OVERWRITE TABLE biads.ads_noah_common_user_exposure_cnt_23days_dm PARTITION(pt_d = '$date')
SELECT
  imei
  , app_id
  , SUM(user_1d_exposure_appcnt) AS user_23d_exposure_appcnt
FROM biads.ads_noah_common_user_exposure_cnt_one_day_dm
WHERE
  pt_d >= DATE_FORMAT(
    DATE_ADD(TO_DATE(FROM_UNIXTIME(UNIX_TIMESTAMP('$date', 'yyyyMMdd'))), 23 * -1),
    'yyyyMMdd'
  )
  AND pt_d < '$date'
GROUP BY
  imei
  , app_id"""

DDL_DOWNSTREAM = """CREATE EXTERNAL TABLE IF NOT EXISTS biads.ads_noah_common_user_exposure_cnt_23days_dm_ratio (
imei STRING COMMENT '设备ID',
app_id STRING COMMENT '应用ID',
user_23d_exposure_appcnt_ratio DECIMAL(38,6) COMMENT '23天曝光占比'
) COMMENT '用户曝光占比23天' PARTITIONED BY (pt_d STRING COMMENT '天分区') STORED AS ORC"""

DML_DOWNSTREAM = """INSERT OVERWRITE TABLE biads.ads_noah_common_user_exposure_cnt_23days_dm_ratio PARTITION(pt_d = '$date')
SELECT
  imei
  , app_id
  , CAST(SUM(user_23d_exposure_appcnt) AS DOUBLE) / CAST(COUNT(1) AS DOUBLE) AS user_23d_exposure_appcnt_ratio
FROM biads.ads_noah_common_user_exposure_cnt_23days_dm
WHERE
  pt_d = '$date'
GROUP BY
  imei
  , app_id"""

UPSTREAM_ID = "biads_ads_noah_common_user_exposure_cnt_23days_dm"
DOWNSTREAM_ID = "biads_ads_noah_common_user_exposure_cnt_23days_dm_ratio"


@pytest.fixture
def dependent_workspace(tmp_path):
    """A workspace with an upstream table and a table that depends on it."""
    (tmp_path / "create_ads_noah_common_user_exposure_cnt_23days_dm.sql").write_text(
        DDL_UPSTREAM, encoding="utf-8"
    )
    (tmp_path / "insert_ads_noah_common_user_exposure_cnt_23days_dm.sql").write_text(
        DML_UPSTREAM, encoding="utf-8"
    )
    (tmp_path / "create_ads_noah_common_user_exposure_cnt_23days_dm_ratio.sql").write_text(
        DDL_DOWNSTREAM, encoding="utf-8"
    )
    (tmp_path / "insert_ads_noah_common_user_exposure_cnt_23days_dm_ratio.sql").write_text(
        DML_DOWNSTREAM, encoding="utf-8"
    )
    return tmp_path


# ---------------------------------------------------------------------------
# Bug 1: the AST span dropped the last character
# ---------------------------------------------------------------------------


def test_rewrite_keeps_the_whole_table_name(dependent_workspace):
    """The scratch name must not lose its last character.

    ``meta["end"]`` is inclusive. Slicing with it as an exclusive bound turned
    ``..._23days_dm`` into ``..._23days_d``, and the downstream unit then read
    a table that did not exist.
    """
    plan = build_plan(dependent_workspace)
    replacements = build_source_replacements(
        plan, user_account="alice", partition_date="20271220", table_suffix=""
    )[DOWNSTREAM_ID]
    rewritten, applied, problems = rewrite_unit_sql(
        plan.units[DOWNSTREAM_ID],
        replacements=replacements,
        partition_date="20271220",
    )
    assert problems == []
    scratch = "adhoctemp.tmp_alice_20271220_ads_noah_common_user_exposure_cnt_23days_dm"
    assert scratch in rewritten
    # The old defect left a trailing "m" behind.
    assert "23days_dmm" not in rewritten
    assert applied[0]["to"] == scratch


def test_rewrite_of_a_name_ending_in_two_identical_letters(tmp_path):
    """A table whose name ends in a repeated letter must survive the splice."""
    (tmp_path / "create_ads_xx.sql").write_text(
        "CREATE EXTERNAL TABLE IF NOT EXISTS biads.ads_xx (a INT) "
        "PARTITIONED BY (pt_d STRING) STORED AS ORC",
        encoding="utf-8",
    )
    (tmp_path / "insert_ads_xx.sql").write_text(
        "INSERT OVERWRITE TABLE biads.ads_xx PARTITION(pt_d = '$date') "
        "SELECT a FROM biads.ads_yy WHERE pt_d = '$date'",
        encoding="utf-8",
    )
    (tmp_path / "create_ads_yy.sql").write_text(
        "CREATE EXTERNAL TABLE IF NOT EXISTS biads.ads_yy (a INT) "
        "PARTITIONED BY (pt_d STRING) STORED AS ORC",
        encoding="utf-8",
    )
    (tmp_path / "insert_ads_yy.sql").write_text(
        "INSERT OVERWRITE TABLE biads.ads_yy PARTITION(pt_d = '$date') "
        "SELECT a FROM dwd.src WHERE pt_d = '$date'",
        encoding="utf-8",
    )
    plan = build_plan(tmp_path)
    replacements = build_source_replacements(
        plan, user_account="alice", partition_date="20271220", table_suffix=""
    )["biads_ads_xx"]
    rewritten, _applied, problems = rewrite_unit_sql(
        plan.units["biads_ads_xx"],
        replacements=replacements,
        partition_date="20271220",
    )
    assert problems == []
    assert "adhoctemp.tmp_alice_20271220_ads_yy" in rewritten


# ---------------------------------------------------------------------------
# Bug 2: a "$date" filter was reported as a partition mismatch
# ---------------------------------------------------------------------------


def test_downstream_reading_the_run_date_is_not_a_mismatch(dependent_workspace):
    """Both sides of the dependency are written with ``$date``.

    The upstream writes ``pt_d = '$date'`` and the downstream reads
    ``pt_d = '$date'``. They denote the same day, so the plan must not report
    a partition mismatch.
    """
    plan = build_plan(dependent_workspace)
    replacements = build_source_replacements(
        plan, user_account="alice", partition_date="20271220", table_suffix=""
    )[DOWNSTREAM_ID]
    _rewritten, _applied, problems = rewrite_unit_sql(
        plan.units[DOWNSTREAM_ID],
        replacements=replacements,
        partition_date="20271220",
    )
    assert problems == []


def test_a_hardcoded_different_date_is_still_a_mismatch(tmp_path):
    """The check must still catch a genuine partition mismatch."""
    (tmp_path / "create_ads_up.sql").write_text(
        "CREATE EXTERNAL TABLE IF NOT EXISTS biads.ads_up (a INT) "
        "PARTITIONED BY (pt_d STRING) STORED AS ORC",
        encoding="utf-8",
    )
    (tmp_path / "insert_ads_up.sql").write_text(
        "INSERT OVERWRITE TABLE biads.ads_up PARTITION(pt_d = '$date') "
        "SELECT a FROM dwd.src WHERE pt_d = '$date'",
        encoding="utf-8",
    )
    (tmp_path / "create_ads_down.sql").write_text(
        "CREATE EXTERNAL TABLE IF NOT EXISTS biads.ads_down (a INT) "
        "PARTITIONED BY (pt_d STRING) STORED AS ORC",
        encoding="utf-8",
    )
    (tmp_path / "insert_ads_down.sql").write_text(
        "INSERT OVERWRITE TABLE biads.ads_down PARTITION(pt_d = '$date') "
        "SELECT a FROM biads.ads_up WHERE pt_d = '20260101'",
        encoding="utf-8",
    )
    plan = build_plan(tmp_path)
    replacements = build_source_replacements(
        plan, user_account="alice", partition_date="20271220", table_suffix=""
    )["biads_ads_down"]
    _rewritten, _applied, problems = rewrite_unit_sql(
        plan.units["biads_ads_down"],
        replacements=replacements,
        partition_date="20271220",
    )
    assert any("分区不一致" in item for item in problems)


# ---------------------------------------------------------------------------
# Bug 4: a unit dropped its scratch table before the downstream read it
# ---------------------------------------------------------------------------


def _load_pipeline():
    from dataagent.extensions.loading import PythonLoader

    loader = PythonLoader()
    tool = loader.load(PLUGIN, "tools/sql_checkers.py:check_and_repair_sql")
    return tool, sys.modules[tool.__module__]


def test_scratch_tables_outlive_the_upstream_unit(dependent_workspace, monkeypatch):
    """The upstream scratch table must still exist when the downstream runs.

    Each unit used to drop its own scratch table as soon as its submission
    ended, so the downstream unit read a table that had already been removed.
    """
    from utils import sql_checkers

    events = []

    async def fake_validate(
        sql, *, attempt, prior_attempts, context, _enable_thinking=False, **kwargs
    ):
        events.append(("submit", sql))
        if sql.strip().upper().startswith("CREATE"):
            return {"passed": True, "job_id": "j"}
        # A DML that reads a scratch table fails when that table is gone.
        for kind, payload in events:
            if kind == "drop" and payload in sql:
                return {"passed": False, "error": f"table not found: {payload}"}
        return {"passed": True, "job_id": "j"}

    async def fake_cleanup(sql, *, context, partition_date=None):
        return None

    async def fake_cleanup_by_name(name, *, context, context_label="x"):
        events.append(("drop", name))
        return f"job-{name}"

    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool,
        "dataops_validate_sql_with_log_analysis",
        fake_validate,
    )
    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool, "_cleanup_temp_table_wrapper", fake_cleanup
    )
    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool,
        "_cleanup_temp_table_by_name",
        fake_cleanup_by_name,
    )

    context = SimpleNamespace(
        session=SimpleNamespace(outputs=dependent_workspace),
        get_plugin_config=lambda _: {"dataops": {"enabled": True}},
        get_model=lambda alias: pytest.fail("No model expected in these tests"),
    )
    pipeline = sql_checkers.SQLCheckerPipeline(
        dependent_workspace,
        lambda: pytest.fail("No model expected in these tests"),
        PLUGIN / "skills/sql-rules/references",
        {"dataops_validation_enabled": True},
        context=context,
    )
    result = asyncio.run(pipeline.run_plan(repair=False))

    assert result["status"] == "PASS"
    statuses = {unit["id"]: unit["status"] for unit in result["units"]}
    assert statuses[UPSTREAM_ID] == "PASS"
    assert statuses[DOWNSTREAM_ID] == "PASS"

    # The drops come after every submission.
    submits = [i for i, (kind, _) in enumerate(events) if kind == "submit"]
    drops = [i for i, (kind, _) in enumerate(events) if kind == "drop"]
    assert submits and drops
    assert max(submits) < min(drops)


def test_plan_cleanup_drops_downstream_first(dependent_workspace, monkeypatch):
    """The downstream scratch table is dropped before the upstream's."""
    from utils import sql_checkers

    dropped = []

    async def fake_validate(
        sql, *, attempt, prior_attempts, context, _enable_thinking=False, **kwargs
    ):
        return {"passed": True, "job_id": "j"}

    async def fake_cleanup(sql, *, context, partition_date=None):
        return None

    async def fake_cleanup_by_name(name, *, context, context_label="x"):
        dropped.append(name)
        return f"job-{name}"

    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool,
        "dataops_validate_sql_with_log_analysis",
        fake_validate,
    )
    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool, "_cleanup_temp_table_wrapper", fake_cleanup
    )
    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool,
        "_cleanup_temp_table_by_name",
        fake_cleanup_by_name,
    )

    context = SimpleNamespace(
        session=SimpleNamespace(outputs=dependent_workspace),
        get_plugin_config=lambda _: {"dataops": {"enabled": True}},
        get_model=lambda alias: pytest.fail("No model expected in these tests"),
    )
    pipeline = sql_checkers.SQLCheckerPipeline(
        dependent_workspace,
        lambda: pytest.fail("No model expected in these tests"),
        PLUGIN / "skills/sql-rules/references",
        {"dataops_validation_enabled": True},
        context=context,
    )
    asyncio.run(pipeline.run_plan(repair=False))

    assert len(dropped) == 2
    assert "23days_dm_ratio" in dropped[0]
    assert "23days_dm" in dropped[1]


# ---------------------------------------------------------------------------
# Bug 3: the two sides computed the partition date separately
# ---------------------------------------------------------------------------


def test_the_plan_passes_one_partition_date_to_the_submit_side(dependent_workspace, monkeypatch):
    """Every submission must use the same partition date.

    The plan side derives the upstream's scratch name from its own date. If
    the submit side recomputed the date, the two names could differ and the
    downstream would read a table that was never created.
    """
    from utils import sql_checkers

    dates = []

    async def fake_validate(
        sql, *, attempt, prior_attempts, context, _enable_thinking=False, **kwargs
    ):
        dates.append(kwargs.get("_partition_date"))
        return {"passed": True, "job_id": "j"}

    async def fake_cleanup(sql, *, context, partition_date=None):
        return None

    async def fake_cleanup_by_name(name, *, context, context_label="x"):
        return None

    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool,
        "dataops_validate_sql_with_log_analysis",
        fake_validate,
    )
    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool, "_cleanup_temp_table_wrapper", fake_cleanup
    )
    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool,
        "_cleanup_temp_table_by_name",
        fake_cleanup_by_name,
    )

    context = SimpleNamespace(
        session=SimpleNamespace(outputs=dependent_workspace),
        get_plugin_config=lambda _: {"dataops": {"enabled": True}},
        get_model=lambda alias: pytest.fail("No model expected in these tests"),
    )
    pipeline = sql_checkers.SQLCheckerPipeline(
        dependent_workspace,
        lambda: pytest.fail("No model expected in these tests"),
        PLUGIN / "skills/sql-rules/references",
        {"dataops_validation_enabled": True},
        context=context,
    )
    asyncio.run(pipeline.run_plan(repair=False))

    assert dates, "nothing was submitted"
    assert len(set(dates)) == 1, f"the two sides used different dates: {dates}"
    assert all(date and len(date) == 8 for date in dates)


# ---------------------------------------------------------------------------
# The submit wrapper dropped the upstream's scratch table on its own
# ---------------------------------------------------------------------------


def test_the_wrapper_keeps_the_scratch_table_when_the_chain_asks(tmp_path, monkeypatch):
    """The wrapper must not drop the table the downstream unit still reads.

    The wrapper drops a pure-DML scratch table as soon as the submission
    ends. In a chain the upstream's DML target table is exactly the table
    the downstream reads, so the chain has to be able to say "keep it".
    """
    from utils import dataops_validate_tool

    async def fake_validate(sql, *, context, **_kwargs):
        return {"passed": True, "job_id": "j"}

    monkeypatch.setattr(dataops_validate_tool, "dataops_validate_sql", fake_validate)

    class _Context:
        def get_plugin_config(self, _name):
            return {}

    import inspect

    source = inspect.getsource(dataops_validate_tool.dataops_validate_sql_with_log_analysis)
    assert "_keep_scratch_table" in source, "the wrapper takes no keep flag"
    assert "not _keep_scratch_table" in source, "the wrapper ignores the keep flag"


def test_a_chain_run_asks_the_wrapper_to_keep_the_table(dependent_workspace, monkeypatch):
    """Every submission in a chain must ask the wrapper to keep its table."""
    from utils import sql_checkers

    flags = []

    async def fake_validate(
        sql, *, attempt, prior_attempts, context, _enable_thinking=False, **kwargs
    ):
        flags.append(kwargs.get("_keep_scratch_table"))
        return {"passed": True, "job_id": "j"}

    async def fake_cleanup(sql, *, context, partition_date=None):
        return None

    async def fake_cleanup_by_name(name, *, context, context_label="x"):
        return None

    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool,
        "dataops_validate_sql_with_log_analysis",
        fake_validate,
    )
    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool, "_cleanup_temp_table_wrapper", fake_cleanup
    )
    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool,
        "_cleanup_temp_table_by_name",
        fake_cleanup_by_name,
    )

    context = SimpleNamespace(
        session=SimpleNamespace(outputs=dependent_workspace),
        get_plugin_config=lambda _: {"dataops": {"enabled": True}},
        get_model=lambda alias: pytest.fail("No model expected in these tests"),
    )
    pipeline = sql_checkers.SQLCheckerPipeline(
        dependent_workspace,
        lambda: pytest.fail("No model expected in these tests"),
        PLUGIN / "skills/sql-rules/references",
        {"dataops_validation_enabled": True},
        context=context,
    )
    asyncio.run(pipeline.run_plan(repair=False))

    assert flags, "nothing was submitted"
    assert all(flag is True for flag in flags), f"a submission skipped the keep flag: {flags}"


# ---------------------------------------------------------------------------
# A LATERAL VIEW's alias is not an upstream column
# ---------------------------------------------------------------------------


LATERAL_DDL = """CREATE EXTERNAL TABLE IF NOT EXISTS biads.ads_tag_top10list_dm (
udid STRING COMMENT '设备',
user_oper_tag_top10weightlist_seq10_by_weight_udid STRING COMMENT 'Top10标签串'
) COMMENT 'Top10标签' PARTITIONED BY (pt_d STRING COMMENT '天分区') STORED AS ORC"""

LATERAL_DML = """INSERT OVERWRITE TABLE biads.ads_tag_top10sum_dm PARTITION(pt_d = '$date')
SELECT udid, sum(x) AS user_oper_tag_top10weight_sum
FROM biads.ads_tag_top10list_dm
LATERAL VIEW explode(split(user_oper_tag_top10weightlist_seq10_by_weight_udid, ',')) x AS x
WHERE pt_d = '$date'
GROUP BY udid"""


def test_a_lateral_view_alias_is_not_read_as_an_upstream_column():
    """The LATERAL VIEW's output alias must not count as an upstream column.

    Counting it made the upstream look like it had to run its DML, which put
    the chain on the path where the upstream's table was dropped too early.
    """
    from utils.sql_validation_plan import referenced_columns

    referenced = referenced_columns(LATERAL_DML, "ads_tag_top10list_dm")
    assert "x" not in referenced
    assert "user_oper_tag_top10weightlist_seq10_by_weight_udid" in referenced


def test_a_lateral_view_chain_keeps_the_upstream_schema_only(tmp_path):
    """A LATERAL VIEW chain must not force the upstream to run its DML."""
    (tmp_path / "create_ads_tag_top10list_dm.sql").write_text(LATERAL_DDL, encoding="utf-8")
    (tmp_path / "insert_ads_tag_top10list_dm.sql").write_text(
        "INSERT OVERWRITE TABLE biads.ads_tag_top10list_dm PARTITION(pt_d = '$date') "
        "SELECT udid, user_oper_tag_top10weightlist_seq10_by_weight_udid "
        "FROM dwd.src WHERE pt_d = '$date'",
        encoding="utf-8",
    )
    (tmp_path / "create_ads_tag_top10sum_dm.sql").write_text(
        "CREATE EXTERNAL TABLE IF NOT EXISTS biads.ads_tag_top10sum_dm ("
        "udid STRING COMMENT '设备', "
        "user_oper_tag_top10weight_sum BIGINT COMMENT '权重和') "
        "COMMENT 'Top10权重和' PARTITIONED BY (pt_d STRING COMMENT '天分区') STORED AS ORC",
        encoding="utf-8",
    )
    (tmp_path / "insert_ads_tag_top10sum_dm.sql").write_text(LATERAL_DML, encoding="utf-8")
    plan = build_plan(tmp_path)
    assert plan.units["biads_ads_tag_top10list_dm"].mode == "schema_only"
    assert plan.units["biads_ads_tag_top10sum_dm"].mode == "full"


# ---------------------------------------------------------------------------
# A pair that reads a session-produced table is checked as a chain
# ---------------------------------------------------------------------------


def test_a_pair_with_a_session_upstream_is_checked_as_a_chain(dependent_workspace, monkeypatch):
    """Passing paths must not cut the chain.

    The agent passed the pair's paths in the failing run, which ran the pair
    on its own. The downstream then read the production table, which does not
    exist yet. Such a pair is checked as part of the chain instead.
    """
    from utils import sql_checkers

    submitted = []

    async def fake_validate(
        sql, *, attempt, prior_attempts, context, _enable_thinking=False, **kwargs
    ):
        submitted.append(sql)
        return {"passed": True, "job_id": "j"}

    async def fake_cleanup(sql, *, context, partition_date=None):
        return None

    async def fake_cleanup_by_name(name, *, context, context_label="x"):
        return None

    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool,
        "dataops_validate_sql_with_log_analysis",
        fake_validate,
    )
    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool, "_cleanup_temp_table_wrapper", fake_cleanup
    )
    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool,
        "_cleanup_temp_table_by_name",
        fake_cleanup_by_name,
    )

    context = SimpleNamespace(
        session=SimpleNamespace(outputs=dependent_workspace),
        get_plugin_config=lambda _: {"dataops": {"enabled": True}},
        get_model=lambda alias: pytest.fail("No model expected in these tests"),
    )
    pipeline = sql_checkers.SQLCheckerPipeline(
        dependent_workspace,
        lambda: pytest.fail("No model expected in these tests"),
        PLUGIN / "skills/sql-rules/references",
        {"dataops_validation_enabled": True},
        context=context,
    )
    result = asyncio.run(
        pipeline.run_plan(
            "create_ads_noah_common_user_exposure_cnt_23days_dm_ratio.sql",
            "insert_ads_noah_common_user_exposure_cnt_23days_dm_ratio.sql",
            repair=False,
        )
    )

    assert result.get("mode") == "plan", "the pair was not upgraded to a chain"
    units = {unit["id"]: unit["status"] for unit in result.get("units", [])}
    assert units, "the chain ran no units"

    downstream = [sql for sql in submitted if "INSERT" in sql]
    assert downstream, "the downstream was never submitted"
    # The downstream must read the upstream's scratch table. The upstream's
    # name is a prefix of the downstream's own name, so the source clause is
    # what matters here.
    from_clause = downstream[0].split("FROM", 1)[1]
    assert "biads.ads_noah_common_user_exposure_cnt_23days_dm" not in from_clause
    assert "adhoctemp.tmp_" in from_clause


def test_a_standalone_pair_stays_a_single_pair_run(tmp_path, monkeypatch):
    """A pair that reads no session-produced table must not be upgraded."""

    from utils import sql_checkers

    (tmp_path / "create_ads_solo_dm.sql").write_text(
        "CREATE EXTERNAL TABLE IF NOT EXISTS biads.ads_solo_dm (udid STRING COMMENT '设备') "
        "COMMENT '独立' PARTITIONED BY (pt_d STRING COMMENT '天分区') STORED AS ORC",
        encoding="utf-8",
    )
    (tmp_path / "insert_ads_solo_dm.sql").write_text(
        "INSERT OVERWRITE TABLE biads.ads_solo_dm PARTITION(pt_d = '$date') "
        "SELECT udid FROM dwd.src WHERE pt_d = '$date'",
        encoding="utf-8",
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
    result = asyncio.run(
        pipeline.run_plan("create_ads_solo_dm.sql", "insert_ads_solo_dm.sql", repair=False)
    )
    assert result.get("mode") == "rules", "a standalone pair was upgraded to a chain"


# ---------------------------------------------------------------------------
# A cached verdict must not stand in for a scratch table
# ---------------------------------------------------------------------------


CACHED_DDL_UP = """CREATE EXTERNAL TABLE IF NOT EXISTS biads.ads_cached_up (
udid STRING COMMENT '设备',
user_extra STRING COMMENT '列'
) COMMENT '上游' PARTITIONED BY (pt_d STRING COMMENT '天分区') STORED AS ORC"""

CACHED_DML_UP = """INSERT OVERWRITE TABLE biads.ads_cached_up PARTITION(pt_d = '$date')
SELECT udid, user_extra FROM dwd.src WHERE pt_d = '$date'"""

CACHED_DDL_DOWN = """CREATE EXTERNAL TABLE IF NOT EXISTS biads.ads_cached_down (
udid STRING COMMENT '设备',
user_extra STRING COMMENT '列'
) COMMENT '下游' PARTITIONED BY (pt_d STRING COMMENT '天分区') STORED AS ORC"""

CACHED_DML_DOWN = """INSERT OVERWRITE TABLE biads.ads_cached_down PARTITION(pt_d = '$date')
SELECT udid, user_extra FROM biads.ads_cached_up WHERE pt_d = '$date'"""


def _cached_workspace(tmp_path):
    (tmp_path / "create_ads_cached_up.sql").write_text(CACHED_DDL_UP, encoding="utf-8")
    (tmp_path / "insert_ads_cached_up.sql").write_text(CACHED_DML_UP, encoding="utf-8")
    (tmp_path / "create_ads_cached_down.sql").write_text(CACHED_DDL_DOWN, encoding="utf-8")
    (tmp_path / "insert_ads_cached_down.sql").write_text(CACHED_DML_DOWN, encoding="utf-8")
    return tmp_path


def test_a_consumed_unit_is_submitted_again_when_its_verdict_is_cached(tmp_path, monkeypatch):
    """A cached verdict must not replace the scratch table it stood for.

    A verdict cached by an earlier round says "this SQL's syntax is fine". The
    scratch table that round created was dropped when that round ended. A
    consumer reading it would find nothing there, so the upstream has to be
    submitted again.
    """
    from utils import sql_checkers

    workspace = _cached_workspace(tmp_path)
    submitted = []

    async def fake_validate(
        sql, *, attempt, prior_attempts, context, _enable_thinking=False, **kwargs
    ):
        submitted.append(sql)
        return {"passed": True, "job_id": "j"}

    async def fake_cleanup(sql, *, context, partition_date=None):
        return None

    async def fake_cleanup_by_name(name, *, context, context_label="x"):
        return None

    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool,
        "dataops_validate_sql_with_log_analysis",
        fake_validate,
    )
    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool, "_cleanup_temp_table_wrapper", fake_cleanup
    )
    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool,
        "_cleanup_temp_table_by_name",
        fake_cleanup_by_name,
    )

    context = SimpleNamespace(
        session=SimpleNamespace(outputs=workspace),
        get_plugin_config=lambda _: {"dataops": {"enabled": True}},
        get_model=lambda alias: pytest.fail("No model expected in these tests"),
    )

    def _pipeline():
        return sql_checkers.SQLCheckerPipeline(
            workspace,
            lambda: pytest.fail("No model expected in these tests"),
            PLUGIN / "skills/sql-rules/references",
            {"dataops_validation_enabled": True},
            context=context,
        )

    # First round: everything is submitted.
    asyncio.run(_pipeline().run_plan(repair=False))
    first_round = list(submitted)
    assert first_round, "the first round submitted nothing"

    # Second round: the upstream's verdict is cached, so only its SQL digest
    # decides whether it is submitted again.
    submitted.clear()
    asyncio.run(_pipeline().run_plan(repair=False))
    second_round = list(submitted)

    upstream_creates = [sql for sql in second_round if "CREATE" in sql and "ads_cached_up" in sql]
    assert upstream_creates, (
        "the upstream was not submitted again, so its scratch table was never "
        "created and the consumer reads a table that does not exist"
    )


def test_a_unit_without_consumers_may_reuse_its_cached_verdict(tmp_path, monkeypatch):
    """A unit nobody reads may reuse its cached verdict.

    Nothing depends on its scratch table, so there is nothing to materialize.
    """
    from utils import sql_checkers

    workspace = _cached_workspace(tmp_path)
    # Drop the downstream so the upstream has no consumer.
    (workspace / "create_ads_cached_down.sql").unlink()
    (workspace / "insert_ads_cached_down.sql").unlink()

    submitted = []

    async def fake_validate(
        sql, *, attempt, prior_attempts, context, _enable_thinking=False, **kwargs
    ):
        submitted.append(sql)
        return {"passed": True, "job_id": "j"}

    async def fake_cleanup(sql, *, context, partition_date=None):
        return None

    async def fake_cleanup_by_name(name, *, context, context_label="x"):
        return None

    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool,
        "dataops_validate_sql_with_log_analysis",
        fake_validate,
    )
    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool, "_cleanup_temp_table_wrapper", fake_cleanup
    )
    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool,
        "_cleanup_temp_table_by_name",
        fake_cleanup_by_name,
    )

    context = SimpleNamespace(
        session=SimpleNamespace(outputs=workspace),
        get_plugin_config=lambda _: {"dataops": {"enabled": True}},
        get_model=lambda alias: pytest.fail("No model expected in these tests"),
    )

    def _pipeline():
        return sql_checkers.SQLCheckerPipeline(
            workspace,
            lambda: pytest.fail("No model expected in these tests"),
            PLUGIN / "skills/sql-rules/references",
            {"dataops_validation_enabled": True},
            context=context,
        )

    asyncio.run(_pipeline().run_plan(repair=False))
    submitted.clear()
    asyncio.run(_pipeline().run_plan(repair=False))

    assert not submitted, "a unit without consumers was submitted again"


def _patched_cached_pipeline(monkeypatch, workspace, validate):
    from utils import sql_checkers

    async def fake_cleanup(sql, *, context, partition_date=None):
        return None

    async def fake_cleanup_by_name(name, *, context, context_label="x"):
        return None

    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool,
        "dataops_validate_sql_with_log_analysis",
        validate,
    )
    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool, "_cleanup_temp_table_wrapper", fake_cleanup
    )
    monkeypatch.setattr(
        sql_checkers.dataops_validate_tool,
        "_cleanup_temp_table_by_name",
        fake_cleanup_by_name,
    )
    context = SimpleNamespace(
        session=SimpleNamespace(outputs=workspace),
        get_plugin_config=lambda _: {"dataops": {"enabled": True}},
        get_model=lambda alias: pytest.fail("No model expected in these tests"),
    )

    def _pipeline():
        return sql_checkers.SQLCheckerPipeline(
            workspace,
            lambda: pytest.fail("No model expected in these tests"),
            PLUGIN / "skills/sql-rules/references",
            {"dataops_validation_enabled": True},
            context=context,
        )

    return _pipeline


def test_upstream_schema_change_invalidates_the_cached_downstream_verdict(tmp_path, monkeypatch):
    """A cached downstream verdict is stale once its upstream DDL changes."""
    workspace = _cached_workspace(tmp_path)
    submitted = []

    async def fake_validate(
        sql, *, attempt, prior_attempts, context, _enable_thinking=False, **kwargs
    ):
        submitted.append((sql, attempt))
        return {"passed": True, "job_id": "j"}

    _pipeline = _patched_cached_pipeline(monkeypatch, workspace, fake_validate)

    first = asyncio.run(_pipeline().run_plan(repair=False))
    assert first["status"] == "PASS"
    submitted.clear()

    (workspace / "create_ads_cached_up.sql").write_text(
        CACHED_DDL_UP.replace(",\nuser_extra STRING COMMENT '列'", ""), encoding="utf-8"
    )
    (workspace / "insert_ads_cached_up.sql").write_text(
        CACHED_DML_UP.replace("SELECT udid, user_extra", "SELECT udid"), encoding="utf-8"
    )
    second = asyncio.run(_pipeline().run_plan(repair=False))
    assert second["status"] == "PASS", second.get("original_msg")

    downstream = [
        (sql, attempt) for sql, attempt in submitted if "INSERT" in sql and "ads_cached_down" in sql
    ]
    assert downstream, "the downstream verdict stayed cached after its upstream changed"
    assert downstream[0][1] == 2


def test_an_unchanged_chain_can_run_more_than_ten_rounds(tmp_path, monkeypatch):
    """Re-materializing an unchanged consumed unit must not spend budget."""
    workspace = _cached_workspace(tmp_path)
    submitted = []

    async def fake_validate(
        sql, *, attempt, prior_attempts, context, _enable_thinking=False, **kwargs
    ):
        submitted.append((sql, attempt))
        return {"passed": True, "job_id": "j"}

    _pipeline = _patched_cached_pipeline(monkeypatch, workspace, fake_validate)

    for _round in range(12):
        result = asyncio.run(_pipeline().run_plan(repair=False))
        assert result["status"] == "PASS", result.get("original_msg")
        assert (result.get("dataops") or {}).get("reason") != "attempts_exhausted"

    upstream_creates = [
        (sql, attempt) for sql, attempt in submitted if "CREATE" in sql and "ads_cached_up" in sql
    ]
    assert len(upstream_creates) >= 12
    assert all(1 <= attempt <= 10 for _sql, attempt in submitted)


def test_a_failed_materialization_clears_the_cache_and_counts_as_an_attempt(tmp_path, monkeypatch):
    workspace = _cached_workspace(tmp_path)
    calls = []
    upstream_calls = []

    async def fake_validate(
        sql, *, attempt, prior_attempts, context, _enable_thinking=False, **kwargs
    ):
        calls.append((sql, attempt))
        if "CREATE" in sql and "ads_cached_up" in sql:
            upstream_calls.append(attempt)
            if len(upstream_calls) == 2:
                return {"passed": False, "error": "materialization failed"}
        return {"passed": True, "job_id": "j"}

    _pipeline = _patched_cached_pipeline(monkeypatch, workspace, fake_validate)

    first = asyncio.run(_pipeline().run_plan(repair=False))
    assert first["status"] == "PASS"
    calls.clear()

    second = asyncio.run(_pipeline().run_plan(repair=False))
    assert second["status"] == "BLOCKED"
    upstream_attempts = [attempt for sql, attempt in calls if "CREATE" in sql]
    assert upstream_attempts == [1]

    calls.clear()
    third = asyncio.run(_pipeline().run_plan(repair=False))
    assert third["status"] == "PASS", third.get("original_msg")
    retry_attempts = [attempt for sql, attempt in calls if "CREATE" in sql]
    assert retry_attempts == [3]
