"""Offline retained-run validation includes a single workflow manifest snapshot."""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml


@pytest.fixture
def evaluation(tmp_path, monkeypatch):
    folder = Path(__file__).parent / "e2e/bird"
    monkeypatch.syspath_prepend(str(folder))
    spec = importlib.util.spec_from_file_location("bird_run_eval", folder / "run_eval.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({"plugins": {"paths": ["plugins/bird"]}}))
    manifest = tmp_path / "plugins/bird/.plugin.yaml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        yaml.safe_dump(
            {
                "id": "bird",
                "params": {
                    "database": {},
                    "repair_attempts": 1,
                    "checkers": ["syntax"],
                },
            }
        )
    )
    dataset = tmp_path / "dataset.json"
    dataset.write_text(
        json.dumps([{"question_id": 0, "db_id": "db", "question": "q", "SQL": "SELECT 1"}])
    )
    mapping = tmp_path / "mapping.json"
    mapping.write_text('{"db": "warehouse"}')
    args = SimpleNamespace(
        config=config,
        dataset=dataset,
        database_map=mapping,
        retained_root=None,
        databases=tmp_path / "db",
    )
    return module, args, manifest


@pytest.mark.parametrize(
    "parameter, value", [("repair_attempts", 2), ("checkers", ["syntax", "semantic"])]
)
def test_retained_results_reject_changed_plugin_parameters(evaluation, tmp_path, parameter, value):
    module, args, manifest = evaluation
    _, _, signatures = module.load_evaluation_inputs(args)
    args.retained_root = tmp_path / "previous"
    args.retained_root.mkdir()
    (args.retained_root / "manifest.json").write_text(json.dumps(signatures))
    assert module.load_evaluation_inputs(args)[2] == signatures
    updated = yaml.safe_load(manifest.read_text())
    updated["params"][parameter] = value
    manifest.write_text(yaml.safe_dump(updated))
    with pytest.raises(ValueError, match="configuration differ"):
        module.load_evaluation_inputs(args)


def test_every_case_uses_snapshot_and_keeps_case_overrides_isolated(
    evaluation, tmp_path, monkeypatch
):
    module, args, manifest = evaluation
    template, snapshot, _ = module.load_evaluation_inputs(args)
    from examples import copy_plugin

    monkeypatch.setattr(copy_plugin, "copy_plugin", lambda *args: None)
    manifest.write_text("invalid: [")  # No case is allowed to reread this file.
    results = []
    for index in (1, 2):
        directory = tmp_path / f"case-{index}"
        config = module.config_for(
            template, snapshot, args, {"db_id": "db"}, directory, {"db": "warehouse"}
        )
        selected = Path(config["plugins"]["paths"][0])
        results.append(yaml.safe_load((selected / ".plugin.yaml").read_text())["params"])
    assert all(result["repair_attempts"] == 1 for result in results)
    assert all(len(result["run_hooks"]["before_run"]) == 1 for result in results)
    assert results[0]["run_hooks"] != results[1]["run_hooks"]
    assert snapshot["params"]["database"] == {}
    assert "run_hooks" not in snapshot["params"]
