# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# ============================================================================
"""Execute a multi-table validation plan against DataOps.

The units run in topological order. A unit that has consumers only runs its
DDL: the syntax-check chain reads a partition one year ahead and therefore
never sees rows, so the upstream DML cannot change the downstream result.

Nothing here calls a model. The submit path rewrites source tables into
scratch tables and must stay deterministic.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from utils.sql_temp_names import last_identifier_segment, temp_table_name_for
from utils.sql_validation_plan import Plan, Unit
from utils.sql_validation_rewrite import (
    check_rewrite_complete,
    is_scheduler_date_macro,
    is_temp_table,
    partition_predicates,
    rewrite_create_target,
    rewrite_dml_target,
    rewrite_source_references,
)

logger = logging.getLogger(__name__)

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
    user_account: str,
    partition_date: str,
    table_suffix: str,
    namespace: str = "",
    scratch_tables: dict[str, str] | None = None,
) -> dict[str, dict[str, str]]:
    """Map each unit to the scratch tables its sources should read.

    Only units that another unit in this plan produces are rewritten. A source
    that exists in production is left alone.

    ``scratch_tables`` is the per-round mapping from unit id to the exact
    scratch table that unit writes. Passing it guarantees that downstream
    references, DDL targets, DML targets and cleanup all use one name.
    """
    produced = {unit.target_table.lower(): unit for unit in plan.units.values()}
    replacements: dict[str, dict[str, str]] = {}
    for unit in plan.units.values():
        mapping: dict[str, str] = {}
        for source in plan.units[unit.id].upstream:
            upstream = produced.get(plan.units[source].target_table.lower())
            if upstream is None:
                continue
            if scratch_tables is not None and source in scratch_tables:
                name = scratch_tables[source]
            else:
                name = temp_table_name_for(
                    upstream.target_table,
                    user_account=user_account,
                    partition_date=partition_date,
                    table_suffix=table_suffix,
                    namespace=namespace,
                )
            full = upstream.target_table.lower()
            last = last_identifier_segment(upstream.target_table).lower()
            mapping[full] = name
            if last:
                mapping[last] = name
        replacements[unit.id] = mapping
    return replacements


def rewrite_unit_artifacts(
    unit: Unit,
    *,
    replacements: dict[str, str],
    partition_date: str,
    partition_columns: dict[str, set[str]] | None = None,
    scratch_table: str = "",
) -> tuple[dict[str, str], list[dict[str, str]], list[str]]:
    """Rewrite one unit's DDL and DML to run against scratch tables.

    Returns the rewritten artifacts (``{"ddl": ..., "dml": ...}``), the
    applied rewrites and any problems that make the rewrite unsafe.

    When ``scratch_table`` is given, the DDL's CREATE target is rewritten to
    it as well. The submit side only recognizes ``CREATE TABLE x (...)`` and
    would otherwise run a CTAS / ``CREATE TABLE ... LIKE`` against the real
    production table.
    """
    problems: list[str] = []
    rewritten: list[dict[str, str]] = []

    # The partition check reads the original source names, so it has to run
    # before the rewrite turns them into scratch table names.
    for sql in (unit.ddl_sql or "", unit.dml_sql or ""):
        if not sql:
            continue
        for problem in _check_partition_alignment(
            sql,
            replacements=replacements,
            partition_date=partition_date,
            partition_columns=partition_columns,
        ):
            if problem not in problems:
                problems.append(problem)

    ddl = unit.ddl_sql or ""
    if ddl and replacements:
        ddl, applied = rewrite_source_references(ddl, replacements=replacements)
        rewritten.extend(
            {"file": "ddl", "from": item.original, "to": item.replacement} for item in applied
        )
    if ddl and scratch_table:
        ddl, applied = rewrite_create_target(ddl, target_table=scratch_table)
        rewritten.extend(
            {"file": "ddl", "from": item.original, "to": item.replacement} for item in applied
        )

    dml = unit.dml_sql or ""
    if dml and replacements:
        dml, applied = rewrite_source_references(dml, replacements=replacements)
        rewritten.extend(
            {"file": "dml", "from": item.original, "to": item.replacement} for item in applied
        )
    if dml and scratch_table:
        dml, applied = rewrite_dml_target(dml, target_table=scratch_table)
        rewritten.extend(
            {"file": "dml", "from": item.original, "to": item.replacement} for item in applied
        )

    forbidden = set(replacements)
    for kind, sql in (("ddl", ddl), ("dml", dml)):
        if not sql:
            continue
        found = check_rewrite_complete(sql, forbidden_sources=forbidden)
        problems.extend(f"{kind}: {item}" for item in found)

    return {"ddl": ddl, "dml": dml}, rewritten, problems


def rewrite_unit_sql(
    unit: Unit,
    *,
    replacements: dict[str, str],
    partition_date: str,
    partition_columns: dict[str, set[str]] | None = None,
    scratch_table: str = "",
) -> tuple[str, list[dict[str, str]], list[str]]:
    """Rewrite one unit's SQL, returning the DML (or DDL if there is no DML)."""
    artifacts, rewritten, problems = rewrite_unit_artifacts(
        unit,
        replacements=replacements,
        partition_date=partition_date,
        partition_columns=partition_columns,
        scratch_table=scratch_table,
    )
    return artifacts["dml"] or artifacts["ddl"], rewritten, problems


