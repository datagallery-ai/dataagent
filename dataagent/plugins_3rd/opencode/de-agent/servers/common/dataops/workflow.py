"""Resume a data review after the TUI has run its model-only steps."""

from __future__ import annotations

import difflib
import re
from uuid import uuid4

import sqlglot
from sqlglot import exp

from ..checks.dataops_report import render_fixed_report
from ..checks.lifecycle import digest, turn
from ..checks.sql_rules import load_schema_evidence
from ..dataops_client import DataOpsError
from ..session_paths import update_json, write_json
from ..validation.candidates import artifact, replace_text
from .compare import compare_rows, is_read_only_sql
from .rewrite import expand_ctes_static, write_target


def source_query(sql, tables, partition):
    if not is_read_only_sql(sql):
        raise ValueError("需要单条只读查询")
    expanded = expand_ctes_static(sql)
    trees = sqlglot.parse(expanded, read="hive")
    if (
        len(trees) != 1
        or not isinstance(trees[0], exp.Query)
        or trees[0].find(exp.Into, exp.Insert, exp.Command, exp.Create, exp.Drop, exp.With)
    ):
        raise ValueError("只允许可展开的 SELECT")
    tree = trees[0]
    names = {".".join(p.name for p in t.parts).lower() for t in tree.find_all(exp.Table)}
    if not names or not names.issubset({t.lower() for t in tables}):
        raise ValueError("查询必须限于原始源表")
    filters = list(tree.find_all(exp.Where))
    if not any(
        col.name.lower() == partition.lower()
        for cond in filters
        for col in cond.find_all(exp.Column)
    ):
        raise ValueError("回源查询缺少分区条件")
    return expanded


def reconcile(data, queries, client, q):
    ev = data["evidence"]
    qc = data["quality_check"]
    keys = ev["primary_key_columns"]
    samples = ev["sample_rows"][: q.reconcile_sample_size]
    note = dict(
        sampled_rows=len(samples),
        comparisons=[],
        matched_rows=0,
        compared_fields=0,
        missing_rows=0,
        missing_fields=0,
        mismatches=0,
        errors=[],
    )
    qc["flow_notes"]["source_reconciliation"] = note
    if len(queries) != len(samples):
        raise ValueError("每个待回源样本需要一条查询")
    for row, sql in zip(samples, queries):
        fields = [k for k in row if k not in keys and k.lower() not in q.exclude_fields]
        try:
            if not fields or any(k not in row for k in keys):
                raise ValueError("缺少主键或对账字段")
            query = source_query(sql, ev["source_tables"], q.partition_col)
            rows = client.query(query)
            if len(rows) > 1 or any(k not in r for k in keys for r in rows):
                raise ValueError("回源结果不唯一或主键缺失")
            item = compare_rows(
                [row],
                rows,
                key_columns=keys,
                fields=fields,
                relative_tolerance=q.relative_tolerance,
                absolute_tolerance=q.absolute_tolerance,
            )[0]
            item["sql"] = query
            note["comparisons"].append(item)
            if not rows or not all(str(row[k]) == str(rows[0][k]) for k in keys):
                note["missing_rows"] += 1
                continue
            note["matched_rows"] += int(item["matched"])
            for field, value in item["fields"].items():
                note["missing_fields"] += int(value["missing"])
                note["compared_fields"] += int(not value["missing"])
                if not value["missing"] and not value["match"]:
                    note["mismatches"] += 1
                    qc["violations"].append(
                        dict(
                            rule="source_reconciliation",
                            field=field,
                            severity="error",
                            message="与回源结果不符",
                            evidence=value,
                        )
                    )
        except (ValueError, sqlglot.errors.SqlglotError, DataOpsError) as exc:
            note["errors"].append(str(exc)[:500])
    incomplete = (
        note["missing_fields"]
        or note["missing_rows"]
        or note["errors"]
        or not note["compared_fields"]
    )
    note["status"] = "incomplete" if incomplete else "completed"
    if incomplete:
        qc["failed_checks"]["source_reconciliation"] = "回源未完成，详见逐行比对"
    data.setdefault("jobs", []).extend(client.jobs)


