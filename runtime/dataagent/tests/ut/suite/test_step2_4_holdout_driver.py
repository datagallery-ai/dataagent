"""Unit tests for step2_4 holdout export driver wiring."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

_SUITE = (
    Path(__file__).resolve().parents[3]
    / "dataagent/core/suite/builtin_suites/data_analysis"
)
_SCRIPTS = _SUITE / "skill/feature_engineer/scripts"
_DRIVER = _SCRIPTS / "step2_4_driver.py"


def _run(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(_DRIVER), *args],
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
    )


def _write_data_source(work: Path, dialect: str = "clickhouse") -> None:
    sys.path.insert(0, str(_SUITE))
    import sql_dialect  # noqa: E402

    payload = sql_dialect.get_profile(dialect).data_source_payload()
    (work / "data_source.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _write_schema(work: Path) -> None:
    (work / "schema_resolution.json").write_text(
        json.dumps(
            {
                "output_database": "out_db",
                "user_id": "usid",
                "label": "label",
                "age": "age",
                "gender": "gender",
                "source_tables": ["t1"],
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    _write_data_source(work)


def _write_holdout_stats(work: Path) -> None:
    (work / "step1_sample_stats.json").write_text(
        json.dumps(
            {
                "test_set_stats": {
                    "positive": 10,
                    "negative": 40,
                    "total": 50,
                    "train_overlap": 0,
                }
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )


def test_prepare_sets_holdout_flag_and_train_count_job(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    _write_schema(work)
    _write_holdout_stats(work)

    completed = _run(["prepare", "--schema", "schema_resolution.json", "--out-dir", "."], cwd=work)

    assert completed.returncode == 0, completed.stderr
    manifest = json.loads((work / "step2_4_run.json").read_text(encoding="utf-8"))
    assert manifest.get("holdout_export") is True
    assert "raw_step2_4_count_train.json" in manifest["export"]
    job_names = [job["name"] for job in manifest["jobs"]]
    assert "step2_4_wide_userfiltered" in job_names
    assert "step2_4_count_train" in job_names
    assert (work / "step2_4_holdout_materialize_expanded.sql").is_file()
    materialize_sql = (work / "step2_4_holdout_materialize_expanded.sql").read_text(encoding="utf-8")
    assert "step2_4_wide_test_holdout" in materialize_sql
    assert "MergeTree" in materialize_sql
    train_batch_sql = (work / "step2_4_count_train_expanded.sql").read_text(encoding="utf-8")
    assert "step1_temp_sampled_users" in train_batch_sql
    assert "count()" in train_batch_sql


def test_prepare_holdout_splits_materialize_for_mysql(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    _write_schema(work)
    _write_data_source(work, dialect="mysql")
    _write_holdout_stats(work)

    completed = _run(["prepare", "--schema", "schema_resolution.json", "--out-dir", "."], cwd=work)

    assert completed.returncode == 0, completed.stderr
    manifest = json.loads((work / "step2_4_run.json").read_text(encoding="utf-8"))
    assert manifest.get("holdout_export") is True
    job_names = [job["name"] for job in manifest["jobs"]]
    assert "step2_4_wide_userfiltered_drop" in job_names
    assert "step2_4_wide_userfiltered" in job_names
    holdout_jobs = manifest.get("holdout_materialize_jobs") or []
    assert [job["name"] for job in holdout_jobs] == [
        "step2_4_wide_test_holdout_drop",
        "step2_4_wide_test_holdout",
    ]
    assert (work / "step2_4_holdout_materialize_drop.sql").is_file()
    create_sql = (work / "step2_4_holdout_materialize_expanded.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE" in create_sql
    assert "FORMAT JSON" not in (work / "step2_4_count_train_expanded.sql").read_text(encoding="utf-8")
    assert "COUNT(*)" in (work / "step2_4_count_train_expanded.sql").read_text(encoding="utf-8")


def test_export_plan_uses_train_join_and_holdout_block(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    _write_schema(work)
    _write_holdout_stats(work)
    assert _run(["prepare", "--schema", "schema_resolution.json", "--out-dir", "."], cwd=work).returncode == 0

    (work / "raw_step2_4_count_train.json").write_text(
        json.dumps({"rows": [{"n_rows": "3"}]}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    completed = _run(
        [
            "export-plan",
            "--raw-count",
            "raw_step2_4_count_train.json",
            "--schema",
            "schema_resolution.json",
            "--batch-size",
            "2",
            "--out-dir",
            ".",
        ],
        cwd=work,
    )
    assert completed.returncode == 0, completed.stderr
    batch1 = (work / "step2_4_export_batch_0001.sql").read_text(encoding="utf-8")
    assert "step1_temp_sampled_users" in batch1
    manifest = json.loads((work / "step2_4_run.json").read_text(encoding="utf-8"))
    assert manifest.get("holdout", {}).get("export_plan", "").startswith(
        "python skill/feature-engineer/scripts/step2_4_driver.py holdout-export-plan"
    )


def test_holdout_export_plan_writes_test_batches(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    _write_schema(work)
    _write_holdout_stats(work)
    assert _run(["prepare", "--schema", "schema_resolution.json", "--out-dir", "."], cwd=work).returncode == 0
    (work / "step2_4_run.json").write_text(
        json.dumps({"holdout_export": True}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (work / "raw_step2_4_holdout_count.json").write_text(
        json.dumps({"rows": [{"n_rows": "2"}]}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    completed = _run(
        [
            "holdout-export-plan",
            "--raw-count",
            "raw_step2_4_holdout_count.json",
            "--schema",
            "schema_resolution.json",
            "--batch-size",
            "999",
            "--out-dir",
            ".",
        ],
        cwd=work,
    )
    assert completed.returncode == 0, completed.stderr
    assert (work / "step2_4_holdout_export_batch_0001.sql").is_file()
    sql = (work / "step2_4_holdout_export_batch_0001.sql").read_text(encoding="utf-8")
    assert "step2_4_wide_test_holdout" in sql
    manifest = json.loads((work / "step2_4_run.json").read_text(encoding="utf-8"))
    assert "step2_4_wide_test.csv" in manifest["holdout"]["after_collect"]