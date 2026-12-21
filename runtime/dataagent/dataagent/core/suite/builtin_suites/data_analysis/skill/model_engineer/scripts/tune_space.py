"""Allowed training knobs and the fixed search grid the pipeline runs.

Six fixed LightGBM recipes are each scored at shallow-tree depths 4, 6 and 8.
Cross-validation uses the fast search profile (marker file in the fold workspace):
KEEP features, a capped round budget, multi-threading, and no white-box models.
The final 80/20 refit uses the full pipeline. Five-fold CV is resumable across
job restarts. Tree count is still chosen by early stopping.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pandas as pd

ALLOWED: dict[str, list[Any]] = {
    "iv_min": [0.01, 0.02, 0.05],
    "psi_max": [0.1, 0.2, 0.25],
    "num_leaves": [15, 31, 63],
    "learning_rate": [0.03, 0.05, 0.1],
    "min_data_in_leaf": [10, 20, 50],
    "lambda_l1": [0.0, 0.1, 1.0],
    "lambda_l2": [0.0, 0.1, 1.0],
    "feature_fraction": [0.7, 0.8, 0.9],
    "bagging_fraction": [0.7, 0.8, 0.9],
    "tree_max_depth": [4, 6, 8],
    "tree_min_samples_leaf": [20, 50, 100],
    "tree_top_features": [15, 30, 50],
    "scorecard_top_fraction": [0.1, 0.2, 0.3],
}

DEFAULTS: dict[str, Any] = {
    "iv_min": 0.05,
    "psi_max": 0.2,
    "num_leaves": 15,
    "learning_rate": 0.05,
    "min_data_in_leaf": 50,
    "lambda_l1": 0.0,
    "lambda_l2": 0.0,
    "feature_fraction": 0.8,
    "bagging_fraction": 0.8,
    "tree_max_depth": 6,
    "tree_min_samples_leaf": 50,
    "tree_top_features": 30,
    "scorecard_top_fraction": 0.2,
}

# Six recipes × three shallow-tree depths. One recipe is one step3_4 training;
# the three depths reuse that model during CV scoring.
N_FOLDS = 5
SEARCH_NUM_BOOST_ROUND = 400
SEARCH_EARLY_STOPPING_ROUNDS = 30
SEARCH_RECIPES: list[dict[str, float]] = [
    {"num_leaves": 15, "learning_rate": 0.05, "lambda": 0.0},
    {"num_leaves": 15, "learning_rate": 0.1, "lambda": 0.0},
    {"num_leaves": 31, "learning_rate": 0.05, "lambda": 0.1},
    {"num_leaves": 31, "learning_rate": 0.03, "lambda": 0.0},
    {"num_leaves": 63, "learning_rate": 0.03, "lambda": 0.0},
    {"num_leaves": 63, "learning_rate": 0.05, "lambda": 0.1},
]
FAST_SEARCH_MARKER = "step3_fast_search.marker"
CHECKPOINT_NAME = "checkpoint.json"
# Same bar step3_4 uses before it keeps a wider feature set. A smaller
# validation-AUC difference is not a real improvement.
AUC_TIE = 0.001
TRIALS_NAME = "step3_tune_trials.json"
ACTIVE_NAME = "step3_tune_active.json"
PROFILE_NAME = "step3_tune_profile.json"
REPORT_NAME = "step3_tune_report.json"
TRIAL_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,40}")


def fast_search_marker_path(directory: Path) -> Path:
    return Path(directory) / FAST_SEARCH_MARKER


def is_fast_search_mode(directory: Path) -> bool:
    return fast_search_marker_path(directory).is_file()


def enable_fast_search_mode(directory: Path) -> None:
    fast_search_marker_path(directory).touch()


def search_recipes() -> list[dict[str, float]]:
    return list(SEARCH_RECIPES)


def max_search_trials() -> int:
    return len(SEARCH_RECIPES) * len(ALLOWED["tree_max_depth"])


def load_active(output_dir: Path) -> dict[str, Any]:
    """Return the trial written for this run, or the conservative defaults."""
    path = Path(output_dir) / ACTIVE_NAME
    if not path.is_file():
        params = dict(DEFAULTS)
        params["trial_id"] = "default"
        return params
    return _normalize_trial(json.loads(path.read_text(encoding="utf-8")), fallback_id="active")


def load_trials(output_dir: Path) -> list[dict[str, Any]]:
    """Return the LLM's trials. A missing file means one default run."""
    path = Path(output_dir) / TRIALS_NAME
    if not path.is_file():
        params = dict(DEFAULTS)
        params["trial_id"] = "default"
        return [params]
    payload = json.loads(path.read_text(encoding="utf-8"))
    raw_trials = payload["trials"] if isinstance(payload, dict) else payload
    if not isinstance(raw_trials, list) or not raw_trials:
        raise SystemExit(f"{TRIALS_NAME} must contain a non-empty trials list")
    limit = max_search_trials()
    if len(raw_trials) > limit:
        raise SystemExit(f"{TRIALS_NAME} has {len(raw_trials)} trials; the maximum is {limit}")
    trials = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_trials, start=1):
        if not isinstance(raw, dict):
            raise SystemExit(f"trial {index} must be an object")
        trial = _normalize_trial(raw, fallback_id=f"trial_{index}")
        if trial["trial_id"] in seen:
            raise SystemExit(f"duplicate trial_id: {trial['trial_id']}")
        seen.add(trial["trial_id"])
        trials.append(trial)
    return trials


