"""Versioned candidate sets for a TUI repair agent, independent of an LLM runtime."""

from uuid import uuid4

from sqlglot import exp

from ..checks.dataops_budget import identity, record_result
from ..checks.lifecycle import digest, refresh, turn
from ..checks.sql_rule_detectors import RuleDetector
from ..checks.sql_rules import (
    load_schema_evidence,
    pair_digest,
    run_static_checks,
    write_report,
)
from ..config import plugin_root
from ..dataops import rewrite
from ..dataops.log_utils import bound_error_excerpt
from ..dataops_client import DataOpsError
from ..session_paths import register_artifact, update_json
from .plan import (
    Plan,
    Unit,
    build_plan,
    derive_edges,
    find_duplicate_targets,
    topological_order,
)
from .rewrite import check_rewrite_complete, rewrite_source_references
from .runner import build_source_replacements, scratch_table_for


def artifact(root, path):
    p = (root / path).resolve()
    if not p.is_relative_to(root.resolve()) or p.suffix.lower() != ".sql":
        raise ValueError("expected workspace SQL")
    return p


def replace_text(path, sql):
    tmp = path.with_name("." + uuid4().hex + ".tmp")
    try:
        tmp.write_text(sql, encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def validate_remote(plan, root, config, client, token):
    """Validate only after all units have passed static checks. Keep upstream tables until the end."""
    day = rewrite.partition_date_for_validation()
    opts = dict(
        temp_schema=config.dataops_temp_schema,
        user_account=client.exec_user,
        partition_date=day,
        table_suffix=token[:10],
    )
    refs = build_source_replacements(plan, **opts)
    prepared = []
    for name in plan.order:
        unit = plan.unit(name)
        ddl, dml = unit.ddl_sql, unit.dml_sql
        if refs[name]:
            dml, _ = rewrite_source_references(dml, replacements=refs[name])
            if check_rewrite_complete(dml, forbidden_sources=set(refs[name])):
                raise ValueError("upstream rewrite incomplete")
        table = scratch_table_for(unit, **opts)
        if any(table == t for _, t, _ in prepared):
            raise ValueError("scratch name collision")
        dml = rewrite.expand_ctes_static(dml.replace("$date", day).replace("${date}", day))
        pair = rewrite.scratch_pair(
            rewrite.create_as_internal_table(ddl), dml, unit.target_table, table
        )
        prepared.append((unit, table, pair))
    cleanup = []
    try:
        for unit, temp, pair in prepared:
            key = digest([unit.ddl_path, unit.dml_path])
            ledger = root / "state/validation_budget" / (key + ".json")
            for kind, sql in zip(("ddl", "dml"), pair):

                def spend(data, kind=kind):
                    used = data.get(kind, 0)
                    limit = max(
                        1, min(10, int(config.delivery_policy.get("dataops_max_attempts", 10)))
                    )
                    if used >= limit:
                        raise ValueError(
                            f"{kind} 已用 {used}/{limit}。{data.get('failure', '检查上次作业')}"
                        )
                    data[kind] = used + 1

                update_json(ledger, {}, spend)
                if kind == "ddl":
                    if config.dataops_drop_before_create:
                        try:
                            client.query(rewrite.drop_sql(temp))
                        except DataOpsError as exc:
                            if not any(
                                word in str(exc).lower()
                                for word in (
                                    "not found",
                                    "does not exist",
                                    "不存在",
                                    "table_or_view_not_found",
                                )
                            ):
                                raise
                    cleanup.append(temp)
                    client.track_table(temp)
                try:
                    client.query(sql)
                except DataOpsError as exc:
                    reason = bound_error_excerpt(str(exc), label=kind)
                    update_json(ledger, {}, lambda d, reason=reason: d.update(failure=reason))
                    raise DataOpsError(reason) from exc
    finally:
        if not config.dataops_disable_temp_cleanup:
            for table in reversed(cleanup):
                try:
                    client.cleanup_table(table)
                except DataOpsError:
                    client.jobs.append(dict(cleanup_failed=table))
    return client.jobs


def transact(
    root,
    cfg,
    action,
    operation_id="",
    ddl_path="",
    dml_path="",
    patch=None,
    unit_id="",
    client=None,
):
    """The operation lives in the workspace, never in the agent's conversation."""
    if action not in ("prepare", "patch", "verify", "publish", "status"):
        raise ValueError("unknown action")
    result = {}
    rules = plugin_root() / "skills/sql-rules/references"
    # Checks and DataOps run in separate processes. Keep their validation
    # requirements identical across a config reload.
    policy = digest(
        [
            cfg.ir_enabled,
            cfg.dataops_enabled,
            cfg.sql_dataops_validation_enabled,
            cfg.dataops_environment,
            cfg.dataops_base_url,
            cfg.dataops_integration_url,
            cfg.dataops_exec_user,
            cfg.dataops_mock,
            cfg.dataops_temp_schema,
            cfg.sql_disabled_rules,
        ]
    )

    def advance(store):
        nonlocal operation_id
        if action == "prepare":
            if ddl_path or dml_path:
                paths = {"single": [str(artifact(root, p)) for p in (ddl_path, dml_path)]}
            else:
                original = build_plan(root)
                if any(not u.is_complete for u in original.units.values()):
                    raise ValueError("missing SQL pair")
                paths = {i: [str(u.ddl_path), str(u.dml_path)] for i, u in original.units.items()}
            if len({p for pair in paths.values() for p in pair}) != 2 * len(paths):
                raise ValueError("DDL and DML must use distinct files")
            if not paths:
                raise ValueError("no SQL pair")
            sources = {
                k: {
                    kind: artifact(root, p).read_text(encoding="utf-8")
                    for kind, p in zip(("ddl", "dml"), v)
                }
                for k, v in paths.items()
            }
            ir = refresh(root, cfg)
            if cfg.ir_enabled and not ir["ok"]:
                result.update(ir)
                return
            operation_id = digest(
                [
                    paths,
                    sources,
                    turn(root).get("id"),
                    ir.get("revision"),
                    policy,
                ]
            )
            store.setdefault(
                operation_id,
                dict(
                    paths=paths,
                    base=digest(sources),
                    policy=policy,
                    texts=sources,
                    rounds=0,
                    ir=ir,
                    turn=turn(root).get("id"),
                ),
            )
        state = store.get(operation_id)
        if not state or state["turn"] != turn(root).get("id"):
            raise ValueError("stale operation")
        if state.get("policy") != policy:
            raise ValueError("validation configuration changed, prepare again")
        texts = state["texts"]
        if cfg.ir_enabled and refresh(root, cfg) != state["ir"]:
            raise ValueError("IR changed, recheck candidates")
        paths = state["paths"]
        originals = {
            k: {
                kind: artifact(root, p).read_text(encoding="utf-8")
                for kind, p in zip(("ddl", "dml"), v)
            }
            for k, v in paths.items()
        }
        if digest(originals) != (digest(texts) if state.get("published") else state["base"]):
            raise ValueError("workspace SQL changed")
        if state.get("published"):
            result.update(state["published"])
            return
        if action == "patch":
            if (
                not patch
                or patch.get("version") != digest(texts)
                or state["rounds"] >= cfg.sql_repair_max_rounds
            ):
                raise ValueError("stale patch or repair budget exceeded")
            name = unit_id or "single"
            detector = RuleDetector(
                rules, list(cfg.sql_disabled_rules), load_schema_evidence(root)[0], workspace=root
            )
            before = detector.detect(texts[name])
            issue = next((v for v in before if v.issue_id == patch.get("issue_id")), None)
            if not issue:
                raise ValueError("unknown finding")

            def consume(ledger):
                key = issue.issue_id
                if (
                    ledger.get("calls", 0) >= (cfg.sql_max_model_calls or cfg.sql_repair_max_rounds)
                    or ledger.get(key, 0) >= cfg.sql_repair_attempts
                ):
                    raise ValueError("repair budget exceeded")
                ledger[key] = ledger.get(key, 0) + 1
                ledger["calls"] = ledger.get("calls", 0) + 1

            update_json(root / "state/repair_budget" / (operation_id + ".json"), {}, consume)
            updated = detector.apply(
                texts[name], issue, {k: v for k, v in patch.items() if k != "version"}
            )
            detector.verify_repair(before, detector.detect(updated), issue)
            state.setdefault("patches", []).append({"unit_id": name, **patch})
            texts[name] = updated
            state["rounds"] += 1
            state.pop("verified", None)
        checks = {
            k: run_static_checks(
                v["ddl"],
                v["dml"],
                workspace=root,
                rules_path=rules,
                stage="delivery",
                disabled_rules=list(cfg.sql_disabled_rules),
            )
            for k, v in texts.items()
        }
        result.update(
            operation_id=operation_id,
            version=digest(texts),
            rounds=state["rounds"],
            patches=state.get("patches", []),
            units={k: v.to_dict() for k, v in checks.items()},
        )
        if any(v.status != "PASS" for v in checks.values()):
            result.update(status="BLOCKED", next="patch", ok=False)
            return
        for v in texts.values():
            if rewrite.write_target(v["ddl"], exp.Create) != rewrite.write_target(
                v["dml"], exp.Insert
            ):
                raise ValueError("DDL and INSERT targets differ")
        remote = cfg.dataops_enabled and cfg.sql_dataops_validation_enabled
        signature = digest(
            [
                texts,
                cfg.dataops_environment,
                cfg.dataops_mock,
                cfg.dataops_base_url,
                cfg.dataops_integration_url,
            ]
        )
        if remote and len(texts) == 1 and "single" in texts:
            from .plan import discover_units, last_segment, source_references

            refs = source_references(texts["single"]["dml"])
            if any(
                last_segment(u.target_table) in refs and str(u.ddl_path) != paths["single"][0]
                for u in discover_units(root).values()
            ):
                raise ValueError("downstream unit requires the full plan")
        if action == "verify" and remote and state.get("verified") != signature:
            if not client or cfg.dataops_mock:
                raise ValueError("real DataOps client required")
            units = {
                i: Unit(
                    i,
                    rewrite.write_target(v["dml"], exp.Insert),
                    *(artifact(root, p) for p in paths[i]),
                    v["ddl"],
                    v["dml"],
                )
                for i, v in texts.items()
            }
            if find_duplicate_targets(units):
                raise ValueError("ambiguous target")
            edges = derive_edges(units)
            for name, unit in units.items():
                unit.upstream = edges[name]
            state["jobs"] = validate_remote(
                Plan(units, topological_order(edges)), root, cfg, client, operation_id
            )
            state["verified"] = signature
        if remote and state.get("verified") != signature:
            result.update(ok=False, status="pending", next="verify_candidate")
            return
        result.update(
            ok=True,
            status="ready",
            next="publish",
            dataops="PASS" if remote else "DISABLED",
            jobs=state.get("jobs", []),
        )
        if action != "publish":
            return
        if cfg.ir_enabled and refresh(root, cfg) != state["ir"]:
            raise ValueError("IR changed, recheck candidates")
        originals = {
            k: {
                kind: artifact(root, p).read_text(encoding="utf-8")
                for kind, p in zip(("ddl", "dml"), v)
            }
            for k, v in paths.items()
        }
        if digest(originals) != state["base"]:
            raise ValueError("workspace SQL changed")
        changed = []
        try:
            for name, v in texts.items():
                for kind, p in zip(("ddl", "dml"), paths[name]):
                    if v[kind] != originals[name][kind]:
                        target = artifact(root, p)
                        replace_text(target, v[kind])
                        changed.append((target, originals[name][kind]))
            for name, v in texts.items():
                checks[name].checks.update(
                    candidate=operation_id,
                    ir_revision=state["ir"].get("revision"),
                    dataops=result["dataops"],
                )
                report = write_report(root, checks[name], v)
                register_artifact(
                    root,
                    *(artifact(root, p) for p in paths[name]),
                    stage="delivery",
                    report_path=report,
                    content_hash=pair_digest(**v),
                )
                if remote:
                    record_result(
                        root, identity(**v), "dml", dict(status="PASS", operation_id=operation_id)
                    )
        except Exception:
            for path, original in reversed(changed):
                replace_text(path, original)
            raise
        result.update(
            status="PASS", passed=True, next=None, changed_files=[str(p) for p, _ in changed]
        )
        state["published"] = dict(result)

    update_json(root / "state/candidates.json", {}, advance)
    return result
