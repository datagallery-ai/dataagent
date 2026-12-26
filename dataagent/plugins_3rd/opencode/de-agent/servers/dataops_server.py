"""MCP server exposing the DataOps tools.

Server name: ``dataops``.  ``dataops.mock=true`` delegates to
:mod:`servers.dataops_mock`; ``mock=false`` uses the real DataOps MCP transport
plus the deterministic adaptation layer in :mod:`servers.common.dataops`.

The server never calls a model.  Model-driven steps (common-sense judgement,
reconciliation SQL generation, self-correction) happen in the plugin's main
flow; the tools return structured evidence for them.
"""

from __future__ import annotations

import sys
import time
from functools import lru_cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcp.server.fastmcp import FastMCP

from servers.common.checks.dataops_budget import (
    BudgetExhausted,
    identity,
    record_result,
    reserve_attempt,
)
from servers.common.checks.dataops_examples import capture_sample_rows
from servers.common.checks.dataops_report import render_fixed_report
from servers.common.config import PluginConfig, load_config
from servers.common.dataops import rewrite
from servers.common.dataops.compare import compare_rows, is_read_only_sql
from servers.common.dataops.identifiers import (
    UnsafeIdentifierError,
    is_safe_column_name,
    is_safe_table_name,
    validate_partition_filter,
)
from servers.common.dataops.schema import (
    extract_ddl_table_ref,
    fetch_semantic_primary_key_columns,
)
from servers.common.dataops.validate import run_direct_validation, run_trial_validation
from servers.common.dataops_client import (
    DataOpsClient,
    DataOpsError,
    _extract_target,
    default_partition_date,
)
from servers.common.semantic_client import SemanticServiceClient
from servers.common.session_paths import ensure_task_workspace
from servers.common.validation.plan import PlanError, build_plan
from servers.common.validation.runner import (
    STATUS_PASSED,
    build_source_replacements,
    run_plan,
)
from servers.common.validation.state import Ledger, UnitLedger, digest_text
from servers.dataops_mock import (
    _FULL_TABLE,
    _IDENTIFIER,
    _partition_error,
    default_partition,
    trial_compute,
    validate_data,
)

mcp = FastMCP("dataops")


@lru_cache(maxsize=1)
def _config() -> PluginConfig:
    return load_config()


def _workspace() -> Path:
    return ensure_task_workspace(_config())


def _skipped(reason: str) -> dict:
    return {"ok": False, "skipped": True, "reason": reason}


def _unavailable() -> dict | None:
    """Return a skip payload when DataOps is disabled."""
    if not _config().dataops_enabled:
        return _skipped("dataops_disabled")
    return None


def _endpoint(config: PluginConfig) -> str | None:
    """Pick the configured endpoint for the active DataOps environment."""
    if config.dataops_environment.lower() not in {"prod", "production"}:
        if config.dataops_integration_url:
            return config.dataops_integration_url
    return config.dataops_base_url


def _client() -> DataOpsClient:
    config = _config()
    client = DataOpsClient(
        url=_endpoint(config),
        integration=config.dataops_environment.lower() not in {"prod", "production"},
        integration_url=config.dataops_integration_url,
        authorization=config.dataops_authorization,
        exec_user=config.dataops_exec_user,
        timeout=config.dataops_request_timeout,
        poll_interval=max(0.1, config.dataops_poll_interval_ms / 1000.0),
        poll_timeout=config.dataops_timeout_s,
    )
    from servers.common.checks.lifecycle import digest

    if not config.dataops_disable_temp_cleanup:
        scope = digest([_endpoint(config), config.dataops_environment, client.exec_user])
        client.cleanup_ledger = _workspace() / "state/scratch" / (scope + ".json")
    return client


