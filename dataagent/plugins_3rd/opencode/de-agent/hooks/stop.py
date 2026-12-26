"""Stop hook: refuse to finish while a SQL pair has not passed delivery gates.

The gates read evidence written by other processes: the delivery report from
``check_sql``, the quality review from the ``quality-review`` subagent, and the
DataOps budget from the ``dataops`` server.  Nothing is executed here.
"""

from __future__ import annotations

import json
from pathlib import Path

from servers.common.checks.dataops_budget import identity, passed
from servers.common.checks.sql_rules import latest_delivery_pass, pair_digest
from servers.common.config import load_config
from servers.common.hook_io import workspace
from servers.common.session_paths import active_delivery_artifacts


def _registered_pairs(root: Path) -> list[tuple[Path, Path]]:
    """Return only the pairs registered for delivery by ``check_sql``."""
    pairs: list[tuple[Path, Path]] = []
    for item in active_delivery_artifacts(root):
        ddl = Path(str(item.get("ddl") or ""))
        dml = Path(str(item.get("dml") or ""))
        if not ddl.is_absolute():
            ddl = root / ddl
        if not dml.is_absolute():
            dml = root / dml
        ddl, dml = ddl.resolve(), dml.resolve()
        if not ddl.is_relative_to(root) or not dml.is_relative_to(root):
            continue
        pairs.append((ddl, dml))
    return pairs


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""


def _quality_reviewed(root: Path, ddl: Path, dml: Path) -> bool:
    """Return True when a review for this exact pair reports ``passed``."""
    digest = pair_digest(_read(ddl), _read(dml))
    candidates = [
        root / "state" / "quality_reviews" / f"{digest}.json",
        # Legacy single-file location, kept for workspaces created before
        # reviews became per-pair.
        root / "state" / "quality_review.json",
    ]
    for path in candidates:
        if not path.is_file():
            continue
        try:
            review = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(review, dict) or review.get("passed") is not True:
            continue
        for key, target in (("ddl_path", ddl), ("dml_path", dml)):
            recorded = str(review.get(key) or "").strip()
            if not recorded:
                break
            candidate = Path(recorded).expanduser()
            if not candidate.is_absolute():
                candidate = root / candidate
            if candidate.resolve() != target.resolve() and candidate.name != target.name:
                break
        else:
            return True
    return False


def delivery_gate(payload: dict) -> dict | None:
    """Block the Stop event until every SQL pair satisfies the delivery gates."""
    if payload.get("stop_hook_active"):
        return None
    root = workspace(payload, create=False)
    if not root.is_dir():
        return None
    from servers.common.checks.lifecycle import turn

    if turn(root).get("relation") in ("inspect", "uncertain", "pending"):
        return None
    pairs = _registered_pairs(root)
    if not pairs:
        return None
    config = load_config()
    reasons: list[str] = []
    for ddl_path, dml_path in pairs:
        ddl, dml = _read(ddl_path), _read(dml_path)
        label = f"{ddl_path.name} + {dml_path.name}"
        if not ddl_path.is_file() or not dml_path.is_file():
            reasons.append(f"{label} 已登记的 SQL 文件缺失，请恢复或撤销登记。")
            continue
        report = latest_delivery_pass(root, ddl, dml)
        if report is None:
            reasons.append(
                f'{label}: 尚未通过交付检查，请运行 check_sql(stage="delivery") 并修复问题。'
            )
            continue
        receipt = report.get("checks", {})
        if (
            config.dataops_enabled
            and config.sql_dataops_validation_enabled
            and receipt.get("dataops") != "PASS"
        ):
            reasons.append(f"{label} 缺少候选远端验证，请通过 check-and-repair-sql 重新验证发布。")
        if config.ir_enabled:
            from servers.common.checks.lifecycle import refresh

            current = refresh(root, config)
            if not current["ok"] or current.get("revision") != receipt.get("ir_revision"):
                reasons.append(f"{label} 当前 IR 已变化，请重读 read_ir 并重新发布。")
        if config.quality_gate_required and not _quality_reviewed(root, ddl_path, dml_path):
            reasons.append(
                f"{label}: quality_gate.required=true，但 state/quality_review.json "
                "缺失、未通过或未覆盖这对 SQL；请先调用 de-agent:quality-review。"
            )
        if (
            config.delivery_require_dataops
            and config.dataops_enabled
            and not passed(root, identity(ddl, dml))
        ):
            reasons.append(
                f"{label}: delivery.require_dataops=true，但这对 SQL 尚未通过 DataOps "
                "试算；请调用 trial_compute_table 并处理结果。"
            )
    if not reasons:
        return None
    return {"decision": "block", "reason": "\n".join(reasons)}
