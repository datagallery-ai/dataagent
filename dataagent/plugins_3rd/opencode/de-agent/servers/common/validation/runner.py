"""Execute a multi-table validation plan against DataOps.

The units run in topological order.  Every unit runs its DDL *and* its DML:
the CodeAgent trial reads a partition that already has data and runs quality
checks, so a schema-only upstream would leave its consumer reading an empty
table and the consumer's quality checks would fail for the wrong reason.

Nothing here calls a model. The submit path rewrites source tables into
scratch tables and must stay deterministic.  The DataOps calls themselves live
in the server layer, which passes a ``run_unit`` callable in.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from servers.common.dataops.rewrite import is_adhoctemp_temp_table, temp_table_name
from servers.common.validation.plan import Plan, Unit
from servers.common.validation.rewrite import (
    check_rewrite_complete,
    is_scheduler_date_macro,
    partition_predicates,
    rewrite_source_references,
)

#: Status of one unit inside a plan run.
STATUS_PASSED = "PASS"
STATUS_FAILED = "BLOCKED"
STATUS_NOT_EXECUTED = "NOT_EXECUTED"


@dataclass
class UnitOutcome:
    """What happened to one unit."""

    id: str
    target_table: str
    mode: str
    status: str
    note: str = ""
    upstream: list[str] = field(default_factory=list)
    scratch_table: str = ""
    rewrites: list[dict[str, str]] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize for the plan report."""
        return {
            "id": self.id,
            "target_table": self.target_table,
            "mode": self.mode,
            "status": self.status,
            "note": self.note,
            "upstream": list(self.upstream),
            "scratch_table": self.scratch_table,
            "rewrites": list(self.rewrites),
            "detail": dict(self.detail),
        }