@mcp.tool()
def cleanup_validation() -> dict:
    """Retry pending cleanup after an interrupted run, only when all workspace DataOps tasks have stopped."""
    from servers.common.session_paths import _read_json

    if _unavailable() or _config().dataops_mock or not _endpoint(_config()):
        return _skipped("real_validation_unavailable")
    client = _client()
    if not client.cleanup_ledger:
        return _skipped("cleanup_disabled")
    failed = {}
    for table, owner in reversed(list(_read_json(client.cleanup_ledger).items())):
        if (
            owner != client.exec_user
            or not table.startswith("adhoctemp.tmp_" + client.exec_user + "_")
            or not rewrite.is_adhoctemp_temp_table(table)
        ):
            failed[table] = "not owned"
            continue
        try:
            client.cleanup_table(table)
        except DataOpsError as exc:
            failed[table] = str(exc)
    return dict(ok=not failed, failed=failed, jobs=client.jobs)


def _configured_client(quality):
    from servers.common.checks.lifecycle import key_candidates

    client = _client()
    client.exclude_fields = quality.exclude_fields
    client.sample_rows = max(quality.common_sense_sample_size, quality.reconcile_sample_size, 1)
    client.key_candidates = key_candidates(_workspace(), _config())
    return client


def _semantic_client() -> SemanticServiceClient | None:
    config = _config()
    if not config.semantic.base_url:
        return None
    return SemanticServiceClient(
        config.semantic.base_url,
        auth=config.semantic.auth,
        timeout=config.semantic.timeout,
        verify=config.semantic.verify_tls,
    )


def _not_configured() -> dict:
    return {**_skipped("dataops_not_configured"), "mock": False}


def _read_sql(value: str | None, workspace: Path) -> str:
    """Read an in-workspace SQL file; return ``""`` when no path is given."""
    if not value:
        return ""
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = workspace / path
    path = path.resolve()
    if not path.is_relative_to(workspace):
        raise ValueError(f"sql file must remain inside the workspace: {path}")
    return path.read_text(encoding="utf-8")


def _find_deliverable(workspace: Path, name: str) -> Path | None:
    """Find ``insert_*.sql`` / ``create_*.sql``, preferring the root copy."""
    candidates = sorted(workspace.glob(name), key=lambda path: path.stat().st_mtime, reverse=True)
    candidates += sorted(
        (workspace / "sql").glob(name), key=lambda path: path.stat().st_mtime, reverse=True
    )
    return candidates[0] if candidates else None


def _find_ddl(workspace: Path, target_table: str) -> str:
    """Find the DDL whose declared table matches ``target_table``."""
    target = (target_table or "").rsplit(".", 1)[-1].lower()
    best: tuple[float, str] | None = None
    for path in [*workspace.glob("create_*.sql"), *(workspace / "sql").glob("create_*.sql")]:
        try:
            text = _read_sql(str(path), workspace)
        except (OSError, UnicodeError, ValueError):
            continue
        declared = (extract_ddl_table_ref(text) or "").rsplit(".", 1)[-1].lower()
        if target and declared and declared != target:
            continue
        mtime = path.stat().st_mtime
        if best is None or mtime > best[0]:
            best = (mtime, text)
    return best[1] if best else ""


def _resolve_pk(config: PluginConfig, table: str, quality) -> tuple[str, ...]:
    if quality.primary_key_columns:
        return tuple(quality.primary_key_columns)
    if not table or table.startswith("adhoctemp."):
        return ()
    client = _semantic_client()
    if client is None:
        return ()
    return fetch_semantic_primary_key_columns(table, client=client)


def _quality_kwargs(config: PluginConfig, table: str, quality) -> dict:
    return {
        "checks": list(quality.checks),
        "correctness_checks": list(quality.correctness_checks),
        "primary_key_columns": _resolve_pk(config, table, quality),
        "count_fields": quality.count_fields,
        "sample_size": quality.sample_size,
        "thresholds": dict(quality.thresholds),
        "ratio_fields": quality.ratio_fields,
        "ratio_field_patterns": quality.ratio_field_patterns,
        "count_field_patterns": quality.count_field_patterns,
        "negative_exclude_patterns": quality.negative_exclude_patterns,
        "quality_enabled": quality.enabled,
        "table_suffix": config.dataops_table_suffix,
    }


