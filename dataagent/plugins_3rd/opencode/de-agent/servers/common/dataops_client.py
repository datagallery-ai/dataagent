"""Real DataOps transport and SQL orchestration.

The plugin talks to the official DataOps MCP over streamable HTTP.  Only two
generic tools are required: ``dataops_execute_sql`` and
``dataops_get_query_result`` (plus their integration equivalents).  Probe,
trial compute and data validation are composed locally from those primitives,
so the plugin never exposes arbitrary SQL execution to the model.

Mock mode remains the default; this module is the code path used when
``dataops.mock=false``.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
from datetime import date, timedelta
from typing import Any

import httpx
import sqlglot
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from sqlglot import exp

from servers.common.checks.dataops_examples import (
    capture_duplicate_keys,
    capture_sample_rows,
)
from servers.common.checks.dataops_quality import (
    QualityCheckConfig,
    build_check_context,
    build_quality_check_sqls,
    merge_checker_results,
    parse_checker_result,
    parse_ddl_column_types,
    render_metrics_table,
    render_table_metrics,
)
from servers.common.dataops import rewrite
from servers.common.dataops.evidence import build_evidence, extract_source_tables
from servers.common.dataops.log_utils import bound_error_excerpt, describe_exception

_QUERY_RE = re.compile(r"^\s*(?:SELECT|WITH)\b", re.IGNORECASE)


class DataOpsError(RuntimeError):
    """A DataOps transport or execution error."""


def _normalize(result: Any) -> dict[str, Any]:
    if getattr(result, "isError", False):
        return {"success": False, "error": _text(result) or "DataOps MCP call failed"}
    text = _text(result)
    if text:
        try:
            return {"success": True, "data": json.loads(text)}
        except ValueError:
            return {"success": True, "data": text}
    if hasattr(result, "model_dump"):
        try:
            return {"success": True, "data": result.model_dump()}
        except Exception:  # noqa: BLE001 - defensive third-party object
            pass
    return {"success": True, "data": str(result)}


def _text(result: Any) -> str | None:
    from mcp.types import TextContent

    content = getattr(result, "content", None)
    if isinstance(content, list):
        parts = [str(item.text) for item in content if isinstance(item, TextContent) and item.text]
        return "\n".join(parts) if parts else None
    if isinstance(content, TextContent):
        return content.text
    return None


async def _call_async(
    url: str, headers: dict[str, str], timeout: float, name: str, arguments: dict
) -> dict[str, Any]:
    # trust_env=False: the DataOps endpoint is an internal address; on Windows
    # httpx would otherwise pick up the system proxy from the registry and
    # route the request through it, surfacing as a gateway 504.
    async with httpx.AsyncClient(
        headers=headers, timeout=httpx.Timeout(timeout, read=timeout), trust_env=False
    ) as http_client:
        async with streamable_http_client(url, http_client=http_client) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(name, arguments)
    return _normalize(result)


def _run_coroutine(coro):
    """Run ``coro`` even when the calling thread already owns an event loop.

    FastMCP may invoke synchronous tools from inside its own loop; a nested
    ``asyncio.run`` / ``new_event_loop().run_until_complete`` then fails with
    "Cannot run the event loop while another loop is running".  A short-lived
    worker thread always starts with a clean loop.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    box: dict[str, Any] = {}

    def runner() -> None:
        try:
            box["value"] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001 - re-raised in the caller
            box["error"] = exc

    thread = threading.Thread(target=runner, name="dataops-mcp-call")
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box["value"]


def call_mcp(
    url: str,
    name: str,
    arguments: dict,
    *,
    authorization: str | None = None,
    timeout: float = 300.0,
) -> dict[str, Any]:
    """Synchronous bridge used by FastMCP's tool handlers."""
    if not url:
        return {"success": False, "error": "DataOps MCP URL is not configured"}
    headers = {"Authorization": authorization} if authorization else {}
    try:
        return _run_coroutine(_call_async(url, headers, timeout, name, arguments))
    except BaseExceptionGroup as exc:  # anyio task group wraps the real failure
        return {"success": False, "error": describe_exception(exc)}
    except Exception as exc:  # noqa: BLE001 - transport errors are data
        return {"success": False, "error": describe_exception(exc)}