def choose_winner(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Pick the trial with the highest LightGBM validation AUC.

    A gap smaller than ``AUC_TIE`` is treated as a tie. Among those trials the
    smaller train-validation AUC gap wins, so a more memorized model is not
    kept for a difference that the measured runs showed was noise. Remaining
    ties fall through to the shallow tree AUC, then the scorecard AUC, then
    the earlier trial.
    """
    if not results:
        raise ValueError("no trial results")
    best_auc = max(_finite(item.get("lightgbm_auc")) for item in results)

    def sort_key(item: dict[str, Any]) -> tuple[float, float, float, float, int]:
        auc = _finite(item.get("lightgbm_auc"))
        within_tie = best_auc - auc <= AUC_TIE
        gap = _overfit_gap(item) if within_tie else 0.0
        return (
            best_auc if within_tie else auc,
            -gap,
            _finite(item.get("tree_auc")),
            _finite(item.get("scorecard_auc")),
            -int(item.get("order", 0)),
        )

    return max(results, key=sort_key)


def write_profile(output_dir: Path, user_id_col: str, label_col: str) -> Path:
    """Summarize the wide table so the agent can choose trials without reading every row."""
    output_dir = Path(output_dir)
    wide_path = output_dir / "step2_4_wide_userfiltered.csv"
    frame = pd.read_csv(wide_path, encoding="utf-8-sig", low_memory=False)
    if user_id_col not in frame.columns or label_col not in frame.columns:
        raise SystemExit(f"{wide_path.name} is missing {user_id_col} or {label_col}")
    features = [column for column in frame.columns if column not in {user_id_col, label_col}]
    labels = frame[label_col]
    positive = int((labels == 1).sum())
    negative = int((labels == 0).sum())
    missing_rate = frame[features].isna().mean() if features else pd.Series(dtype=float)
    profile = {
        "rows": int(len(frame)),
        "positive": positive,
        "negative": negative,
        "positive_rate": (positive / len(frame)) if len(frame) else None,
        "feature_count": len(features),
        "numeric_feature_count": int(sum(pd.api.types.is_numeric_dtype(frame[column]) for column in features)),
        "categorical_feature_count": int(sum(frame[column].dtype == object for column in features)),
        "features_missing_over_20pct": int((missing_rate > 0.2).sum()) if len(missing_rate) else 0,
        "features_missing_over_50pct": int((missing_rate > 0.5).sum()) if len(missing_rate) else 0,
        "allowed_parameters": ALLOWED,
        "defaults": DEFAULTS,
        "max_trials": max_search_trials(),
        "search_recipes": search_recipes(),
        "how_to_choose": [
            "流水线固定跑 6 组提升树（见 search_recipes），每组登记浅层树深度 4、6、8。",
            "五折 CV 使用 fast-search：仅 KEEP 特征、400 轮上限、多线程；白盒在 80/20 重训时生成。",
            "每一组做 5 折。比五次验证集 AUC 的平均；平均分相差不到 0.001 时，留训练和验证平均差距更小的一组。",
            "选完后用获胜参数在 step3_1 的 80/20 上再训练一次，写出正式模型。CV 进度可跨 job 续跑，不要手写试验文件。",
        ],
    }
    path = output_dir / PROFILE_NAME
    path.write_text(json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def write_selection(output_dir: Path) -> str:
    """Compare trial reports and write step3_tune_report.json. Returns the winner id."""
    output_dir = Path(output_dir)
    trial_root = output_dir / "tune_trials"
    if not trial_root.is_dir():
        raise SystemExit(f"missing trial directory: {trial_root}")
    results = []
    for order, trial_dir in enumerate(sorted(path for path in trial_root.iterdir() if path.is_dir())):
        lightgbm_report = _read_json(trial_dir / "step3_4_model_report.json")
        if lightgbm_report is None:
            continue
        tree_report = _read_json(trial_dir / "step3_5_model_report.json")
        scorecard_report = _read_json(trial_dir / "step3_6_model_report.json")
        active = _read_json(trial_dir / ACTIVE_NAME) or {}
        metrics = lightgbm_report.get("metrics") or {}
        result = {
            "order": order,
            "trial_id": str(active.get("trial_id") or trial_dir.name),
            "directory": trial_dir.name,
            "params": active,
            "lightgbm_auc": metrics.get("AUC"),
            "train_auc": metrics.get("train_AUC"),
            "tree_auc": None if tree_report is None else tree_report.get("valid_auc"),
            "scorecard_auc": None if scorecard_report is None else scorecard_report.get("valid_auc"),
        }
        gap = _overfit_gap(result)
        result["auc_gap"] = None if math.isinf(gap) else gap
        results.append(result)
    if not results:
        raise SystemExit("no trial wrote step3_4_model_report.json, so AUC cannot be compared")
    winner = choose_winner(results)
    report = {
        "selection_metric": (
            "lightgbm validation AUC; gaps within 0.001 use the smaller "
            "train-validation AUC gap, then shallow-tree AUC, then scorecard AUC"
        ),
        "winner": winner["trial_id"],
        "trials": results,
    }
    (output_dir / REPORT_NAME).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(winner["directory"])


def _normalize_trial(raw: dict[str, Any], fallback_id: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise SystemExit("a trial must be a JSON object")
    trial_id = str(raw.get("trial_id") or fallback_id)
    if TRIAL_ID_PATTERN.fullmatch(trial_id) is None:
        raise SystemExit(f"illegal trial_id: {trial_id}")
    params = dict(DEFAULTS)
    for key, allowed in ALLOWED.items():
        if key not in raw or raw[key] is None:
            continue
        params[key] = _coerce(key, raw[key], allowed)
    params["trial_id"] = trial_id
    return params


def _coerce(key: str, value: Any, allowed: list[Any]) -> Any:
    for candidate in allowed:
        if isinstance(candidate, int) and not isinstance(candidate, bool):
            try:
                observed = int(value)
            except (TypeError, ValueError):
                continue
            if isinstance(value, float) and not float(value).is_integer():
                continue
            if observed == candidate:
                return candidate
        else:
            try:
                observed = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(observed) and abs(observed - float(candidate)) <= 1e-9:
                return float(candidate)
    raise SystemExit(f"{key}={value!r} is outside the allowed values {allowed}")


def _overfit_gap(item: dict[str, Any]) -> float:
    """Return train AUC minus validation AUC. Missing scores sort last."""
    try:
        gap = float(item.get("train_auc")) - float(item.get("lightgbm_auc"))
    except (TypeError, ValueError):
        return math.inf
    if not math.isfinite(gap):
        return math.inf
    return gap


def _finite(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return -1.0
    if not math.isfinite(number):
        return -1.0
    return number


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise SystemExit(f"{path.name} must contain one JSON object")
    return payload


def build_search_grid() -> list[dict[str, Any]]:
    """Return the configured LightGBM recipes, each at shallow-tree depths 4, 6 and 8."""
    trials = []
    for recipe in search_recipes():
        leaves = int(recipe["num_leaves"])
        learning_rate = float(recipe["learning_rate"])
        penalty = float(recipe["lambda"])
        for depth in ALLOWED["tree_max_depth"]:
            trial_id = f"L{leaves}_lr{_token(learning_rate)}_d{depth}_r{_token(penalty)}"
            trials.append(
                _normalize_trial(
                    {
                        "trial_id": trial_id,
                        "num_leaves": leaves,
                        "learning_rate": learning_rate,
                        "tree_max_depth": depth,
                        "lambda_l1": penalty,
                        "lambda_l2": penalty,
                    },
                    fallback_id=trial_id,
                )
            )
    expected = max_search_trials()
    if len(trials) != expected:
        raise RuntimeError(f"search grid has {len(trials)} trials, expected {expected}")
    return trials


def write_search_grid(output_dir: Path) -> list[dict[str, Any]]:
    """Write the fixed trial file and return it."""
    trials = build_search_grid()
    payload = {"trials": trials}
    (Path(output_dir) / TRIALS_NAME).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return trials


def assign_folds(frame: pd.DataFrame, label_col: str, n_folds: int = N_FOLDS, seed: int = 42) -> pd.Series:
    """Give every person a fold. Positives and negatives are shuffled separately."""
    labels = frame[label_col]
    if not labels.isin([0, 1]).all():
        raise SystemExit(f"{label_col} must be 0 or 1 before {n_folds}-fold cross-validation")
    folds = pd.Series(-1, index=frame.index, dtype=int)
    for class_value in (0, 1):
        positions = list(frame.index[labels == class_value])
        random.Random(seed + class_value).shuffle(positions)
        for offset, row_index in enumerate(positions):
            folds.at[row_index] = offset % n_folds
    for fold_id in range(n_folds):
        held = labels[folds == fold_id]
        trained = labels[folds != fold_id]
        if not _has_both_classes(held) or not _has_both_classes(trained):
            raise SystemExit(
                f"fold {fold_id} is missing a class; {n_folds}-fold needs at least "
                f"{n_folds} positives and {n_folds} negatives"
            )
    return folds


def cross_validate(
    output_dir: Path,
    user_id_col: str,
    label_col: str,
    run_step: Callable[[str, Path], None] | None = None,
    script_dir: Path | None = None,
    python_bin: str | None = None,
) -> str:
    """Score the search grid on stratified folds, then record the winner for the official refit.

    LightGBM does not read shallow-tree depth, so each fold trains one boosting model per
    recipe and reuses its scores for the three depth trial ids. CV uses the fast search
    training profile (KEEP features only, capped rounds, multi-threaded). Completed folds
    are checkpointed under ``tune_cv/`` so a restarted job can skip them.
    """
    output_dir = Path(output_dir)
    if run_step is None:
        if script_dir is None or not python_bin:
            raise SystemExit("cross-validate requires the operator directory and PYTHON_BIN")
        run_step = _default_run_step(Path(script_dir), python_bin)
    wide_path = output_dir / "step2_4_wide_userfiltered.csv"
    frame = pd.read_csv(wide_path, encoding="utf-8-sig", low_memory=False)
    if user_id_col not in frame.columns or label_col not in frame.columns:
        raise SystemExit(f"{wide_path.name} is missing {user_id_col} or {label_col}")
    folds = assign_folds(frame, label_col)
    grid = write_search_grid(output_dir)
    grouped: dict[tuple, list[dict[str, Any]]] = {}
    for trial in grid:
        grouped.setdefault(_lightgbm_key(trial), []).append(trial)
    fold_scores: dict[str, list[dict[str, Any]]] = {trial["trial_id"]: [] for trial in grid}
    cv_root = output_dir / "tune_cv"
    cv_root.mkdir(parents=True, exist_ok=True)
    fingerprint = _cv_fingerprint(output_dir, grid)
    checkpoint = _load_cv_checkpoint(cv_root, fingerprint)
    completed_folds: set[int] = set()
    if checkpoint:
        for trial_id, scores in checkpoint.get("fold_scores", {}).items():
            if trial_id in fold_scores and isinstance(scores, list):
                fold_scores[trial_id] = list(scores)
        completed_folds = {int(item) for item in checkpoint.get("completed_folds", [])}
        print(
            f"Resuming CV: {len(completed_folds)}/{N_FOLDS} folds already finished",
            file=sys.stderr,
        )
    search_profile = {
        "mode": "fast_search",
        "marker": FAST_SEARCH_MARKER,
        "num_boost_round": SEARCH_NUM_BOOST_ROUND,
        "early_stopping_rounds": SEARCH_EARLY_STOPPING_ROUNDS,
        "features": "KEEP_only",
    }
    for fold_id in range(N_FOLDS):
        if fold_id in completed_folds:
            for trial in grid:
                if len(fold_scores[trial["trial_id"]]) <= fold_id:
                    raise SystemExit(
                        f"checkpoint missing scores for fold {fold_id} on {trial['trial_id']}"
                    )
            continue
        fold_dir = cv_root / f"fold_{fold_id}"
        _write_fold_tables(frame, folds, fold_id, fold_dir)
        for operator in ("step3_2_univariate_screening.py", "step3_3_feature_filter.py"):
            run_step(operator, fold_dir)
        enable_fast_search_mode(fold_dir)
        for group_index, group in enumerate(grouped.values(), start=1):
            print(
                f"Fold {fold_id + 1}/{N_FOLDS} training {group_index}/{len(grouped)} "
                f"{group[0]['trial_id']}",
                file=sys.stderr,
            )
            _write_active(fold_dir, group[0])
            run_step("step3_4_train_model.py", fold_dir)
            trained = _lightgbm_scores(fold_dir)
            for trial in group:
                fold_scores[trial["trial_id"]].append(
                    {
                        "lightgbm_auc": trained["lightgbm_auc"],
                        "train_auc": trained["train_auc"],
                        "tree_auc": None,
                        "scorecard_auc": None,
                    }
                )
        completed_folds.add(fold_id)
        _save_cv_checkpoint(cv_root, fingerprint, fold_scores, sorted(completed_folds))
        shutil.rmtree(fold_dir, ignore_errors=True)
    shutil.rmtree(cv_root, ignore_errors=True)
    results = []
    for order, trial in enumerate(grid):
        scores = fold_scores[trial["trial_id"]]
        if len(scores) != N_FOLDS:
            raise SystemExit(f"{trial['trial_id']} produced {len(scores)} fold scores, expected {N_FOLDS}")
        result = {
            "order": order,
            "trial_id": trial["trial_id"],
            "params": trial,
            "lightgbm_auc": _mean(item["lightgbm_auc"] for item in scores),
            "train_auc": _mean(item["train_auc"] for item in scores),
            "tree_auc": _mean_optional(item.get("tree_auc") for item in scores),
            "scorecard_auc": _mean_optional(item.get("scorecard_auc") for item in scores),
            "folds": scores,
        }
        gap = _overfit_gap(result)
        result["auc_gap"] = None if math.isinf(gap) else gap
        results.append(result)
    winner = choose_winner(results)
    report = {
        "selection_metric": (
            "mean LightGBM validation AUC over 5 stratified folds (search profile: KEEP-only, "
            f"max {SEARCH_NUM_BOOST_ROUND} rounds); means within 0.001 use the smaller mean "
            "train-validation gap, then trial order (depth tie-break on final refit only)"
        ),
        "n_folds": N_FOLDS,
        "grid_size": len(grid),
        "search_recipe_count": len(SEARCH_RECIPES),
        "search_profile": search_profile,
        "winner": winner["trial_id"],
        "note": (
            "五折平均用来选参数。正式的 step3_4 到 step3_6 是用获胜参数在 step3_1 的 80/20 上重新训练的。"
            "这 20% 的人也参加过五折，所以那份 AUC 不是一份全新的考试。"
        ),
        "trials": results,
    }
    (output_dir / REPORT_NAME).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_active(output_dir, winner["params"])
    (output_dir / "step3_tune_winner.txt").write_text(str(winner["trial_id"]) + "\n", encoding="utf-8")
    return str(winner["trial_id"])


def _token(value: float) -> str:
    return f"{value:g}".replace(".", "p")


def _lightgbm_key(trial: dict[str, Any]) -> tuple:
    return (trial["num_leaves"], trial["learning_rate"], trial["lambda_l1"], trial["lambda_l2"])


def _has_both_classes(labels: pd.Series) -> bool:
    found = {float(value) for value in labels.dropna().unique()}
    return {0.0, 1.0} <= found


def _write_active(directory: Path, trial: dict[str, Any]) -> None:
    (directory / ACTIVE_NAME).write_text(json.dumps(trial, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_fold_tables(frame: pd.DataFrame, folds: pd.Series, fold_id: int, directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    frame.loc[folds != fold_id].to_csv(directory / "step3_1_wide_table_train.csv", index=False, encoding="utf-8-sig")
    frame.loc[folds == fold_id].to_csv(directory / "step3_1_wide_table_valid.csv", index=False, encoding="utf-8-sig")


def _cv_fingerprint(output_dir: Path, grid: list[dict[str, Any]]) -> str:
    wide_path = output_dir / "step2_4_wide_userfiltered.csv"
    stat = wide_path.stat()
    payload = {
        "trials": [trial["trial_id"] for trial in grid],
        "recipe_count": len(SEARCH_RECIPES),
        "n_folds": N_FOLDS,
        "search_boost": SEARCH_NUM_BOOST_ROUND,
        "wide_size": stat.st_size,
        "wide_mtime_ns": stat.st_mtime_ns,
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
    return digest[:32]


def _checkpoint_path(cv_root: Path) -> Path:
    return cv_root / CHECKPOINT_NAME


def _load_cv_checkpoint(cv_root: Path, fingerprint: str) -> dict[str, Any] | None:
    path = _checkpoint_path(cv_root)
    if not path.is_file():
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or payload.get("fingerprint") != fingerprint:
        return None
    return payload


def _save_cv_checkpoint(
    cv_root: Path,
    fingerprint: str,
    fold_scores: dict[str, list[dict[str, Any]]],
    completed_folds: list[int],
) -> None:
    payload = {
        "fingerprint": fingerprint,
        "completed_folds": completed_folds,
        "fold_scores": fold_scores,
    }
    _checkpoint_path(cv_root).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _mean_optional(values: Any) -> float | None:
    numbers = []
    for value in values:
        if value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number):
            numbers.append(number)
    if not numbers:
        return None
    return sum(numbers) / len(numbers)


def _default_run_step(script_dir: Path, python_bin: str) -> Callable[[str, Path], None]:
    def run_step(operator: str, output_dir: Path) -> None:
        env = os.environ.copy()
        env["OUTPUT_DIR"] = str(output_dir)
        completed = subprocess.run(
            [python_bin, str(script_dir / operator)],
            cwd=str(script_dir),
            env=env,
            check=False,
        )
        if completed.returncode != 0:
            raise SystemExit(f"{operator} exited with status {completed.returncode}")

    return run_step


def _lightgbm_scores(directory: Path) -> dict[str, float]:
    report = _read_json(directory / "step3_4_model_report.json")
    if report is None:
        raise SystemExit(f"{directory.name} did not write step3_4_model_report.json")
    metrics = report.get("metrics") or {}
    return {
        "lightgbm_auc": _report_number(metrics.get("AUC"), "AUC"),
        "train_auc": _report_number(metrics.get("train_AUC"), "train_AUC"),
    }


def _report_auc(path: Path, key: str) -> float:
    report = _read_json(path)
    if report is None:
        raise SystemExit(f"missing {path.name}")
    return _report_number(report.get(key), key)


def _report_number(value: Any, key: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise SystemExit(f"missing numeric {key}") from exc
    if not math.isfinite(number):
        raise SystemExit(f"{key} is not finite")
    return number


def _mean(values: Any) -> float:
    numbers = [float(value) for value in values]
    if not numbers:
        raise SystemExit("cannot average an empty fold list")
    return sum(numbers) / len(numbers)


def write_receipt(output_dir: Path, summary: str | None = None) -> Path:
    """Write receipt.json for the finalized step3 artifacts."""
    required = (
        "step3_4_feature_importance.csv",
        "step3_5_rule_card.csv",
        "step3_6_score_rule.csv",
        "step3_4_lgb_model.pkl",
        "step3_4_model_report.json",
    )
    output_dir = Path(output_dir)
    missing = [name for name in required if not (output_dir / name).is_file()]
    if missing:
        raise SystemExit(f"cannot write receipt; missing: {', '.join(missing)}")
    report = _read_json(output_dir / "step3_4_model_report.json") or {}
    metrics = report.get("metrics") or {}
    auc = metrics.get("AUC")
    trial = report.get("tune_trial")
    auto = (
        "step3 模型训练完成"
        f"{f'; trial={trial}' if trial else ''}"
        f"{f'; valid AUC={float(auc):.4f}' if auc is not None else ''}"
    )
    text = (summary or auto).strip()
    artifacts = [{"path": name, "kind": "file"} for name in required]
    tune_report = output_dir / REPORT_NAME
    if tune_report.is_file():
        artifacts.append({"path": tune_report.name, "kind": "file"})
    payload = {"summary": text, "artifacts": artifacts}
    path = output_dir / "receipt.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def main() -> None:
    output_dir = Path(os.environ.get("OUTPUT_DIR", "")).resolve()
    if not os.environ.get("OUTPUT_DIR"):
        raise SystemExit("OUTPUT_DIR is required")
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "profile":
        user_id = os.environ.get("USER_ID_COL", "").strip()
        label = os.environ.get("LABEL_COL", "").strip()
        if not user_id or not label:
            raise SystemExit("USER_ID_COL and LABEL_COL are required")
        path = write_profile(output_dir, user_id, label)
        print(f"Wrote {path}")
        return
    if command == "trial-ids":
        for trial in load_trials(output_dir):
            print(trial["trial_id"])
        return
    if command == "materialize":
        trial_id = sys.argv[2]
        destination = Path(sys.argv[3])
        matched = [trial for trial in load_trials(output_dir) if trial["trial_id"] == trial_id]
        if not matched:
            raise SystemExit(f"unknown trial_id: {trial_id}")
        destination.mkdir(parents=True, exist_ok=True)
        (destination / ACTIVE_NAME).write_text(
            json.dumps(matched[0], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return
    if command == "select":
        print(write_selection(output_dir))
        return
    if command == "receipt":
        summary = sys.argv[2] if len(sys.argv) > 2 else None
        path = write_receipt(output_dir, summary=summary)
        print(f"Wrote {path}")
        return
    if command == "cross-validate":
        if len(sys.argv) != 4:
            raise SystemExit("usage: tune_space.py cross-validate SCRIPT_DIR PYTHON_BIN")
        user_id = os.environ.get("USER_ID_COL", "").strip()
        label = os.environ.get("LABEL_COL", "").strip()
        if not user_id or not label:
            raise SystemExit("USER_ID_COL and LABEL_COL are required")
        winner = cross_validate(
            output_dir,
            user_id,
            label,
            script_dir=Path(sys.argv[2]),
            python_bin=sys.argv[3],
        )
        print(winner)
        return
    raise SystemExit(
        "usage: tune_space.py profile|trial-ids|materialize TRIAL_ID DEST|select|receipt "
        "[SUMMARY]|cross-validate SCRIPT_DIR PYTHON_BIN"
    )


if __name__ == "__main__":
    main()