@mcp.tool()
def dataops_probe_table(
    table: str,
    columns: list[str] | None = None,
    partition_filter: str | None = None,
    sample_size: int = 5,
    timeout_sec: int = 60,
) -> dict:
    """Return real sample rows for ``db.table``.

    ``partition_filter`` only accepts ``pt_d = 'YYYYMMDD'``.  Invalid arguments
    are reported as ``skipped`` instead of raising, so the caller can continue.
    In mock mode the tool returns ``skipped`` with ``dataops_mock_no_real_data``
    rather than placeholder rows, so mock output is never used as evidence.
    """
    blocked = _unavailable()
    if blocked:
        return blocked
    if _config().dataops_mock:
        return {
            **_skipped("dataops_mock_no_real_data"),
            "mock": True,
            "table": str(table or "").strip(),
            "note": "DataOps mock 模式不返回真实样本；不要将本结果作为字段、取值或空值证据，继续使用元数据证据。",
        }
    name = str(table or "").strip()
    if not _FULL_TABLE.match(name):
        return {**_skipped("invalid_table_name"), "mock": False, "table": name}
    selected = [str(item or "").strip() for item in (columns or []) if str(item or "").strip()]
    if not selected or any(not _IDENTIFIER.match(item) for item in selected):
        return {**_skipped("invalid_columns"), "mock": False, "table": name}
    effective = partition_filter or default_partition()
    reason = _partition_error(effective)
    if reason:
        return {**_skipped(reason), "mock": False, "table": name}
    config = _config()
    if not _endpoint(config):
        return _not_configured()
    try:
        client = _client()
        client.poll_timeout = max(1, min(timeout_sec, 300))
        client.timeout = min(client.timeout, client.poll_timeout)
        result = client.probe_table(
            name, selected, partition_filter=effective, sample_size=sample_size
        )
        return {
            **result,
            "partition_filter": effective,
            "auto_partition_filter": effective if not partition_filter else None,
        }
    except DataOpsError as exc:
        return {
            "ok": False,
            "skipped": False,
            "mock": False,
            "reason": "timed_out" if "timed out" in str(exc) else "dataops_error",
            "error": str(exc),
        }


@mcp.tool()
def trial_compute_table(
    target_table: str = "",
    dml_path: str | None = None,
    ddl_path: str | None = None,
    query: str = "",
) -> dict:
    """Deduplicate successful trials for the same task turn, SQL inputs and configuration."""
    from servers.common.checks.lifecycle import digest, turn
    from servers.common.session_paths import update_json

    cfg = _config()
    if not cfg.dataops_enabled or cfg.dataops_mock or not _endpoint(cfg):
        return _trial_compute_table(target_table, dml_path, ddl_path, query)
    root = _workspace()
    current = turn(root).get("id")
    if not current:
        return _trial_compute_table(target_table, dml_path, ddl_path, query)
    try:
        dml = _read_sql(dml_path, root) or query
        ddl = _read_sql(ddl_path, root) or _find_ddl(
            root, target_table or _extract_target(dml) or ""
        )
        key = digest([current, target_table, ddl_path, dml_path, ddl, dml, repr(cfg)])
        result = {}

        def execute(cache):
            if cache.get("passed"):
                result.update(cache, reused=True)
                return
            result.update(_trial_compute_table(target_table, dml_path, ddl_path, query))
            if result.get("passed") and not result.get("mock"):
                cache.update(result)

        update_json(root / "state/trials" / (key + ".json"), {}, execute)
        return result
    except (ValueError, OSError) as exc:
        return dict(ok=False, error=str(exc))