class DataOpsClient:
    """Thin synchronous facade over the official DataOps MCP tools."""

    def __init__(
        self,
        *,
        url: str | None,
        integration_url: str | None = None,
        authorization: str | None = None,
        exec_user: str | None = None,
        timeout: float = 300.0,
        poll_interval: float = 5.0,
        integration: bool = False,
        poll_timeout: float = 1800.0,
    ) -> None:
        self.integration = integration
        self.jobs = []
        self.cleanup_ledger = None
        self.tracked_tables = []
        self.exclude_fields = ()
        self.sample_rows = 20
        self.key_candidates = []
        self.url = url or ""
        self.integration_url = integration_url or ""
        self.authorization = authorization
        # DataOps validates adhoctemp names as ``tmp_<exec_user>_<date>_<table>``.
        self.exec_user = _safe_segment(exec_user or "de_agent")
        self.timeout = timeout
        self.poll_interval = poll_interval
        self.poll_timeout = poll_timeout

    def _call(self, name: str, arguments: dict, *, integration: bool = False) -> dict:
        result = call_mcp(
            self.integration_url if integration else self.url,
            name,
            arguments,
            authorization=self.authorization,
            timeout=self.timeout,
        )
        if not result.get("success"):
            raise DataOpsError(str(result.get("error") or "DataOps MCP call failed"))
        data = result.get("data")
        return data if isinstance(data, dict) else {"data": data}

    def execute_sql(self, sql: str) -> str:
        # Spark_Sync rejects anything but a read query ("only support query
        # SQL"); DDL/DML must go through the Spark engine.
        if self.integration:
            data = self._call(
                "submit_job",
                {
                    "envelope": {
                        "command": sql,
                        "task_type": "sql_validate",
                        "timeout_sec": int(self.poll_timeout),
                    },
                    "allocation": {"resource_id": "dataops"},
                },
            )
            if not data.get("job_id"):
                raise DataOpsError(data.get("error") or "submit_job failed")
            return str(data["job_id"])
        engine = "Spark_Sync" if _QUERY_RE.match(sql or "") else "Spark"
        data = self._call(
            "dataops_execute_sql",
            {"sql": sql, "connectDatabase": engine, "sourceType": "Hive"},
        )
        job_id = data.get("queryJobId")
        if job_id is None:
            raise DataOpsError("DataOps execute_sql returned no queryJobId")
        return str(job_id)

    def get_result(self, job_id: str) -> dict[str, Any]:
        if self.integration:
            raw = self._call("poll_job", {"job_id": job_id})
            status = str(raw.get("status", "")).lower()
            if status not in {"completed", "failed", "cancelled", "timed_out", "error"}:
                return {"status": "Running"}
            collected = self._call("collect_job", {"job_id": job_id})
            success = (
                status == "completed"
                and str(collected.get("status", "completed")).lower() == "completed"
                and not collected.get("error")
            )
            return {
                **collected,
                "status": "Success" if success else "Failed",
                "errorLog": collected.get("error")
                or collected.get("message")
                or raw.get("error")
                or status,
            }
        return self._call("dataops_get_query_result", {"queryJobId": int(job_id)})

    def wait(self, job_id: str) -> dict[str, Any]:
        import time

        started = time.monotonic()
        while True:
            raw = self.get_result(job_id)
            status = str(raw.get("status") or "").strip()
            if status in {"Success", "Failed"}:
                return raw
            if status and status not in {"Running", "Pending", "Submitted"}:
                return raw
            if time.monotonic() - started > self.poll_timeout:
                if self.integration:
                    try:
                        self._call("cancel_job", {"job_id": job_id})
                    except DataOpsError:
                        self.jobs.append(dict(cancel_failed=job_id))
                raise DataOpsError(f"DataOps job {job_id} timed out after {self.poll_timeout}s")
            time.sleep(self.poll_interval)

    def query(self, sql: str) -> list[dict[str, Any]]:
        job_id = self.execute_sql(sql)
        job = {"id": job_id, "statement": sql.strip().split()[0], "status": "submitted"}
        self.jobs.append(job)
        try:
            raw = self.wait(job_id)
        except DataOpsError as exc:
            job.update(status="failed", error=bound_error_excerpt(str(exc), label="poll"))
            raise
        job["status"] = raw.get("status")
        if str(raw.get("status") or "").strip() != "Success":
            job["error"] = bound_error_excerpt(_failure_text(raw), label="dataops")
            raise DataOpsError(f"job={job_id}: " + job["error"])
        return _rows(raw)

    def probe_table(
        self,
        table: str,
        columns: list[str],
        *,
        partition_filter: str,
        sample_size: int = 5,
    ) -> dict[str, Any]:
        quoted = ", ".join(f"`{column}`" for column in columns)
        sql = (
            f"SELECT {quoted} FROM {table} WHERE {partition_filter} "
            f"LIMIT {max(1, min(int(sample_size), 50))}"
        )
        rows = self.query(sql)
        return {
            "ok": True,
            "mock": False,
            "table": table,
            "rows": rows,
            "row_count": len(rows),
            "sql": sql,
        }

    def track_table(self, table):
        """Register only validated scratch names before submitting their DDL."""
        from servers.common.session_paths import update_json

        if not rewrite.is_adhoctemp_temp_table(table):
            raise ValueError("invalid scratch table")
        self.tracked_tables.append(table)
        if self.cleanup_ledger:
            update_json(self.cleanup_ledger, {}, lambda d: d.update({table: self.exec_user}))

    def cleanup_table(self, table):
        from servers.common.session_paths import update_json

        self.query(rewrite.drop_sql(table))
        if self.cleanup_ledger:
            update_json(self.cleanup_ledger, {}, lambda d: d.pop(table, None))

    def trial_compute(
        self,
        *,
        target_table: str,
        ddl_sql: str,
        dml_sql: str,
        temp_schema: str,
        partition_col: str,
        partition_date: str,
        row_limit: int,
        sample_size: int,
        checks: list[str],
        drop_before_create: bool,
        cleanup: bool,
        correctness_checks: list[str] | None = None,
        primary_key_columns: tuple[str, ...] = (),
        count_fields: frozenset[str] = frozenset(),
        thresholds: dict[str, float] | None = None,
        ratio_fields: frozenset[str] = frozenset(),
        ratio_field_patterns: tuple[str, ...] | None = None,
        count_field_patterns: tuple[str, ...] | None = None,
        negative_exclude_patterns: tuple[str, ...] | None = None,
        quality_enabled: bool = True,
        table_suffix: str = "",
    ) -> dict[str, Any]:
        temp_table = _temp_table_name(
            temp_schema, target_table, partition_date, self.exec_user, table_suffix
        )
        ddl = _create_as_internal_table(ddl_sql)
        # Quality chain: collapse pt_d ranges to one day (DataOps does not
        # expand scheduler macros, so a range would filter the source to empty).
        dml = rewrite.collapse_pt_d_range(_inline_ctes(dml_sql), partition_date)
        dml = _replace_partition(dml, partition_col, partition_date)
        dml = rewrite.limit_insert_rows(dml, row_limit)
        try:
            ddl, dml = rewrite.scratch_pair(ddl, dml, target_table, temp_table)
            partition_filter = rewrite.static_partition(dml)
        except (ValueError, sqlglot.errors.SqlglotError) as exc:
            raise DataOpsError(f"未提交试算，临时表校验失败: {exc}") from exc
        if drop_before_create:
            # DataOps rejects ``DROP TABLE IF EXISTS`` on a table that never
            # existed (cross-environment check), which is the normal first run.
            try:
                self.query(_drop_sql(temp_table))
            except DataOpsError:
                pass
        self.track_table(temp_table)
        try:
            self.query(ddl)
            self.query(dml)
            column_types = parse_ddl_column_types(ddl_sql)
            projection = rewrite.extract_fields_from_insert_sql(dml_sql, frozenset()) or list(
                column_types
            )
            primary_key_columns = self.resolve_keys(projection, primary_key_columns)
            column_types = {
                name: column_types.get(name, "")
                for name in projection
                if name.lower() not in self.exclude_fields
            }
            quality = self.run_quality(
                temp_table,
                column_types,
                partition_filter_expr=partition_filter,
                partition_col=partition_col,
                partition_date=partition_date,
                sample_size=sample_size,
                checks=checks,
                correctness_checks=correctness_checks,
                primary_key_columns=primary_key_columns,
                count_fields=count_fields,
                thresholds=thresholds,
                ratio_fields=ratio_fields,
                ratio_field_patterns=ratio_field_patterns,
                count_field_patterns=count_field_patterns,
                negative_exclude_patterns=negative_exclude_patterns,
                quality_enabled=quality_enabled,
            )
            quality.update(
                partition_filter=partition_filter,
                primary_key_columns=list(primary_key_columns),
                row_limit=row_limit,
            )
            sample_rows = capture_sample_rows(
                self,
                temp_table,
                list(dict.fromkeys([*primary_key_columns, *column_types])),
                limit=self.sample_rows,
                partition_filter=partition_filter,
            )
            duplicate_keys = capture_duplicate_keys(
                self,
                temp_table,
                primary_key_columns,
                partition_filter=partition_filter,
            )
        finally:
            if cleanup:
                try:
                    self.cleanup_table(temp_table)
                except DataOpsError:
                    self.jobs.append(dict(cleanup_failed=temp_table))
        evidence = build_evidence(
            quality_check=quality,
            sample_rows=sample_rows,
            duplicate_keys=duplicate_keys,
            source_tables=extract_source_tables(dml_sql, target_table=target_table),
            primary_key_columns=primary_key_columns,
            checks=checks,
            correctness_checks=correctness_checks,
        )
        return {
            "jobs": self.jobs,
            "passed": True,
            "skipped": False,
            "reason": None,
            "mock": False,
            "target_table": target_table,
            "temp_table": temp_table,
            "quality_check": quality,
            "evidence": evidence,
        }

    def validate_data(
        self,
        *,
        sql: str,
        target_table: str,
        ddl_sql: str,
        partition_filter: str,
        partition_col: str,
        partition_date: str,
        sample_size: int,
        checks: list[str],
        correctness_checks: list[str] | None = None,
        primary_key_columns: tuple[str, ...] = (),
        count_fields: frozenset[str] = frozenset(),
        thresholds: dict[str, float] | None = None,
        ratio_fields: frozenset[str] = frozenset(),
        ratio_field_patterns: tuple[str, ...] | None = None,
        count_field_patterns: tuple[str, ...] | None = None,
        negative_exclude_patterns: tuple[str, ...] | None = None,
        quality_enabled: bool = True,
    ) -> dict[str, Any]:
        table = target_table or _extract_target(sql) or ""
        if not table:
            return {"ok": False, "skipped": True, "reason": "no_target_table", "mock": False}
        column_types = parse_ddl_column_types(ddl_sql or sql)
        if not column_types:
            column_types = {name: "" for name in _insert_aliases(sql)}
        quality = self.run_quality(
            table,
            column_types,
            partition_col=partition_col,
            partition_date=partition_date,
            partition_filter_expr=partition_filter or None,
            sample_size=sample_size,
            checks=checks,
            correctness_checks=correctness_checks,
            primary_key_columns=primary_key_columns,
            count_fields=count_fields,
            thresholds=thresholds,
            ratio_fields=ratio_fields,
            ratio_field_patterns=ratio_field_patterns,
            count_field_patterns=count_field_patterns,
            negative_exclude_patterns=negative_exclude_patterns,
            quality_enabled=quality_enabled,
        )
        effective_filter = partition_filter or f"{partition_col} = '{partition_date}'"
        sample_rows = capture_sample_rows(
            self, table, list(column_types), partition_filter=effective_filter
        )
        duplicate_keys = capture_duplicate_keys(
            self, table, primary_key_columns, partition_filter=effective_filter
        )
        evidence = build_evidence(
            quality_check=quality,
            sample_rows=sample_rows,
            duplicate_keys=duplicate_keys,
            source_tables=extract_source_tables(sql, target_table=table),
            primary_key_columns=primary_key_columns,
            checks=checks,
            correctness_checks=correctness_checks,
        )
        return {
            "ok": quality["ok"],
            "skipped": False,
            "reason": None,
            "mock": False,
            "target_table": table,
            "field_source": "ddl" if parse_ddl_column_types(ddl_sql or sql) else "dml",
            "fields": list(column_types),
            **quality,
            "evidence": evidence,
            "markdown": quality.get("markdown", ""),
        }

    def resolve_keys(self, columns, fallback):
        available = {n.lower(): n for n in columns}
        for keys in [*self.key_candidates, fallback]:
            if keys and all(k.lower() in available for k in keys):
                return tuple(available[k.lower()] for k in keys)
        return ()

    def run_quality(
        self,
        table: str,
        column_types: dict[str, str],
        *,
        partition_col: str,
        partition_date: str,
        partition_filter_expr: str | None = None,
        sample_size: int,
        checks: list[str],
        correctness_checks: list[str] | None = None,
        primary_key_columns: tuple[str, ...] = (),
        count_fields: frozenset[str] = frozenset(),
        thresholds: dict[str, float] | None = None,
        ratio_fields: frozenset[str] = frozenset(),
        ratio_field_patterns: tuple[str, ...] | None = None,
        count_field_patterns: tuple[str, ...] | None = None,
        negative_exclude_patterns: tuple[str, ...] | None = None,
        quality_enabled: bool = True,
    ) -> dict[str, Any]:
        if not quality_enabled:
            return {
                "ok": None,
                "warnings": [],
                "violations": [],
                "details": {},
                "table_metrics": {},
                "metrics_computed": False,
                "sample_size": sample_size,
                "checks": [],
                "sqls": {},
                "check_examples": {},
                "skipped_checks": {"quality_check": "质量校验已禁用"},
                "failed_checks": {},
            }
        fields = list(column_types)
        config = QualityCheckConfig(
            sample_size=sample_size,
            checks=tuple(checks),
            correctness_checks=(
                tuple(correctness_checks)
                if correctness_checks is not None
                else QualityCheckConfig.correctness_checks
            ),
            thresholds=dict(thresholds or {}),
            ratio_fields=ratio_fields,
            ratio_field_patterns=(
                tuple(ratio_field_patterns)
                if ratio_field_patterns is not None
                else QualityCheckConfig.ratio_field_patterns
            ),
            primary_key_columns=tuple(primary_key_columns),
            count_fields=count_fields,
            count_field_patterns=(
                tuple(count_field_patterns)
                if count_field_patterns is not None
                else QualityCheckConfig.count_field_patterns
            ),
            negative_exclude_patterns=(
                tuple(negative_exclude_patterns)
                if negative_exclude_patterns is not None
                else QualityCheckConfig.negative_exclude_patterns
            ),
        )
        ctx = build_check_context(
            table,
            fields,
            config=config,
            partition_col=partition_col,
            partition_date=partition_date,
            partition_filter_expr=partition_filter_expr,
            column_types=column_types,
        )
        statements = build_quality_check_sqls(ctx)
        parsed: list[tuple[str, dict[str, Any]]] = []
        failed_checks: dict[str, str] = {}
        from concurrent.futures import ThreadPoolExecutor

        def execute(item):
            try:
                rows = self.query(item[1])
                if not rows or not rows[0]:
                    raise DataOpsError("没有可用的指标结果")
                return rows
            except DataOpsError as exc:
                return exc

        with ThreadPoolExecutor(max_workers=6) as pool:
            outputs = list(pool.map(execute, statements))
        for (name, sql), output in zip(statements, outputs):
            checker = next(item for item in ctx.checkers if item.name == name)
            try:
                if isinstance(output, Exception):
                    raise output
                rows = output
            except DataOpsError as exc:
                failed_checks[name] = bound_error_excerpt(str(exc), label=name)
                parsed.append(
                    (
                        name,
                        parse_checker_result(
                            {"data": [], "error": str(exc)}, checker, fields, config, ctx
                        ),
                    )
                )
                continue
            values = parse_checker_result({"data": rows}, checker, fields, config, ctx)
            if not any(
                metric is not None for metric in values.get("table_metrics", {}).values()
            ) and not any(
                metric is not None
                for metrics in values.get("details", {}).values()
                for metric in metrics.values()
            ):
                failed_checks[name] = "缺少有效指标值"
            parsed.append((name, values))
        merged = merge_checker_results(parsed, fields, config, ctx.checkers)
        produced = {name for name, _sql in statements}
        skipped_checks: dict[str, str] = {}
        for checker in ctx.checkers:
            if checker.name in produced:
                continue
            if checker.name == "pk_duplicate_rate":
                skipped_checks[checker.name] = "未提供主键列"
            elif checker.name == "negative_count":
                skipped_checks[checker.name] = "未识别到计数型字段"
            else:
                skipped_checks[checker.name] = "不适用"
        check_examples: dict[str, str] = {}
        for name in produced:
            if name in {"row_count", "pk_duplicate_rate"}:
                value = merged["table_metrics"].get(name)
                check_examples[name] = "未取到值" if value is None else str(value)
                continue
            values = [
                f"{field}={metrics.get(name)}"
                for field, metrics in merged["details"].items()
                if isinstance(metrics, dict) and metrics.get(name) is not None
            ]
            if values:
                check_examples[name] = "；".join(values)
        if merged["table_metrics"].get("row_count") == 0:
            merged["violations"].append(
                dict(
                    rule="empty_table",
                    severity="error",
                    field="",
                    message="当前检查范围内没有数据",
                    evidence={"row_count": 0},
                    suggestion="检查分区、过滤和关联条件",
                )
            )
            merged["warnings"].append("空表，字段指标无效")
        computed = bool(produced - set(failed_checks))
        return {
            **merged,
            "ok": computed and not failed_checks and not merged["warnings"],
            "partial": bool(failed_checks) or not computed,
            "metrics_computed": computed,
            "sample_size": sample_size,
            "checks": [name for name, _ in statements],
            "sqls": {name: sql for name, sql in statements},
            "check_examples": check_examples,
            "skipped_checks": skipped_checks,
            "failed_checks": failed_checks,
            "markdown": "\n\n".join(
                part
                for part in (
                    render_metrics_table(merged["details"], merged["warnings"]),
                    render_table_metrics(merged["table_metrics"]),
                )
                if part
            ),
        }