def _partition_columns_for(
    partition_columns: dict[str, set[str]] | None, source_name: str
) -> set[str] | None:
    """Look up the partition columns for one rewritten source table."""
    if partition_columns is None:
        return None
    normalized = {
        str(key).strip().strip("`").lower(): {str(col).lower() for col in value}
        for key, value in partition_columns.items()
    }
    key = str(source_name).strip().strip("`").lower()
    if key in normalized:
        return normalized[key]
    last = last_identifier_segment(key).lower()
    if last in normalized:
        return normalized[last]
    return set()


def _check_partition_alignment(
    sql: str,
    *,
    replacements: dict[str, str],
    partition_date: str,
    partition_columns: dict[str, set[str]] | None = None,
) -> list[str]:
    """Check that the downstream reads the partition the upstream writes.

    A downstream filter that names a different partition would read an empty
    set even though the syntax is valid, so the mismatch is reported instead
    of being papered over.

    Only predicates on an actual partition column are compared. The upstream
    DDL supplies the partition column names; without them, conventional
    partition column names are used. Business filters such as
    ``status = 'A'`` or ``is_deleted = 0`` are not partition predicates.

    A downstream filter written as ``$date`` reads the same partition the
    upstream writes, because both sides are submitted with the run's single
    partition date. It is therefore not a mismatch.
    """
    notes: list[str] = []
    if not sql or not replacements:
        return notes

    # When the mapping contains fully-qualified keys, only those are checked.
    # Iterating the legacy last-segment aliases as well would match an
    # unrelated table with the same last segment in another database.
    source_names = [name for name in replacements if "." in name] or list(replacements)
    for source_name in source_names:
        filters = partition_predicates(
            sql,
            source_name,
            partition_columns=_partition_columns_for(partition_columns, source_name),
        )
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
    user_account: str,
    partition_date: str,
    table_suffix: str,
    namespace: str = "",
) -> str:
    """Return the scratch table one unit's statement writes to."""
    return temp_table_name_for(
        unit.target_table,
        user_account=user_account,
        partition_date=partition_date,
        table_suffix=table_suffix,
        namespace=namespace,
    )


def scratch_tables_for_plan(
    plan: Plan,
    *,
    user_account: str,
    partition_date: str,
    table_suffix: str,
    namespace: str = "",
) -> dict[str, str]:
    """Build the per-unit scratch table mapping for one validation round."""
    names: dict[str, str] = {}
    for unit_id in plan.order:
        unit = plan.units[unit_id]
        if not unit.target_table:
            continue
        names[unit_id] = scratch_table_for(
            unit,
            user_account=user_account,
            partition_date=partition_date,
            table_suffix=table_suffix,
            namespace=namespace,
        )
    return names


def scratch_tables_to_clean(
    plan: Plan,
    *,
    user_account: str,
    partition_date: str,
    table_suffix: str,
    namespace: str = "",
    scratch_tables: dict[str, str] | None = None,
) -> list[str]:
    """Return every scratch table the plan created, in reverse topological order.

    Reverse order drops the downstream tables first, so a consumer never sees
    its source disappear while it is still running.
    """
    names: list[str] = []
    for unit_id in reversed(plan.order):
        unit = plan.units[unit_id]
        if not unit.target_table:
            continue
        if scratch_tables is not None and unit_id in scratch_tables:
            name = scratch_tables[unit_id]
        else:
            name = temp_table_name_for(
                unit.target_table,
                user_account=user_account,
                partition_date=partition_date,
                table_suffix=table_suffix,
                namespace=namespace,
            )
        if is_temp_table(name) and name not in names:
            names.append(name)
    return names