def _trial_compute_table(
    target_table: str = "",
    dml_path: str | None = None,
    ddl_path: str | None = None,
    query: str = "",
) -> dict:
    """Run a scratch-table trial and record the attempt budget.

    The budget is keyed by the DDL/DML content hash, so re-running the same SQL
    is capped while editing it starts a fresh budget.
    """
    blocked = _unavailable()
    if blocked:
        return blocked
    workspace = _workspace()
    try:
        ddl = _read_sql(ddl_path, workspace)
        dml = _read_sql(dml_path, workspace) or str(query or "")
    except (OSError, UnicodeError, ValueError) as exc:
        return {**_skipped("invalid_sql_path"), "error": str(exc)}
    key = identity(ddl, dml)
    try:
        attempt = reserve_attempt(
            workspace, key, "dml", max_attempts=_config().dataops_max_attempts
        )
    except BudgetExhausted as exc:
        return {**_skipped("budget_exhausted"), "error": str(exc), "mock": True}
    config = _config()
    quality = config.dataops_trial_quality
    if config.dataops_mock:
        result = trial_compute(
            target_table,
            dml_path=dml_path,
            query=query,
            ddl_sql=ddl,
            sample_size=quality.sample_size,
            checks=list(quality.checks),
        )
    else:
        if not _endpoint(config):
            return _not_configured()
        table = (
            target_table
            or rewrite.extract_insert_target_table(dml)
            or _extract_target(dml)
            or _extract_target(ddl)
        )
        if not table:
            return {**_skipped("no_target_table"), "mock": False}
        if not ddl:
            ddl = _find_ddl(workspace, table)
        try:
            result = run_trial_validation(
                _configured_client(quality),
                target_table=table,
                ddl_sql=ddl,
                dml_sql=dml,
                temp_schema=config.dataops_temp_schema,
                partition_col=quality.partition_col,
                partition_date=default_partition_date(config.dataops_partition_offset_days),
                row_limit=rewrite.clamp_row_limit(quality.sample_size)
                if quality.sample_size > 0
                else 0,
                drop_before_create=config.dataops_drop_before_create,
                cleanup=not config.dataops_disable_temp_cleanup,
                **_quality_kwargs(config, table, quality),
            )
        except DataOpsError as exc:
            result = {
                "passed": False,
                "skipped": False,
                "mock": False,
                "reason": "dataops_error",
                "error": str(exc),
            }
    record_result(
        workspace,
        key,
        "dml",
        {
            "attempt": attempt,
            "status": "PASS" if result.get("passed") else "SKIPPED",
            "reason": result.get("reason"),
            "mock": bool(result.get("mock")),
        },
    )
    return {**result, "attempt": attempt}