def finish(root, state, manual=""):
    data = state["data"]
    qc = data.setdefault("quality_check", {})
    errors = any(v["severity"] == "error" for v in qc.get("violations", []))
    partial = bool(
        (manual and not errors)
        or qc.get("failed_checks")
        or not qc.get("metrics_computed")
        or qc.get("partial")
        or data.get("error")
    )
    success = not (errors or partial or manual)
    qc.update(partial=partial, ok=success and not qc.get("warnings"))
    for k in ("violations", "failed_checks", "skipped_checks", "ok", "warnings"):
        data.setdefault("evidence", {})[k] = qc.get(k)
    history = state["repairs"]
    data.update(
        ok=qc["ok"],
        passed=success,
        needs_manual_review=not success,
        status="incomplete" if partial else "failed" if not success else "completed",
        next=None,
        self_correct=dict(
            ran=bool(history),
            rounds=len(history),
            history=history,
            converged=bool(history) and success,
            message=manual or data.get("error", ""),
        ),
    )
    path = root / "reports" / ("validation_" + state["id"])
    data["persisted_report"] = str(path.with_suffix(".md"))
    data["markdown"] = render_fixed_report(data)
    if history:
        data["markdown"] += "\n\n" + "\n".join(
            f"- 第 {i} 轮备份 {h['backup']}\n~~~diff\n{h['diff']}\n~~~"
            for i, h in enumerate(history, 1)
        )
    write_json(path.with_suffix(".json"), data)
    replace_text(path.with_suffix(".md"), data["markdown"])
    write_json(root / ".runtime/data_quality_digest.json", data)


def pending(data, step):
    data.pop("markdown", None)
    data.update(status="pending", ok=False, passed=False, next=step, version=uuid4().hex)


def measure(root, state, q, run):
    args = state["args"]
    file = args.get("dml_path") or args.get("sql_file_path")
    original = artifact(root, file).read_text(encoding="utf-8") if file else ""
    state["original"] = original
    data = state["data"] = run(**args)
    data.update(operation_id=state["id"], round=len(state["repairs"]))
    if data.get("mock") or data.get("skipped") or not q.enabled or not data.get("quality_check"):
        data.update(ok=False, passed=False, status="incomplete")
        reason = data.get("error") or data.get("reason") or "未执行完整数据校验"
        data.setdefault("quality_check", {}).setdefault("failed_checks", {})["validation"] = reason
        finish(root, state, reason)
        return
    qc = data["quality_check"]
    ev = data["evidence"]
    ev["sql"] = original or args.get("sql", "")
    ev["ddl"] = args.get("ddl", "")
    schema = load_schema_evidence(root)[0]
    ev["schemas"] = {
        t: schema.get(t) or schema.get(t.split(".")[-1]) for t in ev.get("source_tables", [])
    }
    qc["flow_notes"] = {}
    data["correctness_checks"] = list(
        dict.fromkeys(
            [*data.get("correctness_checks", []), "common_sense", "source_reconciliation"]
        )
    )
    if not ev.get("sample_rows"):
        qc["failed_checks"]["source_reconciliation"] = "没有样本可供回源"
        qc["failed_checks"]["common_sense"] = "未取得同批样本，需重新校验"
        decide(root, state, q)
        return
    data["common_sense_rows"] = min(len(ev["sample_rows"]), q.common_sense_sample_size)
    available = ev.get("source_tables") and ev.get("primary_key_columns")
    data["source_queries_required"] = (
        min(len(ev["sample_rows"]), q.reconcile_sample_size) if available else 0
    )
    if not available:
        reason = "缺少源表或完整主键"
        if data["mode"] == "trial":
            qc["failed_checks"]["source_reconciliation"] = reason
        else:
            qc["skipped_checks"]["source_reconciliation"] = reason
    pending(data, "dataops-review")


def decide(root, state, q):
    data = state["data"]
    errors = any(v.get("severity") == "error" for v in data["quality_check"]["violations"])
    if errors and q.self_correct_enabled and state["original"] and data["mode"] == "trial":
        if len(state["repairs"]) < q.self_correct_max_rounds:
            pending(data, "repair")
            return
        finish(root, state, "已达到自修正上限")
        return
    finish(root, state)


