#!/usr/bin/env python3
"""Score the step1 holdout cohort once the final model is frozen.

Reads optional ``step2_4_wide_test.csv`` (same columns as training wide table, test
users only). Uses ``step3_4_preprocess.json`` for features and encoders fit on
train+valid during the final refit. Does not participate in tuning or feature
screening.
"""

from __future__ import annotations

import json
import os
import pickle
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sklearn.metrics import roc_auc_score, roc_curve

from object_encoding import encode_object_series

try:
    from tune_space import is_fast_search_mode
except ImportError:
    def is_fast_search_mode(_directory: Path) -> bool:
        return False

HOLDOUT_CSV = "step2_4_wide_test.csv"
PREPROCESS = "step3_4_preprocess.json"
MODEL_PKL = "step3_4_lgb_model.pkl"
REPORT = "step3_holdout_report.json"
PREDICTIONS = "step3_holdout_predictions.csv"


def _require_schema_cols() -> tuple[str, str]:
    user_id_col = os.environ.get("USER_ID_COL", "").strip()
    label_col = os.environ.get("LABEL_COL", "").strip()
    if not user_id_col or not label_col:
        raise SystemExit("USER_ID_COL and LABEL_COL are required")
    return user_id_col, label_col


def _ks(y_true: np.ndarray, y_score: np.ndarray) -> float:
    fpr, tpr, _ = roc_curve(y_true, y_score)
    return float(np.max(np.abs(tpr - fpr)))


def _precision_at_k(y_true: np.ndarray, y_score: np.ndarray, k_pct: float) -> float:
    order = np.argsort(-y_score)
    k = max(1, int(len(y_true) * k_pct))
    return float(y_true[order[:k]].mean())


def main() -> int:
    if is_fast_search_mode(Path(os.environ.get("OUTPUT_DIR", "."))):
        print("fast-search 目录跳过 holdout 评估", file=sys.stderr)
        return 0

    output_dir = Path(os.environ.get("OUTPUT_DIR", ".")).resolve()
    holdout_path = output_dir / HOLDOUT_CSV
    if not holdout_path.is_file() or holdout_path.stat().st_size == 0:
        print(f"未找到 {HOLDOUT_CSV}，跳过 step1 测试集离线评估", file=sys.stderr)
        return 0

    preprocess_path = output_dir / PREPROCESS
    model_path = output_dir / MODEL_PKL
    if not preprocess_path.is_file() or not model_path.is_file():
        raise SystemExit(f"final refit 未完成：需要 {PREPROCESS} 与 {MODEL_PKL}")

    user_id_col, label_col = _require_schema_cols()
    preprocess = json.loads(preprocess_path.read_text(encoding="utf-8"))
    final_features: list[str] = list(preprocess["final_features"])
    object_encoders: dict[str, list[str]] = preprocess.get("object_encoders") or {}
    missing_fill = float(preprocess.get("missing_fill", -999))

    train_path = output_dir / "step3_1_wide_table_train.csv"
    valid_path = output_dir / "step3_1_wide_table_valid.csv"
    if train_path.is_file() and valid_path.is_file():
        train_ids = set(pd.read_csv(train_path, usecols=[user_id_col])[user_id_col])
        valid_ids = set(pd.read_csv(valid_path, usecols=[user_id_col])[user_id_col])
        modeling_ids = train_ids | valid_ids
    else:
        modeling_ids = set()

    header = pd.read_csv(holdout_path, encoding="utf-8-sig", nrows=0).columns
    object_dtypes = {column: str for column in object_encoders if column in header}
    frame = pd.read_csv(
        holdout_path,
        encoding="utf-8-sig",
        low_memory=False,
        dtype=object_dtypes or None,
    )
    if user_id_col not in frame.columns or label_col not in frame.columns:
        raise SystemExit(f"{HOLDOUT_CSV} 缺少 {user_id_col} 或 {label_col}")
    if modeling_ids:
        overlap = modeling_ids & set(frame[user_id_col])
        if overlap:
            raise SystemExit(
                f"{HOLDOUT_CSV} 与 step3_1 训练/验证用户重叠 {len(overlap)} 人，holdout 无效"
            )

    labels = frame[label_col]
    if not labels.isin([0, 1]).all():
        raise SystemExit(f"{label_col} 必须为 0/1")

    missing_features = [name for name in final_features if name not in frame.columns]
    if missing_features:
        raise SystemExit(f"{HOLDOUT_CSV} 缺少模型特征列: {missing_features[:5]}")

    matrix = frame[final_features].copy()
    for column, classes in object_encoders.items():
        if column in matrix.columns:
            matrix[column] = encode_object_series(matrix[column], classes)
    matrix = matrix.astype(float).fillna(missing_fill)

    with model_path.open("rb") as handle:
        model = pickle.load(handle)
    scores = model.predict(matrix[final_features])
    y_true = labels.to_numpy(dtype=float)
    auc = float(roc_auc_score(y_true, scores))
    ks = _ks(y_true, scores)
    prec_10 = _precision_at_k(y_true, scores, 0.1)
    prec_20 = _precision_at_k(y_true, scores, 0.2)

    valid_report_path = output_dir / "step3_4_model_report.json"
    valid_auc = None
    if valid_report_path.is_file():
        valid_metrics = json.loads(valid_report_path.read_text(encoding="utf-8")).get("metrics") or {}
        valid_auc = valid_metrics.get("AUC")

    report: dict[str, Any] = {
        "source_csv": HOLDOUT_CSV,
        "n_rows": int(len(frame)),
        "n_positive": int((labels == 1).sum()),
        "n_negative": int((labels == 0).sum()),
        "metrics": {
            "AUC": auc,
            "KS": ks,
            "Precision@10%": prec_10,
            "Precision@20%": prec_20,
        },
        "validation_auc_from_step3_4": valid_auc,
        "note": "step1 测试集仅评估一次；未参与五折调参、step3_1 切分或特征筛选。",
    }
    (output_dir / REPORT).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    preds = frame[[user_id_col, label_col]].copy()
    preds["score"] = scores
    preds.to_csv(output_dir / PREDICTIONS, index=False, encoding="utf-8-sig")
    print(f"holdout AUC={auc:.6f} rows={len(frame)} -> {REPORT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())