@mcp.tool()
def trial_compute_plan(
    unit_ids: list[str] | None = None,
    partition_date: str = "",
    quality_check: bool = False,
) -> dict:
    """Run every workspace DDL/INSERT pair as one dependency chain.

    Units run in topological order.  A downstream unit reads the upstream
    unit's scratch table instead of the production table, so a chain that has
    not been published yet can still be validated end to end.

    Every unit runs its DDL *and* its DML: the trial reads a partition that
    already has data, so a schema-only upstream would leave its consumer
    reading an empty table.  Scratch tables are kept until the whole plan
    finishes, then dropped in reverse topological order.

    ``unit_ids`` narrows the run to those units plus their transitive
    dependencies.  Each unit's budget is keyed by its original DDL/DML content,
    matching the Stop gate.

    ``quality_check`` controls the data-quality checks (null rate, row count,
    sample statistics).  The chain trial defaults to execution validation only;
    pass ``quality_check=True`` to run the checks as well.
    """
    blocked = _unavailable()
    if blocked:
        return blocked
    workspace = _workspace()
    try:
        plan = build_plan(workspace, explicit_units=unit_ids)
    except PlanError as exc:
        return {**_skipped("invalid_plan"), "error": str(exc), "mock": False}
    if not plan.units:
        return {
            "ok": False,
            "skipped": True,
            "reason": "no_units",
            "mock": False,
            "message": "工作区没有发现 create_*.sql / insert_*.sql 交付单元。",
        }

    config = _config()
    quality = config.dataops_trial_quality
    if not partition_date:
        partition_date = default_partition_date(config.dataops_partition_offset_days)
    if not rewrite.looks_like_partition_date(partition_date):
        return _skipped("invalid_partition_date")
    replacements = build_source_replacements(
        plan,
        temp_schema=config.dataops_temp_schema,
        user_account=config.dataops_exec_user,
        partition_date=partition_date,
        table_suffix=config.dataops_table_suffix,
    )
    client = None
    if not config.dataops_mock:
        if not _endpoint(config):
            return _not_configured()
        client = _configured_client(quality)

    def _run_unit(unit, ddl: str, dml: str) -> dict:
        key = identity(unit.ddl_sql, unit.dml_sql or "")
        try:
            attempt = reserve_attempt(
                workspace, key, "dml", max_attempts=config.dataops_max_attempts
            )
        except BudgetExhausted as exc:
            return {"status": "BLOCKED", "note": str(exc), "attempt": None}
        if config.dataops_mock:
            result = trial_compute(
                unit.target_table,
                query=dml,
                ddl_sql=ddl,
                sample_size=quality.sample_size,
                checks=list(quality.checks) if quality_check else [],
            )
            passed = bool(result.get("passed"))
            note = str(result.get("note") or result.get("reason") or "")
        else:
            quality_kwargs = _quality_kwargs(config, unit.target_table, quality)
            quality_kwargs["quality_enabled"] = bool(quality.enabled and quality_check)
            try:
                result = run_trial_validation(
                    client,
                    target_table=unit.target_table,
                    ddl_sql=ddl,
                    dml_sql=dml,
                    temp_schema=config.dataops_temp_schema,
                    partition_col=quality.partition_col,
                    partition_date=partition_date,
                    row_limit=rewrite.clamp_row_limit(quality.sample_size)
                    if quality.sample_size > 0
                    else 0,
                    drop_before_create=config.dataops_drop_before_create,
                    # Keep the scratch table alive for downstream units.
                    cleanup=False,
                    **quality_kwargs,
                )
                passed = result.get("passed") is True and result.get("ok") is not False
                note = _quality_note(result)
            except DataOpsError as exc:
                result = {"passed": False, "error": str(exc), "mock": False}
                passed = False
                note = str(exc)
        status = STATUS_PASSED if passed else "BLOCKED"
        record_result(
            workspace,
            key,
            "dml",
            {
                "attempt": attempt,
                "status": status,
                "reason": result.get("reason"),
                "mock": bool(result.get("mock")),
            },
        )
        return {
            "status": status,
            "note": note,
            "attempt": attempt,
            "mock": bool(result.get("mock")),
            "quality_check": result.get("quality_check"),
            "temp_table": result.get("temp_table"),
        }

    try:
        outcome = run_plan(
            plan,
            replacements=replacements,
            temp_schema=config.dataops_temp_schema,
            user_account=config.dataops_exec_user,
            partition_date=partition_date,
            table_suffix=config.dataops_table_suffix,
            run_unit=_run_unit,
        )

    finally:
        if client and not config.dataops_disable_temp_cleanup:
            for table in reversed(client.tracked_tables):
                try:
                    client.cleanup_table(table)
                except DataOpsError:
                    client.jobs.append(dict(cleanup_failed=table))

    _record_ledger(workspace, plan, outcome)

    return {
        "ok": outcome.status == STATUS_PASSED,
        "passed": outcome.status == STATUS_PASSED,
        "skipped": False,
        "mock": bool(config.dataops_mock),
        "partition_date": partition_date,
        "jobs": client.jobs if client else [],
        "temp_schema": config.dataops_temp_schema,
        **outcome.to_dict(),
    }


def _quality_note(result: dict) -> str:
    """Summarize a failed quality check so the caller can act on it."""
    quality = result.get("quality_check") or {}
    violations = quality.get("violations") or []
    if violations:
        return "质量校验未通过：" + "；".join(str(item) for item in violations[:5])
    return str(result.get("error") or result.get("reason") or "")


def _record_ledger(workspace: Path, plan, outcome) -> None:
    """Record each unit's verdict for the reminder hook and the final report."""
    turn = int(time.time())
    ledger = Ledger.load(workspace, turn=turn)
    statuses = {unit.id: unit for unit in outcome.units}
    for unit_id in plan.order:
        unit = plan.unit(unit_id)
        digest = {
            "ddl": digest_text(unit.ddl_sql),
            "dml": digest_text(unit.dml_sql or ""),
        }
        done = statuses.get(unit_id)
        status = done.status if done is not None else "NOT_EXECUTED"
        entry = UnitLedger(
            id=unit.id,
            target_table=unit.target_table,
            ddl=unit.ddl_sql,
            dml=unit.dml_sql or "",
            digest=digest,
            status=status,
            mode=unit.mode,
            upstream=list(unit.upstream),
        )
        if status == STATUS_PASSED:
            entry.last_validated_turn = turn
            entry.last_validated_digest = digest
        ledger.record(entry)
    ledger.save()