def correct(root, state, q, patch, run):
    args = state["args"]
    path = artifact(root, args.get("dml_path") or args["sql_file_path"])
    old = state["original"]
    before, after = patch.get("old_text"), patch.get("new_text")
    if (
        not isinstance(before, str)
        or not before
        or not isinstance(after, str)
        or old.count(before) != 1
        or before == after
    ):
        raise ValueError("需要唯一且有效的局部补丁")
    new = old.replace(before, after, 1)
    if write_target(old, exp.Insert) != write_target(new, exp.Insert):
        raise ValueError("禁止改变写入目标")
    backup = root / "state/validation_backups" / state["id"] / str(len(state["repairs"]) + 1)
    backup.parent.mkdir(parents=True, exist_ok=True)
    if path.read_text(encoding="utf-8") != old:
        raise ValueError("文件版本已改变")
    with backup.open("x", encoding="utf-8") as f:
        f.write(old)
    replace_text(path, new)
    # Existing delivery hashes no longer match the new content.
    state["repairs"].append(
        dict(
            backup=str(backup),
            diff="".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True))),
        )
    )
    try:
        measure(root, state, q, run)
    except (OSError, ValueError, DataOpsError, sqlglot.errors.SqlglotError) as exc:
        state["data"] = dict(operation_id=state["id"], error=str(exc))
        finish(root, state, "复检失败")


def validation(
    root,
    cfg,
    run,
    client_factory,
    *,
    args=None,
    operation_id="",
    version="",
    judgments=None,
    source_queries=None,
    patch=None,
    error="",
):
    token = operation_id or uuid4().hex
    if not re.fullmatch("[0-9a-f]{32}", token):
        raise ValueError("invalid operation_id")
    q = cfg.dataops_validate_quality
    scope = digest(
        [
            turn(root).get("id"),
            digest({k: sorted(v) if isinstance(v, frozenset) else v for k, v in vars(q).items()}),
            cfg.dataops_base_url,
            cfg.dataops_integration_url,
            cfg.dataops_environment,
            cfg.dataops_exec_user,
            cfg.dataops_partition_offset_days,
        ]
    )

    def advance(state):
        if args is not None:
            state.update(id=token, scope=scope, args=args, repairs=[])
            measure(root, state, q, run)
            return
        if not state:
            raise ValueError("unknown operation")
        data = state["data"]
        if not version or data.get("status") != "pending":
            return
        signature = digest([version, judgments, source_queries, patch, error])
        if signature == state.get("last"):
            return
        if version != data.get("version") or state["scope"] != scope:
            raise ValueError("过期的任务、配置或版本")
        path = state["args"].get("dml_path") or state["args"].get("sql_file_path")
        if path and artifact(root, path).read_text(encoding="utf-8") != state["original"]:
            raise ValueError("交付文件已改变，请重新执行数据校验")
        state["last"] = signature
        if error:
            if data["next"] != "repair":
                data["quality_check"]["failed_checks"]["flow_checks"] = error
            finish(root, state, error)
        elif data["next"] == "repair":
            try:
                correct(root, state, q, patch or {}, run)
            except (OSError, ValueError, sqlglot.errors.SqlglotError) as exc:
                finish(root, state, "无法应用补丁，需人工复核。" + str(exc))
        else:
            if judgments is None or any(
                v.get("severity") not in ("error", "warning")
                or not v.get("message")
                or not v.get("evidence")
                for v in judgments
            ):
                raise ValueError("需要常识判断结果和依据")
            qc = data["quality_check"]
            qc["flow_notes"]["common_sense"] = dict(
                status="completed",
                sampled_rows=data["common_sense_rows"],
                violations=len(judgments),
            )
            qc["violations"].extend(dict(v, rule="common_sense") for v in judgments)
            qc["warnings"].extend(v["message"] for v in judgments if v["severity"] == "warning")
            if data["source_queries_required"]:
                reconcile(data, source_queries or [], client_factory(), q)
            decide(root, state, q)

    return update_json(root / "state/validations" / (token + ".json"), {}, advance)["data"]