@dataclass
class PlanOutcome:
    """The result of running a whole plan."""

    status: str
    units: list[UnitOutcome] = field(default_factory=list)
    summary: str = ""
    decisions_required: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize for the plan report."""
        return {
            "status": self.status,
            "summary": self.summary,
            "units": [unit.to_dict() for unit in self.units],
            "decisions_required": list(self.decisions_required),
        }


def build_source_replacements(
    plan: Plan,
    *,
    temp_schema: str,
    user_account: str,
    partition_date: str,
    table_suffix: str,
) -> dict[str, dict[str, str]]:
    """Map each unit to the scratch tables its sources should read.

    Only units that another unit in this plan produces are rewritten. A source
    that exists in production is left alone.
    """
    replacements: dict[str, dict[str, str]] = {}
    for unit in plan.units.values():
        mapping: dict[str, str] = {}
        for upstream_id in unit.upstream:
            upstream = plan.units.get(upstream_id)
            if upstream is None:
                continue
            mapping[upstream.target_table.rsplit(".", 1)[-1]] = scratch_table_for(
                upstream,
                temp_schema=temp_schema,
                user_account=user_account,
                partition_date=partition_date,
                table_suffix=table_suffix,
            )
        replacements[unit.id] = mapping
    return replacements


def rewrite_unit_sql(
    unit: Unit,
    *,
    replacements: dict[str, str],
    partition_date: str,
) -> tuple[str, str, list[dict[str, str]], list[str]]:
    """Rewrite one unit's SQL to run against scratch tables.

    Returns ``(ddl, dml, applied, problems)``.  A non-empty ``problems`` list
    means the rewrite is unsafe and the unit must not be submitted.
    """
    problems: list[str] = []
    rewritten: list[dict[str, str]] = []

    # The partition check reads the original source names, so it has to run
    # before the rewrite turns them into scratch table names.
    problems.extend(
        _check_partition_alignment(
            unit.dml_sql or "", replacements=replacements, partition_date=partition_date
        )
    )

    ddl = unit.ddl_sql
    if ddl and replacements:
        ddl, applied = rewrite_source_references(ddl, replacements=replacements)
        rewritten.extend(
            {"file": "ddl", "from": item.original, "to": item.replacement} for item in applied
        )

    dml = unit.dml_sql or ""
    if dml and replacements:
        dml, applied = rewrite_source_references(dml, replacements=replacements)
        rewritten.extend(
            {"file": "dml", "from": item.original, "to": item.replacement} for item in applied
        )

    forbidden = set(replacements)
    for kind, sql in (("ddl", ddl), ("dml", dml)):
        if not sql:
            continue
        found = check_rewrite_complete(sql, forbidden_sources=forbidden)
        problems.extend(f"{kind}: {item}" for item in found)

    return ddl, dml, rewritten, problems


def _check_partition_alignment(
    sql: str,
    *,
    replacements: dict[str, str],
    partition_date: str,
) -> list[str]:
    """Check that the downstream reads the partition the upstream writes.

    A downstream filter that names a different partition would read an empty
    set even though the syntax is valid, so the mismatch is reported instead
    of being papered over.

    A downstream filter written as ``$date`` reads the same partition the
    upstream writes, because both sides are submitted with the run's single
    partition date. It is therefore not a mismatch.
    """
    notes: list[str] = []
    if not sql or not replacements:
        return notes

    for source_name in replacements:
        filters = partition_predicates(sql, source_name)
        if not filters:
            continue
        for column, value in filters.items():
            if is_scheduler_date_macro(value):
                continue
            if value != partition_date:
                notes.append(
                    f"下游读的分区与上游写入的分区不一致"
                    f"（读 `{column}='{value}'` / 写 `{partition_date}`）"
                )
    return notes


def scratch_table_for(
    unit: Unit,
    *,
    temp_schema: str,
    user_account: str,
    partition_date: str,
    table_suffix: str,
) -> str:
    """Return the scratch table one unit's statement writes to.

    This must match ``DataOpsClient.trial_compute``'s internal naming exactly,
    otherwise a consumer would read a table the producer never wrote.
    """
    return temp_table_name(
        temp_schema,
        unit.target_table,
        partition_date,
        user_account,
        table_suffix,
    )


def scratch_tables_to_clean(
    plan: Plan,
    *,
    temp_schema: str,
    user_account: str,
    partition_date: str,
    table_suffix: str,
) -> list[str]:
    """Return every scratch table the plan created, in reverse topological order.

    Reverse order drops the downstream tables first, so a consumer never sees
    its source disappear while it is still running.  Every name passes the
    ``adhoctemp.tmp_*`` safety gate.
    """
    names: list[str] = []
    for unit_id in reversed(plan.order):
        unit = plan.units[unit_id]
        if not unit.target_table:
            continue
        name = scratch_table_for(
            unit,
            temp_schema=temp_schema,
            user_account=user_account,
            partition_date=partition_date,
            table_suffix=table_suffix,
        )
        if is_adhoctemp_temp_table(name):
            names.append(name)
    return names


def run_plan(
    plan: Plan,
    *,
    replacements: dict[str, dict[str, str]],
    temp_schema: str,
    user_account: str,
    partition_date: str,
    table_suffix: str = "",
    run_unit: Callable[[Unit, str, str], dict[str, Any]],
) -> PlanOutcome:
    """Run every unit in topological order, stopping at the first failure.

    ``run_unit(unit, ddl, dml)`` performs the DataOps call and returns a dict
    with at least ``status`` (``PASS`` / ``BLOCKED``) and, optionally, a
    ``note``.  A unit that cannot be rewritten is not executed.
    """
    outcome = PlanOutcome(status=STATUS_PASSED)
    failed = False
    for unit_id in plan.order:
        unit = plan.units[unit_id]
        if failed:
            outcome.units.append(
                UnitOutcome(
                    id=unit.id,
                    target_table=unit.target_table,
                    mode=unit.mode,
                    status=STATUS_NOT_EXECUTED,
                    note="上游单元失败，未执行",
                    upstream=list(unit.upstream),
                )
            )
            continue

        ddl, dml, applied, problems = rewrite_unit_sql(
            unit,
            replacements=replacements.get(unit_id, {}),
            partition_date=partition_date,
        )
        scratch = scratch_table_for(
            unit,
            temp_schema=temp_schema,
            user_account=user_account,
            partition_date=partition_date,
            table_suffix=table_suffix,
        )
        if problems:
            failed = True
            outcome.units.append(
                UnitOutcome(
                    id=unit.id,
                    target_table=unit.target_table,
                    mode=unit.mode,
                    status=STATUS_FAILED,
                    note="；".join(problems),
                    upstream=list(unit.upstream),
                    rewrites=applied,
                )
            )
            continue

        detail = run_unit(unit, ddl, dml)
        status = str(detail.get("status") or STATUS_FAILED)
        if status != STATUS_PASSED:
            failed = True
        outcome.units.append(
            UnitOutcome(
                id=unit.id,
                target_table=unit.target_table,
                mode=unit.mode,
                status=status,
                note=str(detail.get("note") or unit.note or ""),
                upstream=list(unit.upstream),
                scratch_table=scratch,
                rewrites=applied,
                detail=detail,
            )
        )
    if failed:
        outcome.status = STATUS_FAILED
    outcome.summary = _summary(outcome)
    return outcome


def _summary(outcome: PlanOutcome) -> str:
    """Render a one-line summary for the plan report."""
    passed = sum(1 for unit in outcome.units if unit.status == STATUS_PASSED)
    total = len(outcome.units)
    if outcome.status == STATUS_PASSED:
        return f"多表链式校验通过：{passed}/{total} 个交付单元通过"
    failed = [unit.id for unit in outcome.units if unit.status == STATUS_FAILED]
    return f"多表链式校验未通过：{passed}/{total} 通过，失败单元：{', '.join(failed)}"