@mcp.tool()
def dataops_validate_data(
    sql: str = "",
    sql_file_path: str | None = None,
    dml_path: str | None = None,
    target_table: str = "",
    partition_filter: str = "",
    fields: list[str] | None = None,
    ddl: str = "",
) -> dict:
    """Run validation. On pending, delegate dataops-review and submit continue_validation."""
    args = locals().copy()
    cfg = _config()
    if not cfg.dataops_enabled or cfg.dataops_mock or not _endpoint(cfg):
        return _validate_data(**args)
    from servers.common.dataops.workflow import validation

    root = _workspace()
    try:
        if not dml_path and not sql_file_path:
            found = _find_deliverable(root, "insert_*.sql")
            if found:
                args["dml_path"] = str(found)
        text = _read_sql(args.get("dml_path") or sql_file_path, root) or sql
        if not ddl and rewrite.is_insert_sql(text):
            args["ddl"] = _find_ddl(
                root, target_table or rewrite.extract_insert_target_table(text) or ""
            )
        return validation(root, cfg, _validate_data, _client, args=args)
    except (ValueError, OSError, DataOpsError) as exc:
        return dict(ok=False, status="failed", error=str(exc))


@mcp.tool()
def continue_validation(
    operation_id: str,
    version: str = "",
    judgments: list[dict] | None = None,
    source_queries: list[str] | None = None,
    patch: dict | None = None,
    error: str = "",
) -> dict:
    """Omit version for status. Submit evidenced common-sense violations and read-only source queries, or one repair."""
    from sqlglot.errors import SqlglotError

    from servers.common.dataops.workflow import validation

    cfg = _config()
    if not cfg.dataops_enabled or cfg.dataops_mock or not _endpoint(cfg):
        return _skipped("real_validation_unavailable")
    try:
        return validation(
            _workspace(),
            cfg,
            _validate_data,
            _client,
            operation_id=operation_id,
            version=version,
            judgments=judgments,
            source_queries=source_queries,
            patch=patch,
            error=error,
        )
    except (ValueError, OSError, DataOpsError, SqlglotError) as exc:
        return dict(ok=False, status="failed", error=str(exc))