def _failure_text(raw: dict[str, Any]) -> str:
    return str(
        raw.get("errorLog") or raw.get("message") or raw.get("status") or "DataOps job failed"
    )


def _rows(raw: dict[str, Any]) -> list[dict[str, Any]]:
    payload = raw.get("data")
    if isinstance(payload, dict):
        if isinstance(payload.get("rows"), list):
            headers = payload.get("headers") or []
            values = payload["rows"]
        else:
            # Real DataOps payload:
            # {"queryResultColumns": [{"title": "a"}, ...], "data": [["1", ...]]}
            columns = payload.get("queryResultColumns")
            values = payload.get("data")
            headers = [
                str(column.get("title") or "") if isinstance(column, dict) else str(column)
                for column in (columns or [])
            ]
        if isinstance(values, list):
            rows = []
            for values_row in values:
                if isinstance(values_row, dict):
                    rows.append(values_row)
                elif isinstance(values_row, list):
                    rows.append(
                        {
                            headers[index]
                            if index < len(headers) and headers[index]
                            else f"c{index}": value
                            for index, value in enumerate(values_row)
                        }
                    )
            return rows
    if isinstance(payload, list):
        return [item if isinstance(item, dict) else {"value": item} for item in payload]
    if payload is None:
        return []
    return [{"value": payload}]


