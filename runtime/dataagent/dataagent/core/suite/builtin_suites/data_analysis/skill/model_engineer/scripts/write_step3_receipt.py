#!/usr/bin/env python3
"""Write the model-training receipt from files the step3 pipeline already produced.

Acceptance only trusts a receipt at the job workspace root, and only when this
script generated it. The script therefore:

* refuses to invent missing artifacts
* writes ``receipt.json`` at the workspace root and, when ``OUTPUT_DIR`` is a
  subdirectory, also under ``OUTPUT_DIR``
* records artifact paths relative to the workspace root
* leaves a ``receipt.generator`` marker so a handwritten receipt is rejected
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

GENERATOR = "write_step3_receipt.py"
RECEIPT_NAME = "receipt.json"
MARKER_NAME = "receipt.generator"
REQUIRED_FILES = (
    ("step3_4_feature_importance.csv", "csv"),
    ("step3_5_rule_card.csv", "csv"),
    ("step3_6_score_rule.csv", "csv"),
    ("step3_4_lgb_model.pkl", "pkl"),
    ("step3_4_model_report.json", "json"),
)


def output_dir() -> Path:
    raw = os.environ.get("OUTPUT_DIR", "").strip()
    return Path(raw).expanduser().resolve() if raw else Path.cwd().resolve()


def workspace_root(directory: Path) -> Path:
    """Return the job workspace root acceptance will read."""
    receipt_env = os.environ.get("RECEIPT_PATH", "").strip()
    if receipt_env:
        return Path(receipt_env).expanduser().resolve().parent
    root_env = os.environ.get("WORKSPACE_ROOT", "").strip()
    if root_env:
        return Path(root_env).expanduser().resolve()
    if directory.name in {"work", "OUTPUT_DIR"}:
        return directory.parent
    return directory


def _summary(report_path: Path, *, directory: Path) -> str:
    try:
        payload = json.loads(report_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        payload = None
    metrics = payload.get("metrics") if isinstance(payload, dict) else None
    auc = metrics.get("AUC") if isinstance(metrics, dict) else None
    strategy = str(payload.get("strategy") or "").strip() if isinstance(payload, dict) else ""
    holdout_path = directory / "step3_holdout_report.json"
    holdout_auc = None
    if holdout_path.is_file():
        try:
            holdout_payload = json.loads(holdout_path.read_text(encoding="utf-8-sig"))
            holdout_metrics = holdout_payload.get("metrics") or {}
            holdout_auc = holdout_metrics.get("AUC")
        except (OSError, json.JSONDecodeError):
            holdout_auc = None
    if isinstance(auc, (int, float)):
        label = f"strategy={strategy}，" if strategy else ""
        text = f"模型训练完成：{label}验证 AUC={float(auc):.4f}。"
        if isinstance(holdout_auc, (int, float)):
            text += f" holdout AUC={float(holdout_auc):.4f}。"
        return text + "已登记 NL2SQL 所需产物。"
    return "模型训练完成，已登记 NL2SQL 所需的 step3 产物。"


def _artifact_path(filename: str, *, directory: Path, root: Path) -> str:
    source = (directory / filename).resolve()
    try:
        return source.relative_to(root.resolve()).as_posix()
    except ValueError:
        return filename


def _write_copy(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    path.with_name(MARKER_NAME).write_text(GENERATOR + "\n", encoding="utf-8")


def main() -> int:
    directory = output_dir()
    missing = [name for name, _type in REQUIRED_FILES if not (directory / name).is_file()]
    if missing:
        print(
            "缺少模型回执所需产物，拒绝手写 receipt.json：" + ", ".join(missing),
            file=sys.stderr,
        )
        return 1

    root = workspace_root(directory)
    artifacts = [
        {
            "kind": "file",
            "path": _artifact_path(name, directory=directory, root=root),
            "type": artifact_type,
        }
        for name, artifact_type in REQUIRED_FILES
    ]
    payload = {
        "summary": _summary(directory / "step3_4_model_report.json", directory=directory),
        "artifacts": artifacts,
        "generator": GENERATOR,
    }
    canonical = root / RECEIPT_NAME
    _write_copy(canonical, payload)
    print(f"已写出 {canonical}")

    local = directory / RECEIPT_NAME
    if local.resolve() != canonical.resolve():
        _write_copy(local, payload)
        print(f"已写出 {local}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