def _validate_data(
    sql: str = "",
    sql_file_path: str | None = None,
    dml_path: str | None = None,
    target_table: str = "",
    partition_filter: str = "",
    fields: list[str] | None = None,
    ddl: str = "",
) -> dict:
    """Validate produced data or a real target table.

    Two paths:

    * a workspace deliverable exists (``dml_path`` / ``sql_file_path`` / an
      auto-discovered ``insert_*.sql``) → temp-table trial path;
    * only a table name / DDL is given → read-only direct-table path.

    Model-driven steps are not performed here; the result carries ``evidence``
    (sample rows, source tables, primary keys, skipped checks) for the main flow.
    """
    blocked = _unavailable()
    if blocked:
        return blocked
    workspace = _workspace()
    config = _config()
    try:
        deliverable = dml_path or sql_file_path
        if not deliverable:
            # No explicit input at all: fall back to the workspace deliverable.
            found = _find_deliverable(workspace, "insert_*.sql")
            deliverable = str(found) if found else None
        text = _read_sql(deliverable, workspace) if deliverable else ""
        # Only an INSERT triggers the trial path; a DDL or SELECT falls through
        # to the read-only direct-table path.
        text = text or sql
        dml = text if rewrite.is_insert_sql(text) else ""
    except (OSError, UnicodeError, ValueError) as exc:
        return {**_skipped("invalid_sql_path"), "error": str(exc), "mock": True}

    quality = config.dataops_validate_quality
    if config.dataops_mock:
        return validate_data(
            text,
            sql_file_path=sql_file_path,
            target_table=target_table,
            partition_filter=partition_filter,
            sample_size=quality.sample_size,
            checks=list(quality.checks),
        )
    if not _endpoint(config):
        return _not_configured()

    client = _configured_client(quality)
    partition_date = default_partition_date(config.dataops_partition_offset_days)
    try:
        if dml:
            table = target_table or rewrite.extract_insert_target_table(dml) or _extract_target(dml)
            if not table:
                return {**_skipped("no_target_table"), "mock": False}
            ddl_sql = ddl or _find_ddl(workspace, table)
            return run_trial_validation(
                client,
                target_table=table,
                ddl_sql=ddl_sql,
                dml_sql=dml,
                temp_schema=config.dataops_temp_schema,
                partition_col=quality.partition_col,
                partition_date=partition_date,
                row_limit=rewrite.clamp_row_limit(quality.sample_size)
                if quality.sample_size > 0
                else 0,
                drop_before_create=config.dataops_drop_before_create,
                cleanup=not config.dataops_disable_temp_cleanup,
                **_quality_kwargs(config, table, quality),
            )
        direct_kwargs = _quality_kwargs(config, table="", quality=quality)
        direct_kwargs.pop("table_suffix", None)
        return run_direct_validation(
            client,
            target_table=target_table,
            sql=text,
            ddl_sql=ddl or (text if text.lstrip().upper().startswith("CREATE") else ""),
            fields=fields,
            partition_filter=partition_filter,
            partition_col=quality.partition_col,
            partition_date=partition_date,
            exclude_fields=quality.exclude_fields,
            semantic_client=_semantic_client(),
            **direct_kwargs,
        )
    except DataOpsError as exc:
        return {"ok": False, "skipped": False, "mock": False, "error": str(exc)}


@mcp.tool()
def dataops_reconcile_rows(
    source_sql: str,
    feature_table: str,
    key_columns: list[str] | None = None,
    fields: list[str] | None = None,
    partition_filter: str = "",
    sample_size: int | None = None,
) -> dict:
    """Execute a read-only reconciliation SELECT and compare it with the output.

    The main flow generates ``source_sql``; this tool only enforces the
    read-only whitelist, runs it, and compares deterministically.
    """
    blocked = _unavailable()
    if blocked:
        return blocked
    config = _config()
    if config.dataops_mock:
        return {**_skipped("dataops_mock_no_real_data"), "mock": True}
    if not _endpoint(config):
        return _not_configured()
    if not is_read_only_sql(source_sql):
        return {**_skipped("unsafe_source_sql"), "mock": False}
    if not is_safe_table_name(feature_table):
        return {**_skipped("invalid_table_name"), "mock": False}
    keys = tuple(str(item).strip() for item in (key_columns or []) if str(item).strip())
    selected = [str(item).strip() for item in (fields or []) if str(item).strip()]
    if any(not is_safe_column_name(name) for name in [*keys, *selected]):
        return {**_skipped("invalid_columns"), "mock": False}
    try:
        effective_filter = validate_partition_filter(partition_filter)
    except UnsafeIdentifierError as exc:
        return {**_skipped("invalid_partition_filter"), "error": str(exc), "mock": False}

    client = _client()
    try:
        source_rows = client.query(rewrite.expand_ctes_static(source_sql))
    except DataOpsError as exc:
        return {
            "ok": False,
            "skipped": False,
            "mock": False,
            "reason": "source_sql_failed",
            "error": str(exc),
        }
    quality = config.dataops_validate_quality
    limit = sample_size if sample_size is not None else quality.reconcile_sample_size
    feature_rows = capture_sample_rows(
        client,
        feature_table,
        list(dict.fromkeys([*keys, *selected])),
        partition_filter=effective_filter,
        limit=max(1, int(limit)),
    )
    comparisons = compare_rows(
        feature_rows,
        source_rows,
        fields=selected,
        key_columns=keys,
        relative_tolerance=quality.relative_tolerance,
        absolute_tolerance=quality.absolute_tolerance,
    )
    matched = sum(1 for item in comparisons if item.get("matched"))
    return {
        "ok": bool(comparisons) and matched == len(comparisons),
        "skipped": False,
        "mock": False,
        "source_sql": source_sql,
        "feature_rows": feature_rows,
        "source_rows": source_rows,
        "comparisons": comparisons,
        "matched_rows": matched,
        "compared_fields": sum(
            not f["missing"] for row in comparisons for f in row["fields"].values()
        ),
    }