def _extract_target(sql: str) -> str | None:
    return rewrite.extract_target(sql)


def _replace_target(sql: str, new_table: str) -> str:
    return rewrite.replace_target(sql, new_table)


def _replace_partition(sql: str, partition_col: str, partition_date: str) -> str:
    return rewrite.replace_partition(sql, partition_col, partition_date)


def _limit_insert(sql: str, limit: int) -> str:
    return rewrite.limit_insert_rows(sql, limit)


def _drop_sql(table: str) -> str:
    return rewrite.drop_sql(table)


def _safe_segment(value: str) -> str:
    return rewrite.safe_segment(value)


def _temp_table_name(
    schema: str,
    target_table: str,
    partition_date: str,
    user: str = "de_agent",
    suffix: str = "",
) -> str:
    return rewrite.temp_table_name(schema, target_table, partition_date, user, suffix)


def _inline_ctes(sql: str) -> str:
    """Rewrite ``WITH`` CTEs as derived tables.

    DataOps AdHoc resolves every ``FROM`` name as a physical table, so a CTE
    reference fails with ``table(s) agapdw.<cte> do not exist``.  The delivered
    DML keeps its CTEs (see the ``sql-rules`` skill); only the trial copy is
    flattened.  Unparsable SQL is returned unchanged.
    """
    try:
        tree = sqlglot.parse_one(sql or "", read="hive")
    except Exception:  # noqa: BLE001 - best-effort rewrite
        return sql
    with_ = tree.args.get("with_")
    if not isinstance(with_, exp.With) or not with_.expressions:
        return sql
    resolved: dict[str, exp.Expression] = {}
    for cte in with_.expressions:
        name = cte.alias_or_name
        body = cte.this.copy()
        for previous, select in resolved.items():
            body = _replace_cte_refs(body, previous, select)
        resolved[name] = body
    for name, select in resolved.items():
        tree = _replace_cte_refs(tree, name, select)
    tree.args.pop("with_", None)
    tree.set("with", None)
    return tree.sql(dialect="hive")


def _replace_cte_refs(node: exp.Expression, name: str, select: exp.Expression):
    """Replace bare ``FROM <name>`` references with ``(SELECT ...) AS <name>``."""

    def replace(child: exp.Expression) -> exp.Expression:
        if (
            isinstance(child, exp.Table)
            and not child.db
            and not child.catalog
            and child.name.lower() == name.lower()
        ):
            # Keep the original reference's alias (``FROM cte u`` must become
            # ``FROM (...) AS u``, not ``AS cte``).
            alias = child.alias_or_name
            return exp.Subquery(
                this=select.copy(),
                alias=exp.TableAlias(this=exp.to_identifier(alias)),
            )
        return child

    return node.transform(replace)


def _create_as_internal_table(ddl_sql: str) -> str:
    return rewrite.create_as_internal_table(ddl_sql)


def _insert_aliases(sql: str) -> list[str]:
    return rewrite.insert_aliases(sql)


def default_partition_date(offset_days: int = 7) -> str:
    return f"{date.today() - timedelta(days=offset_days):%Y%m%d}"
