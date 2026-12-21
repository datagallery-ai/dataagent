"""Receipt placement: acceptance lifts nested receipts and scripts write the root copy."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

_ACCEPTANCE_PATH = (
    Path(__file__).resolve().parents[3]
    / "dataagent"
    / "core"
    / "suite"
    / "builtin_suites"
    / "data_analysis"
    / "tools"
    / "workflow"
    / "receipt_acceptance.py"
)
_ACCEPTANCE_SPEC = importlib.util.spec_from_file_location("receipt_acceptance_under_test", _ACCEPTANCE_PATH)
assert _ACCEPTANCE_SPEC is not None and _ACCEPTANCE_SPEC.loader is not None
_ACCEPTANCE = importlib.util.module_from_spec(_ACCEPTANCE_SPEC)
_ACCEPTANCE_SPEC.loader.exec_module(_ACCEPTANCE)

_SKILL_ROOT = (
    Path(__file__).resolve().parents[3]
    / "dataagent"
    / "core"
    / "suite"
    / "builtin_suites"
    / "data_analysis"
    / "skill"
)
_STEP2_RECEIPT = _SKILL_ROOT / "feature_engineer" / "scripts" / "step2_5_receipt.py"
_STEP3_RECEIPT = _SKILL_ROOT / "model_engineer" / "scripts" / "write_step3_receipt.py"
_STEP4 = _SKILL_ROOT / "nl2sql" / "scripts" / "step4_1_generate_sql.py"


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _receipt(summary: str, relative_path: str) -> dict:
    return {
        "summary": summary,
        "artifacts": [{"kind": "file", "path": relative_path, "type": "json"}],
    }


def test_dispatch_lines_name_receipt_absolute_path(tmp_path: Path) -> None:
    workspace = tmp_path / "subagents" / "abc"
    text = "\n".join(_ACCEPTANCE.receipt_dispatch_lines(workspace))

    receipt_path = workspace.resolve() / "receipt.json"
    assert f"Receipt absolute path: {receipt_path}" in text
    assert "Do not write receipt.json under OUTPUT_DIR/ or work/." in text
    assert f'export RECEIPT_PATH="{receipt_path}"' in text
    assert f'export OUTPUT_DIR="{workspace.resolve()}"' in text


def test_read_job_receipt_lifts_output_dir_and_rewrites_paths(tmp_path: Path) -> None:
    artifact = tmp_path / "OUTPUT_DIR" / "report.json"
    _write_json(artifact, {"ok": True})
    _write_json(tmp_path / "OUTPUT_DIR" / "receipt.json", _receipt("done", "report.json"))

    receipt = _ACCEPTANCE.load_normalized_receipt(tmp_path)
    _ACCEPTANCE.precheck_receipt_artifacts(receipt, job_workspace=tmp_path)

    assert receipt["artifacts"][0]["path"] == "OUTPUT_DIR/report.json"
    assert not (tmp_path / "receipt.json").exists()


def test_read_job_receipt_lifts_work_directory(tmp_path: Path) -> None:
    artifact = tmp_path / "work" / "schema_resolution.json"
    _write_json(artifact, {"source_tables": []})
    _write_json(tmp_path / "work" / "receipt.json", _receipt("done", "schema_resolution.json"))

    receipt = _ACCEPTANCE.load_normalized_receipt(tmp_path)

    assert receipt["artifacts"][0]["path"] == "work/schema_resolution.json"
    assert not (tmp_path / "receipt.json").exists()


def test_missing_receipt_lists_every_candidate(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Receipt candidates:") as raised:
        _ACCEPTANCE.load_normalized_receipt(tmp_path)

    message = str(raised.value)
    assert "(missing)" in message
    assert "OUTPUT_DIR" in message
    assert "work" in message
    assert "workspace root" in _ACCEPTANCE.retry_reason_for_phase("receipt_validation", message)


def test_precheck_reports_every_missing_artifact(tmp_path: Path) -> None:
    receipt = {
        "summary": "done",
        "artifacts": [
            {"path": "missing-a.json", "type": "json"},
            {"path": "missing-b.json", "type": "json"},
        ],
    }

    with pytest.raises(ValueError, match="missing-a.json, missing-b.json"):
        _ACCEPTANCE.precheck_receipt_artifacts(receipt, job_workspace=tmp_path)


def test_model_training_rejects_handwritten_receipt_and_keeps_generated_one(tmp_path: Path) -> None:
    generated_dir = tmp_path / "OUTPUT_DIR"
    artifact = generated_dir / "step3_4_model_report.json"
    _write_json(artifact, {"metrics": {"AUC": 0.8}})
    _write_json(tmp_path / "receipt.json", _receipt("handwritten", "does-not-exist.json"))
    _write_json(generated_dir / "receipt.json", _receipt("generated", "step3_4_model_report.json"))
    (generated_dir / "receipt.generator").write_text("write_step3_receipt.py\n", encoding="utf-8")
    workflow = {
        "current_step_id": "model_training",
        "steps": [{"id": "model_training", "owner_id": "model_training_subagent"}],
    }

    receipt = _ACCEPTANCE.load_normalized_receipt(tmp_path, workflow=workflow)
    _ACCEPTANCE.precheck_receipt_artifacts(receipt, job_workspace=tmp_path)

    assert receipt["summary"] == "generated"
    assert receipt["artifacts"][0]["path"] == "OUTPUT_DIR/step3_4_model_report.json"
    assert (generated_dir / "receipt.generator").read_text(encoding="utf-8").strip() == "write_step3_receipt.py"
    assert not (tmp_path / "receipt.generator").exists()


def test_load_normalized_receipt_does_not_mutate_readonly_published_dir(tmp_path: Path) -> None:
    published = tmp_path / "published"
    published.mkdir()
    artifact = published / "report.json"
    _write_json(artifact, {"ok": True})
    original = json.dumps(_receipt("done", "report.json"), ensure_ascii=False) + "\n"
    (published / "receipt.json").write_text(original, encoding="utf-8")
    before = {path.name for path in published.iterdir()}
    published.chmod(stat.S_IREAD | stat.S_IEXEC)
    try:
        receipt = _ACCEPTANCE.load_normalized_receipt(published)
        _ACCEPTANCE.precheck_receipt_artifacts(receipt, job_workspace=published)
    finally:
        published.chmod(stat.S_IRWXU)

    assert receipt["artifacts"][0]["path"] == "report.json"
    assert (published / "receipt.json").read_text(encoding="utf-8") == original
    assert {path.name for path in published.iterdir()} == before


def test_model_training_rejects_when_no_generator_marker_exists(tmp_path: Path) -> None:
    _write_json(tmp_path / "OUTPUT_DIR" / "receipt.json", _receipt("handwritten", "a.json"))
    workflow = {"current_step_id": "model_training", "steps": []}

    with pytest.raises(ValueError, match="write_step3_receipt.py"):
        _ACCEPTANCE.load_normalized_receipt(tmp_path, workflow=workflow)


def test_step2_receipt_from_work_dir_is_also_written_at_workspace_root(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    _write_json(work / "schema_resolution.json", {"source_tables": ["t"], "output_database": "db"})
    (work / "step2_2_feature_derivation.md").write_text("# features\n", encoding="utf-8")
    _write_json(work / "step2_4_user_filter_report.json", {"n_pos": 1, "n_neg": 4})
    (work / "step2_4_wide_userfiltered.csv").write_text("usid,label\n1,1\n", encoding="utf-8")
    env = os.environ.copy()
    env.pop("RECEIPT_PATH", None)
    env.pop("WORKSPACE_ROOT", None)

    completed = subprocess.run(
        [sys.executable, str(_STEP2_RECEIPT), "--out-dir", str(work)],
        check=False,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    root_receipt = json.loads((tmp_path / "receipt.json").read_text(encoding="utf-8"))
    local_receipt = json.loads((work / "receipt.json").read_text(encoding="utf-8"))
    assert root_receipt["artifacts"][0]["path"] == "work/schema_resolution.json"
    assert local_receipt["artifacts"][0]["path"] == "schema_resolution.json"
    assert any(item["path"] == "work/step2_4_wide_userfiltered.csv" for item in root_receipt["artifacts"])
    assert "正 1 : 负 4" in root_receipt["summary"]


def test_step2_receipt_holdout_summary_uses_training_csv_labels(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    _write_json(
        work / "schema_resolution.json",
        {"source_tables": ["t"], "output_database": "db", "label": "label"},
    )
    (work / "step2_2_feature_derivation.md").write_text("# features\n", encoding="utf-8")
    # Gate report is the warehouse union口径 (train + test), which must not leak into the summary.
    _write_json(work / "step2_4_user_filter_report.json", {"n_pos": 10, "n_neg": 40})
    _write_json(
        work / "step1_sample_stats.json",
        {"test_set_stats": {"positive": 3, "negative": 7, "total": 10, "train_overlap": 0}},
    )
    (work / "step2_4_wide_userfiltered.csv").write_text(
        "usid,label\n1,1\n2,0\n3,0\n4,1\n5,0\n",
        encoding="utf-8",
    )
    (work / "step2_4_wide_test.csv").write_text("usid,label\n6,1\n7,0\n", encoding="utf-8")
    env = os.environ.copy()
    env.pop("RECEIPT_PATH", None)
    env.pop("WORKSPACE_ROOT", None)

    completed = subprocess.run(
        [sys.executable, str(_STEP2_RECEIPT), "--out-dir", str(work)],
        check=False,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    receipt = json.loads((tmp_path / "receipt.json").read_text(encoding="utf-8"))
    assert "产出 5 行 2 列宽表" in receipt["summary"]
    assert "正 2 : 负 3 = 1:2" in receipt["summary"]
    assert "正 10 : 负 40" not in receipt["summary"]
    assert "holdout 测试宽表 2 行 2 列" in receipt["summary"]


def test_step3_receipt_dual_writes_root_relative_paths_and_refuses_missing_files(tmp_path: Path) -> None:
    output_dir = tmp_path / "OUTPUT_DIR"
    output_dir.mkdir()
    names = [
        "step3_4_feature_importance.csv",
        "step3_5_rule_card.csv",
        "step3_6_score_rule.csv",
        "step3_4_lgb_model.pkl",
        "step3_4_model_report.json",
    ]
    for name in names:
        payload = '{"strategy": "A", "metrics": {"AUC": 0.91}}\n' if name.endswith(".json") else "x\n"
        (output_dir / name).write_text(payload, encoding="utf-8")
    env = os.environ.copy()
    env["OUTPUT_DIR"] = str(output_dir)
    env["RECEIPT_PATH"] = str(tmp_path / "receipt.json")
    env.pop("WORKSPACE_ROOT", None)

    completed = subprocess.run(
        [sys.executable, str(_STEP3_RECEIPT)],
        check=False,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    receipt = json.loads((tmp_path / "receipt.json").read_text(encoding="utf-8"))
    assert receipt["generator"] == "write_step3_receipt.py"
    assert receipt["artifacts"][0]["path"] == "OUTPUT_DIR/step3_4_feature_importance.csv"
    assert "AUC=0.9100" in receipt["summary"]
    assert (tmp_path / "receipt.generator").read_text(encoding="utf-8").strip() == "write_step3_receipt.py"
    nested = json.loads((output_dir / "receipt.json").read_text(encoding="utf-8"))
    assert nested["artifacts"][0]["path"] == receipt["artifacts"][0]["path"]

    (output_dir / "step3_6_score_rule.csv").unlink()
    refused = subprocess.run(
        [sys.executable, str(_STEP3_RECEIPT)],
        check=False,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert refused.returncode == 1
    assert "step3_6_score_rule.csv" in refused.stderr


def test_step4_receipt_path_follows_receipt_env_and_prefixes_output_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = importlib.util.spec_from_file_location("step4_1_receipt_path_under_test", _STEP4)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

    output_dir = tmp_path / "OUTPUT_DIR"
    receipt_path = tmp_path / "receipt.json"
    monkeypatch.delenv("RECEIPT_PATH", raising=False)

    assert module.resolve_receipt_path(output_dir) == (output_dir / "receipt.json").resolve()
    monkeypatch.setenv("RECEIPT_PATH", str(receipt_path))
    assert module.resolve_receipt_path(output_dir) == receipt_path.resolve()
    assert (
        module.receipt_relative_artifact_path(
            "sql/step4_1_final.sql",
            output_dir=output_dir,
            receipt_path=receipt_path,
        )
        == "OUTPUT_DIR/sql/step4_1_final.sql"
    )

    sibling_receipt = tmp_path / "shared" / "receipt.json"
    with pytest.raises(SystemExit, match="无法把产物路径改写为相对 receipt 父目录的路径"):
        module.receipt_relative_artifact_path(
            "sql/step4_1_final.sql",
            output_dir=output_dir,
            receipt_path=sibling_receipt,
        )

    nested_receipt = output_dir / "nested" / "receipt.json"
    with pytest.raises(SystemExit, match="无法把产物路径改写为相对 receipt 父目录的路径"):
        module.receipt_relative_artifact_path(
            "sql/step4_1_final.sql",
            output_dir=output_dir,
            receipt_path=nested_receipt,
        )