@mcp.tool()
def dataops_build_report(
    evidence: dict | None = None,
    judgments: dict | None = None,
    target_table: str = "",
    mode: str = "trial",
    temp_table: str = "",
    partition_filter: str = "",
    primary_key_columns: list[str] | None = None,
) -> dict:
    """Render the fixed eleven-section report from evidence + main-flow judgements.

    ``judgments`` may contain ``common_sense`` / ``source_reconciliation``
    (flow notes), ``self_correct`` (``{ran, converged, rounds, message}``),
    ``conclusion`` (extra lines) and ``needs_manual_review``.
    """
    evidence = evidence or {}
    judgments = judgments or {}
    quality_check = {
        "ok": evidence.get("ok"),
        "warnings": evidence.get("warnings") or [],
        "violations": evidence.get("violations") or [],
        "details": evidence.get("details") or {},
        "table_metrics": evidence.get("table_metrics") or {},
        "sample_rows": evidence.get("sample_rows") or [],
        "check_examples": evidence.get("check_examples") or {},
        "sqls": evidence.get("sqls") or {},
        "skipped_checks": evidence.get("skipped_checks") or {},
        "failed_checks": evidence.get("failed_checks") or {},
        "flow_notes": judgments.get("flow_notes") or {},
        "checks": evidence.get("checks") or [],
        "sample_size": evidence.get("sample_size"),
    }
    data = {
        "mode": mode,
        "target_table": target_table,
        "temp_table": temp_table,
        "partition_filter": partition_filter,
        "primary_key_columns": primary_key_columns or evidence.get("primary_key_columns") or [],
        "checks": evidence.get("checks") or [],
        "correctness_checks": evidence.get("correctness_checks") or [],
        "quality_check": quality_check,
        "self_correct": judgments.get("self_correct") or {},
        "needs_manual_review": bool(judgments.get("needs_manual_review")),
        "persisted_report": judgments.get("persisted_report"),
    }
    markdown = render_fixed_report(data)
    if judgments.get("conclusion"):
        markdown += "\n\n" + str(judgments["conclusion"])

    persisted = None
    try:
        import hashlib
        import json

        runtime = _workspace() / ".runtime"
        runtime.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha1(
            json.dumps(evidence, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()[:12]
        path = runtime / f"data_quality_{digest}.json"
        path.write_text(
            json.dumps({**data, "markdown": markdown}, ensure_ascii=False, default=str, indent=2),
            encoding="utf-8",
        )
        persisted = str(path)
    except (OSError, TypeError, ValueError):
        persisted = None

    return {
        "ok": True,
        "skipped": False,
        "mock": False,
        "markdown": markdown,
        "persisted_report": persisted,
    }


@mcp.tool()
def verify_candidate(operation_id: str) -> dict:
    """Run delivery DDL/DML against isolated temporary tables without quality sampling."""
    from sqlglot.errors import SqlglotError

    from servers.common.validation.candidates import transact

    cfg = _config()
    if (
        not cfg.dataops_enabled
        or not cfg.sql_dataops_validation_enabled
        or cfg.dataops_mock
        or not _endpoint(cfg)
    ):
        return _skipped("real_validation_unavailable")
    client = _client()
    try:
        return transact(_workspace(), cfg, "verify", operation_id, client=client)
    except (ValueError, KeyError, OSError, SqlglotError, DataOpsError) as exc:
        return dict(
            ok=False,
            status="BLOCKED",
            error=str(exc),
            jobs=client.jobs,
            next="检查作业日志和 SQL，再重试验证",
        )


if __name__ == "__main__":
    mcp.run(transport="stdio")
