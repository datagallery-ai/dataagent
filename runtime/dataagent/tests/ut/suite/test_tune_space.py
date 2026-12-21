"""Trial files stay inside the published ranges, and near-tied AUC keeps the smaller gap."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pandas as pd

_SCRIPT_PATH = (
    Path(__file__).resolve().parents[3]
    / "dataagent"
    / "core"
    / "suite"
    / "builtin_suites"
    / "data_analysis"
    / "skill"
    / "model_engineer"
    / "scripts"
    / "tune_space.py"
)


def _load_tune_space():
    spec = importlib.util.spec_from_file_location("tune_space_under_test", _SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_missing_trial_file_uses_the_conservative_defaults(tmp_path: Path) -> None:
    tune = _load_tune_space()
    trials = tune.load_trials(tmp_path)
    assert len(trials) == 1
    assert trials[0]["trial_id"] == "default"
    assert trials[0]["num_leaves"] == 15
    assert trials[0]["min_data_in_leaf"] == 50
    assert trials[0]["tree_max_depth"] == 6
    assert trials[0]["iv_min"] == 0.05
    assert trials[0]["learning_rate"] == 0.05


def test_partial_trial_fills_defaults_and_rejects_values_outside_the_range(tmp_path: Path) -> None:
    tune = _load_tune_space()
    (tmp_path / "step3_tune_trials.json").write_text(
        json.dumps({"trials": [{"trial_id": "fewer_leaves", "num_leaves": 15, "learning_rate": 0.10}]}),
        encoding="utf-8",
    )
    trials = tune.load_trials(tmp_path)
    assert trials[0]["num_leaves"] == 15
    assert trials[0]["learning_rate"] == 0.1
    assert trials[0]["tree_top_features"] == 30

    (tmp_path / "step3_tune_trials.json").write_text(
        json.dumps({"trials": [{"trial_id": "bad", "num_leaves": 32}]}),
        encoding="utf-8",
    )
    try:
        tune.load_trials(tmp_path)
    except SystemExit as exc:
        assert "num_leaves" in str(exc)
    else:
        raise AssertionError("an off-grid leaf count should be rejected")


def test_more_than_the_search_grid_is_rejected(tmp_path: Path) -> None:
    tune = _load_tune_space()
    limit = tune.max_search_trials()
    payload = {"trials": [{"trial_id": f"t{index}"} for index in range(limit + 1)]}
    (tmp_path / "step3_tune_trials.json").write_text(json.dumps(payload), encoding="utf-8")
    try:
        tune.load_trials(tmp_path)
    except SystemExit as exc:
        assert str(limit) in str(exc)
    else:
        raise AssertionError(f"{limit + 1} trials should be rejected")


def test_highest_lightgbm_auc_wins_and_ties_use_the_shallow_tree(tmp_path: Path) -> None:
    tune = _load_tune_space()
    winner = tune.choose_winner(
        [
            {"trial_id": "a", "order": 0, "lightgbm_auc": 0.71, "tree_auc": 0.70, "scorecard_auc": 0.60},
            {"trial_id": "b", "order": 1, "lightgbm_auc": 0.80, "tree_auc": 0.65, "scorecard_auc": 0.90},
            {"trial_id": "c", "order": 2, "lightgbm_auc": 0.80, "tree_auc": 0.66, "scorecard_auc": 0.50},
        ]
    )
    assert winner["trial_id"] == "c"

    root = tmp_path / "tune_trials"
    for name, lightgbm_auc, tree_auc in (("first", 0.7, 0.6), ("second", 0.9, 0.5)):
        trial = root / name
        trial.mkdir(parents=True)
        (trial / "step3_tune_active.json").write_text(
            json.dumps({"trial_id": name}),
            encoding="utf-8",
        )
        (trial / "step3_4_model_report.json").write_text(
            json.dumps({"metrics": {"AUC": lightgbm_auc}}),
            encoding="utf-8",
        )
        (trial / "step3_5_model_report.json").write_text(
            json.dumps({"valid_auc": tree_auc}),
            encoding="utf-8",
        )
    assert tune.write_selection(tmp_path) == "second"
    report = json.loads((tmp_path / "step3_tune_report.json").read_text(encoding="utf-8"))
    assert report["winner"] == "second"


def test_near_tie_keeps_the_smaller_train_validation_gap() -> None:
    tune = _load_tune_space()
    winner = tune.choose_winner(
        [
            {
                "trial_id": "baseline",
                "order": 0,
                "lightgbm_auc": 0.95748,
                "train_auc": 0.9850,
                "tree_auc": 0.93,
                "scorecard_auc": 0.92,
            },
            {
                "trial_id": "conservative",
                "order": 1,
                "lightgbm_auc": 0.95707,
                "train_auc": 0.9703,
                "tree_auc": 0.92,
                "scorecard_auc": 0.91,
            },
            {
                "trial_id": "deeper",
                "order": 2,
                "lightgbm_auc": 0.95710,
                "train_auc": 0.9978,
                "tree_auc": 0.94,
                "scorecard_auc": 0.93,
            },
        ]
    )
    assert winner["trial_id"] == "conservative"

    clearly_better = tune.choose_winner(
        [
            {
                "trial_id": "conservative",
                "order": 0,
                "lightgbm_auc": 0.90,
                "train_auc": 0.91,
                "tree_auc": 0.80,
                "scorecard_auc": 0.80,
            },
            {
                "trial_id": "stronger",
                "order": 1,
                "lightgbm_auc": 0.92,
                "train_auc": 0.99,
                "tree_auc": 0.70,
                "scorecard_auc": 0.70,
            },
        ]
    )
    assert clearly_better["trial_id"] == "stronger"


def test_profile_counts_rows_and_publishes_the_allowed_ranges(tmp_path: Path) -> None:
    tune = _load_tune_space()
    pd.DataFrame(
        {
            "user_id": ["a", "b", "c", "d"],
            "label": [1, 0, 0, 0],
            "pay": [1.0, None, 3.0, 4.0],
            "city": ["north", "south", None, "north"],
        }
    ).to_csv(tmp_path / "step2_4_wide_userfiltered.csv", index=False)
    tune.write_profile(tmp_path, "user_id", "label")
    profile = json.loads((tmp_path / "step3_tune_profile.json").read_text(encoding="utf-8"))
    assert profile["rows"] == 4
    assert profile["positive"] == 1
    assert profile["feature_count"] == 2
    assert profile["allowed_parameters"]["num_leaves"] == [15, 31, 63]
    assert profile["allowed_parameters"]["tree_max_depth"] == [4, 6, 8]
    assert profile["defaults"]["num_leaves"] == 15
    assert profile["defaults"]["min_data_in_leaf"] == 50
    assert profile["defaults"]["iv_min"] == 0.05
    assert profile["max_trials"] == 18
    assert len(profile["search_recipes"]) == 6


def test_search_grid_default_six_recipes_at_three_depths() -> None:
    tune = _load_tune_space()
    trials = tune.build_search_grid()
    assert len(trials) == 18
    assert len({trial["trial_id"] for trial in trials}) == 18
    recipes = {
        (trial["num_leaves"], trial["learning_rate"], trial["lambda_l1"], trial["lambda_l2"])
        for trial in trials
    }
    assert recipes == {
        (15, 0.05, 0.0, 0.0),
        (15, 0.1, 0.0, 0.0),
        (31, 0.05, 0.1, 0.1),
        (31, 0.03, 0.0, 0.0),
        (63, 0.03, 0.0, 0.0),
        (63, 0.05, 0.1, 0.1),
    }
    assert {trial["tree_max_depth"] for trial in trials} == {4, 6, 8}
    assert {trial["min_data_in_leaf"] for trial in trials} == {50}
    assert {trial["iv_min"] for trial in trials} == {0.05}


def test_folds_keep_both_classes_and_cover_every_person() -> None:
    tune = _load_tune_space()
    frame = pd.DataFrame({"label": [1] * 5 + [0] * 20})
    folds = tune.assign_folds(frame, "label")
    assert set(folds) == {0, 1, 2, 3, 4}
    assert len(folds) == len(frame)
    for fold_id in range(5):
        held = frame.loc[folds == fold_id, "label"]
        trained = frame.loc[folds != fold_id, "label"]
        assert set(held) == {0, 1}
        assert set(trained) == {0, 1}

    too_small = pd.DataFrame({"label": [1] * 3 + [0] * 10})
    try:
        tune.assign_folds(too_small, "label")
    except SystemExit as exc:
        assert "fold" in str(exc)
    else:
        raise AssertionError("three positives cannot fill five folds")


def test_cross_validate_averages_folds_and_prefers_the_smaller_gap(tmp_path: Path) -> None:
    tune = _load_tune_space()
    pd.DataFrame(
        {
            "user_id": [f"u{index}" for index in range(25)],
            "label": [1] * 5 + [0] * 20,
            "pay": list(range(25)),
        }
    ).to_csv(tmp_path / "step2_4_wide_userfiltered.csv", index=False)
    calls: list[str] = []

    def run_step(operator: str, output_dir: Path) -> None:
        calls.append(operator)
        if operator != "step3_4_train_model.py" and not operator.startswith("step3_5") and not operator.startswith("step3_6"):
            return
        active = json.loads((output_dir / "step3_tune_active.json").read_text(encoding="utf-8"))
        fold_id = int(output_dir.name.split("_")[1])
        if operator == "step3_4_train_model.py":
            winner_recipe = (
                active["num_leaves"] == 31
                and active["learning_rate"] == 0.05
                and active["lambda_l1"] == 0.1
            )
            base = 0.8992 if winner_recipe else 0.90
            auc = base + fold_id * 0.00001
            gap = 0.01 if winner_recipe else 0.04
            (output_dir / "step3_4_model_report.json").write_text(
                json.dumps({"metrics": {"AUC": auc, "train_AUC": auc + gap}}),
                encoding="utf-8",
            )
            return
        if operator.startswith("step3_5"):
            (output_dir / "step3_5_model_report.json").write_text(
                json.dumps({"valid_auc": 0.70 + active["tree_max_depth"] / 100}),
                encoding="utf-8",
            )
            return
        (output_dir / "step3_6_model_report.json").write_text(
            json.dumps({"valid_auc": 0.60}),
            encoding="utf-8",
        )

    winner = tune.cross_validate(tmp_path, "user_id", "label", run_step=run_step)
    # LightGBM 不读浅层树深度：同配方三个 depth 共用一次训练分数，CV 按 trial 顺序留最浅的 d4。
    assert winner == "L31_lr0p05_d4_r0p1"
    assert calls.count("step3_4_train_model.py") == 5 * 6
    assert calls.count("step3_5_white_box_model.py") == 0
    assert calls.count("step3_6_white_box_scorecard_model.py") == 0
    assert not (tmp_path / "tune_cv").exists()
    report = json.loads((tmp_path / "step3_tune_report.json").read_text(encoding="utf-8"))
    assert report["winner"] == winner
    assert report["grid_size"] == 18
    assert report["n_folds"] == 5
    chosen = next(item for item in report["trials"] if item["trial_id"] == winner)
    assert abs(chosen["lightgbm_auc"] - (0.8992 + 0.00002)) < 1e-12
    assert abs(chosen["auc_gap"] - 0.01) < 1e-12
    assert len(chosen["folds"]) == 5
    active = json.loads((tmp_path / "step3_tune_active.json").read_text(encoding="utf-8"))
    assert active["trial_id"] == winner
    assert active["num_leaves"] == 31
    assert active["tree_max_depth"] == 4
    assert active["learning_rate"] == 0.05
    assert active["lambda_l1"] == 0.1
    assert active["lambda_l2"] == 0.1
