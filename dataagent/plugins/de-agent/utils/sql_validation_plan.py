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
"""Build the validation plan for multi-table SQL deliveries.

A "plan" is the set of DDL/DML pairs in one session's workspace, paired by
target table, plus the dependency edges between them. The plan is what the
checker executes in topological order.

The workspace files are the source of truth. An optional ``validation_plan.json``
only disambiguates cases the files cannot settle (see :func:`load_manifest`).
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import sqlglot
from sqlglot import exp

from utils.sql_checker_static import parse_artifact
from utils.sql_identifiers import target_table_parts
from utils.sql_temp_names import (  # noqa: F401  (re-exported for callers)
    last_identifier_segment,
    temp_table_name_for,
)

#: Directory names inside the workspace that hold deliverables.
SQL_FOLDER = "sql"

#: Execution mode of one unit.
#:
#: ``FULL`` runs DDL and DML. ``SCHEMA_ONLY`` runs DDL alone because no
#: downstream unit reads a column the DDL does not declare.
MODE_FULL = "full"
MODE_SCHEMA_ONLY = "schema_only"

#: A unit that no downstream unit depends on.
STALE = "stale"


class PlanError(ValueError):
    """The plan cannot be built from the given files and manifest."""


@dataclass
class Unit:
    """One deliverable pair: a CREATE TABLE and the INSERT that fills it."""

    id: str
    target_table: str
    ddl_path: Path
    dml_path: Path | None
    ddl_sql: str
    dml_sql: str | None
    upstream: tuple[str, ...] = ()
    mode: str = MODE_FULL
    status: str = "NEW"
    note: str = ""

    @property
    def is_complete(self) -> bool:
        """Whether both halves of the pair exist."""
        return self.dml_path is not None and self.dml_sql is not None

    @property
    def is_stale(self) -> bool:
        """Whether this unit survived from an earlier turn without a consumer."""
        return self.status == STALE


@dataclass
class Plan:
    """The full set of units and the edges between them."""

    units: dict[str, Unit] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)

    def unit(self, unit_id: str) -> Unit:
        """Return one unit by id."""
        try:
            return self.units[unit_id]
        except KeyError as exc:
            raise PlanError(f"Unknown unit id: {unit_id}") from exc

    def downstream_of(self, unit_id: str) -> list[str]:
        """Return the ids that read ``unit_id``'s output."""
        return [other for other, unit in self.units.items() if unit_id in unit.upstream]

    def units_to_execute(self) -> set[str]:
        """Return the units that a run of this plan will actually submit.

        A unit is submitted when it is complete and its upstream units all
        pass. This is the fixed point over the dependency DAG, computed from
        the leaves up: a unit without upstream is submitted, and a unit with
        upstream is submitted once all of them are.

        This matters because a scratch table only exists while the round that
        created it is running. A unit whose verdict is reused from an earlier
        round creates no table, so a consumer that reads it would find nothing
        there. The consumer set therefore decides whether a verdict may be
        reused: a unit that a consumer reads has to be materialized again.
        """
        submitted: set[str] = set()
        for unit_id in self.order:
            unit = self.units.get(unit_id)
            if unit is None or not unit.is_complete:
                continue
            if all(parent in submitted for parent in unit.upstream):
                submitted.add(unit_id)
        return submitted


# ---------------------------------------------------------------------------
# Identifier helpers
# ---------------------------------------------------------------------------


def last_segment(ref: str) -> str:
    """Return the table name of a possibly qualified reference.

    ``biads.ads_x`` -> ``ads_x``; ```biads`.`ads_x``` -> ``ads_x``.

    Re-exported from :mod:`utils.sql_temp_names` so the submit side and the
    plan side derive the same scratch-table name.
    """
    return last_identifier_segment(ref)


# ---------------------------------------------------------------------------
# Unit discovery
# ---------------------------------------------------------------------------


def discover_units(workspace: Path) -> dict[str, Unit]:
    """Pair every CREATE TABLE with its INSERT by target table.

    Pairs that do not match are still reported, with ``dml_path`` unset, so
    the caller can name them instead of failing the whole plan.
    """
    workspace = Path(workspace)
    creators = _target_tables_by_file(workspace, "create")
    fillers = _target_tables_by_file(workspace, "insert")

    targets = list(dict.fromkeys([*creators, *fillers]))
    unit_ids = _unique_unit_ids(targets)
    units: dict[str, Unit] = {}
    for target, ddl_path in creators.items():
        dml_path = fillers.get(target)
        unit_id = unit_ids[target]
        units[unit_id] = Unit(
            id=unit_id,
            target_table=target,
            ddl_path=ddl_path,
            dml_path=dml_path,
            ddl_sql=ddl_path.read_text(encoding="utf-8"),
            dml_sql=(dml_path.read_text(encoding="utf-8") if dml_path is not None else None),
            status="NEW",
            note="" if dml_path is not None else "缺少配对的 INSERT，未参与校验",
        )

    for target, dml_path in fillers.items():
        if target in creators:
            continue
        unit_id = unit_ids[target]
        units[unit_id] = Unit(
            id=unit_id,
            target_table=target,
            ddl_path=Path(),
            dml_path=dml_path,
            ddl_sql="",
            dml_sql=dml_path.read_text(encoding="utf-8"),
            status="NEW",
            note="缺少配对的 CREATE TABLE，未参与校验",
        )
    return units


def _unique_unit_ids(targets: list[str]) -> dict[str, str]:
    """Map each target to a stable, collision-free unit id.

    ``_unit_id`` replaces the database dot with an underscore, so the
    qualified ``biads.ads_x`` and the bare table ``biads_ads_x`` normalize to
    the same id. Unambiguous targets keep their existing id; only colliding
    targets get a deterministic digest suffix so the workspace still produces
    one distinct unit per target.
    """
    base = {target: _unit_id(target) for target in targets}
    owners: dict[str, list[str]] = {}
    for target, unit_id in base.items():
        owners.setdefault(unit_id, []).append(target)
    used: set[str] = set()
    resolved: dict[str, str] = {}
    for target in targets:
        unit_id = base[target]
        if len(owners[unit_id]) > 1:
            digest = hashlib.sha256(target.lower().encode("utf-8")).hexdigest()[:8]
            unit_id = f"{unit_id}_{digest}"
            while unit_id in used:
                digest = hashlib.sha256(digest.encode("utf-8")).hexdigest()[:8]
                unit_id = f"{base[target]}_{digest}"
        while unit_id in used:
            unit_id = f"{unit_id}_"
        used.add(unit_id)
        resolved[target] = unit_id
    return resolved


def _target_tables_by_file(workspace: Path, prefix: str) -> dict[str, Path]:
    """Map target table name -> the newest file that creates or fills it."""
    found: dict[str, tuple[float, Path]] = {}
    for path in _sql_files(workspace, prefix):
        try:
            parts = target_table_parts(
                parse_artifact(
                    path.read_text(encoding="utf-8"), "ddl" if prefix == "create" else "dml"
                )
            )
        except (ValueError, OSError, sqlglot.errors.SqlglotError):
            continue
        if not parts:
            continue
        target = ".".join(parts)
        try:
            modified = path.stat().st_mtime
        except OSError:
            modified = 0.0
        current = found.get(target)
        if current is None or modified >= current[0]:
            found[target] = (modified, path)
    return {target: path for target, (_modified, path) in found.items()}


def _sql_files(workspace: Path, prefix: str) -> list[Path]:
    """Return deliverable SQL files, newest last.

    Both the workspace root and its ``sql/`` folder are scanned: the root holds
    what the agent just wrote, ``sql/`` holds older copies.
    """
    pattern = f"{prefix}_*.sql"
    candidates: list[Path] = []
    for folder in (workspace / SQL_FOLDER, workspace):
        if not folder.is_dir():
            continue
        candidates.extend(path for path in folder.glob(pattern) if path.is_file())
    return sorted(set(candidates))


def _unit_id(target: str) -> str:
    """Derive a stable unit id from the target table name.

    The database prefix is kept so that two tables whose last segments collide
    (``biads.ads_x`` and ``other.ads_x``) still get distinct ids. The scratch
    table name only keeps the last segment, so such a pair would otherwise
    share one table.
    """
    normalized = re.sub(r"[^a-z0-9_]", "_", (target or "").lower())
    return normalized or "unit"


# ---------------------------------------------------------------------------
# Source references
# ---------------------------------------------------------------------------


def _split_table_name(ref: str) -> tuple[str, ...]:
    """Split a table reference into lower-cased, unquoted components."""
    parts = []
    for raw in str(ref or "").split("."):
        part = raw.strip().strip("`").strip().strip('"').lower()
        if part:
            parts.append(part)
    return tuple(parts)


def _normalize_table_name(ref: str) -> str:
    """Return a lower-cased, unquoted, dotted table reference."""
    return ".".join(_split_table_name(ref))


def _qualified_table_name(table: exp.Table) -> str:
    """Return the lower-cased, dotted name of one AST table node."""
    return ".".join(part.name.lower() for part in table.parts if part.name)


def _table_matches_target(table: exp.Table, target: str) -> bool:
    """Whether an AST table reference names ``target``.

    A qualified reference must match the target's database too, so
    ``dwd.ads_order_dm`` does not match a unit producing
    ``biads.ads_order_dm``. A bare reference or a bare target is matched by
    its last segment.
    """
    ref_parts = tuple(part.name.lower() for part in table.parts if part.name)
    target_parts = _split_table_name(target)
    if not ref_parts or not target_parts:
        return False
    if len(target_parts) == 1:
        return ref_parts[-1] == target_parts[0]
    if len(ref_parts) == 1:
        return ref_parts[0] == target_parts[-1]
    return ref_parts == target_parts


def qualified_source_references(sql: str) -> set[str]:
    """Return every table a statement reads as a lower-cased dotted name."""
    if not sql or not sql.strip():
        return set()
    try:
        statements = [
            item
            for item in sqlglot.parse(sql, read="spark")
            if item is not None and not isinstance(item, exp.Semicolon)
        ]
    except sqlglot.errors.SqlglotError:
        return set()

    references: set[str] = set()
    for statement in statements:
        for table in _read_tables(statement):
            name = _qualified_table_name(table)
            if name:
                references.add(name)
    return references


def source_references(sql: str) -> set[str]:
    """Return the last segment of every table a statement reads.

    Uses the AST rather than a regex: a regex misses derived tables, LATERAL
    VIEWs, UNION branches and fully CTE-qualified queries. The write target is
    excluded - it is written, not read.
    """
    return {
        last_segment(name).lower()
        for name in qualified_source_references(sql)
        if last_segment(name)
    }


def _read_tables(statement: exp.Expression) -> list[exp.Table]:
    """Return the tables a statement reads, leaving out its write target."""
    targets: set[int] = set()
    if isinstance(statement, (exp.Insert, exp.Create)):
        target = statement.this
        if isinstance(target, exp.Schema):
            target = target.this
        if isinstance(target, exp.Table):
            targets.add(id(target))
    return [table for table in statement.find_all(exp.Table) if id(table) not in targets]


def referenced_columns(sql: str, table_name: str) -> set[str]:
    """Return the columns a statement reads from ``table_name``.

    Every column in the statement's scope is considered: projection
    expressions may contain several columns (``CONCAT(a.x, a.extra)``) and
    WHERE / JOIN / GROUP BY / HAVING clauses read columns too. Star
    projections are reported as ``"*"`` because they cannot be resolved to a
    column list.

    A LATERAL VIEW reads its input from the table it is attached to, but the
    columns it produces are named by the view's own alias. The projection
    then refers to that alias, not to an upstream column. Reading the first
    column of the projection would therefore report the **alias** as an
    upstream column — which is neither a column the upstream declares nor one
    it projects, so the upstream would be forced to run its DML for nothing.

    The columns a LATERAL VIEW actually reads are collected from inside the
    view, and the view's own alias is excluded.
    """
    if not sql or not sql.strip():
        return set()
    try:
        statements = [
            item
            for item in sqlglot.parse(sql, read="spark")
            if item is not None and not isinstance(item, exp.Semicolon)
        ]
    except sqlglot.errors.SqlglotError:
        return set()

    columns: set[str] = set()
    for statement in statements:
        for projection in statement.find_all(exp.Select):
            direct_tables = [
                table
                for table in projection.find_all(exp.Table)
                if table.find_ancestor(exp.Select) is projection
            ]
            matching = [
                table for table in direct_tables if _table_matches_target(table, table_name)
            ]
            if not matching:
                continue
            qualifiers: set[str] = set()
            for table in matching:
                if table.alias_or_name:
                    qualifiers.add(table.alias_or_name.lower())
                last = last_segment(table.name).lower()
                if last:
                    qualifiers.add(last)
            lateral_aliases = _lateral_view_aliases(projection)
            for item in projection.expressions:
                if item.is_star:
                    columns.add("*")
            for column in projection.find_all(exp.Column):
                if column.find_ancestor(exp.Select) is not projection:
                    continue
                qualifier = (column.table or "").lower()
                if qualifier and qualifier not in qualifiers:
                    continue
                name = column.name.lower()
                if not name:
                    continue
                if not qualifier and name in lateral_aliases:
                    # The column is the LATERAL VIEW's output, not an
                    # upstream column. The view's own input is collected
                    # by the general column walk above.
                    continue
                columns.add(name)
    return columns


def _lateral_view_aliases(statement: exp.Expression) -> set[str]:
    """Return the aliases that LATERAL VIEWs introduce in one SELECT scope."""
    aliases: set[str] = set()
    for lateral in statement.find_all(exp.Lateral):
        alias = lateral.alias_or_name
        if alias:
            aliases.add(alias.lower())
    return aliases


def declared_columns(sql: str) -> set[str]:
    """Return the columns a CREATE TABLE declares."""
    if not sql or not sql.strip():
        return set()
    try:
        statement = parse_artifact(sql, "ddl")
    except (ValueError, sqlglot.errors.SqlglotError):
        return set()
    partition = _partition_column_names(statement)
    return {
        item.name.lower()
        for item in statement.find_all(exp.ColumnDef)
        if item.name.lower() not in partition
    }


def partition_columns(sql: str) -> set[str]:
    """Return the lower-cased partition columns a CREATE TABLE declares."""
    if not sql or not sql.strip():
        return set()
    try:
        statement = parse_artifact(sql, "ddl")
    except (ValueError, sqlglot.errors.SqlglotError):
        return set()
    return _partition_column_names(statement)


def projected_columns(sql: str) -> set[str]:
    """Return the column names an INSERT projects.

    The scratch table's real column names follow the projection aliases, so
    these are the names a downstream unit sees.
    """
    if not sql or not sql.strip():
        return set()
    try:
        statement = parse_artifact(sql, "dml")
    except (ValueError, sqlglot.errors.SqlglotError):
        return set()
    query = statement.expression
    if not isinstance(query, exp.Query):
        return set()
    names: set[str] = set()
    for projection in query.selects:
        name = projection.alias_or_name
        if name:
            names.add(name.lower())
    return names


def _partition_column_names(statement: exp.Expression) -> set[str]:
    """Return the partition column names of a CREATE TABLE."""
    for prop in statement.find_all(exp.PartitionedByProperty):
        return {item.name.lower() for item in prop.find_all(exp.ColumnDef)}
    return set()


# ---------------------------------------------------------------------------
# Dependency edges
# ---------------------------------------------------------------------------


def derive_edges(units: dict[str, Unit]) -> dict[str, tuple[str, ...]]:
    """Derive the upstream ids of every unit from its source references.

    A qualified reference matches a unit only when the full table name matches:
    ``dwd.ads_order_dm`` is not the session's ``biads.ads_order_dm``. A bare
    reference falls back to the last segment. Both the DML and the DDL are
    scanned, because a CTAS / ``CREATE TABLE ... LIKE`` reads its source in
    the CREATE statement rather than in the INSERT.
    """
    by_full: dict[str, str] = {}
    by_last: dict[str, str] = {}
    for unit_id, unit in units.items():
        full = _normalize_table_name(unit.target_table)
        if not full:
            continue
        by_full[full] = unit_id
        by_last.setdefault(full.rsplit(".", 1)[-1], unit_id)

    def match(reference: str) -> str | None:
        parts = _split_table_name(reference)
        if not parts:
            return None
        if len(parts) == 1:
            return by_last.get(parts[0])
        full = ".".join(parts)
        if full in by_full:
            return by_full[full]
        # A unit target written without a database can still match.
        return by_full.get(parts[-1])

    edges: dict[str, tuple[str, ...]] = {}
    for unit_id, unit in units.items():
        references = qualified_source_references(unit.dml_sql or "") | (
            qualified_source_references(unit.ddl_sql or "")
        )
        upstream = tuple(
            sorted(
                {
                    matched
                    for name in references
                    if (matched := match(name)) is not None and matched != unit_id
                }
            )
        )
        edges[unit_id] = upstream
    return edges


def topological_order(edges: dict[str, tuple[str, ...]]) -> list[str]:
    """Order unit ids so every upstream comes first.

    Raises :class:`PlanError` on a cycle instead of looping forever.
    """
    order: list[str] = []
    visiting: set[str] = set()
    done: set[str] = set()

    def visit(unit_id: str, trail: tuple[str, ...]) -> None:
        if unit_id in done:
            return
        if unit_id in visiting:
            cycle = " -> ".join((*trail, unit_id))
            raise PlanError(f"交付单元之间存在循环依赖：{cycle}")
        visiting.add(unit_id)
        for parent in edges.get(unit_id, ()):
            visit(parent, (*trail, unit_id))
        visiting.discard(unit_id)
        done.add(unit_id)
        order.append(unit_id)

    for unit_id in sorted(edges):
        visit(unit_id, ())
    return order


def dependency_closure(unit_ids: list[str], edges: dict[str, tuple[str, ...]]) -> list[str]:
    """Expand the given units with every unit they transitively depend on."""
    closure: set[str] = set()
    stack = list(unit_ids)
    while stack:
        current = stack.pop()
        if current in closure:
            continue
        closure.add(current)
        stack.extend(edges.get(current, ()))
    return [unit_id for unit_id in sorted(closure)]


def find_duplicate_targets(units: dict[str, Unit]) -> list[str]:
    """Return target names that collide once reduced to their last segment.

    Scratch table names only keep the last segment, so ``biads.ads_x`` and
    ``other.ads_x`` would share one table and one unit would drop the other's.
    """
    counts: dict[str, list[str]] = {}
    for unit in units.values():
        key = last_segment(unit.target_table).lower()
        counts.setdefault(key, []).append(unit.id)
    return sorted(key for key, owners in counts.items() if len(owners) > 1)


def _reference_matches_produced(
    reference: str, produced_full: set[str], produced_last: set[str]
) -> bool:
    """Whether a source reference names a table produced by this session."""
    parts = _split_table_name(reference)
    if not parts:
        return False
    if len(parts) == 1:
        return parts[0] in produced_last
    full = ".".join(parts)
    if full in produced_full:
        return True
    # A target written without a database is stored in produced_full as bare.
    return parts[-1] in produced_full


def unit_has_session_upstream(units: dict[str, Unit], unit_id: str) -> bool:
    """Whether one unit reads another unit of the same session.

    A unit that reads a table this session produced cannot be checked on its
    own: the production table does not exist yet, and the upstream's scratch
    table is not created either. It has to be checked as part of the chain.
    """
    unit = units.get(unit_id)
    if unit is None:
        return False
    references = qualified_source_references(unit.dml_sql or "") | (
        qualified_source_references(unit.ddl_sql or "")
    )
    produced_full = {
        _normalize_table_name(other.target_table)
        for other in units.values()
        if _normalize_table_name(other.target_table)
    }
    produced_last = {
        part[-1] for part in (_split_table_name(name) for name in produced_full) if part
    }
    return any(
        _reference_matches_produced(reference, produced_full, produced_last)
        for reference in references
    )


# ---------------------------------------------------------------------------
# Execution mode
# ---------------------------------------------------------------------------


def decide_upstream_mode(units: dict[str, Unit], edges: dict[str, tuple[str, ...]]) -> None:
    """Set each unit's execution mode from what its consumers read.

    A unit with no consumer runs fully. A unit whose consumers only read
    columns the DDL declares runs its DDL alone: the syntax-check chain reads
    a partition one year ahead and therefore never sees rows, so the upstream
    DML cannot change the downstream result. When a consumer reads a column
    that only the upstream DML projects, the DML must run too, because it
    decides the scratch table's real column names.
    """
    for unit_id, unit in units.items():
        consumers = [other for other, parents in edges.items() if unit_id in parents]
        if not consumers:
            unit.mode = MODE_FULL
            continue

        declared = declared_columns(unit.ddl_sql)
        projected = projected_columns(unit.dml_sql or "")
        partitions = partition_columns(unit.ddl_sql)
        needs_dml = False
        for consumer_id in consumers:
            consumer = units[consumer_id]
            raw_referenced = referenced_columns(
                consumer.dml_sql or "", unit.target_table
            ) | referenced_columns(consumer.ddl_sql or "", unit.target_table)
            referenced = raw_referenced - partitions
            if not referenced:
                if raw_referenced:
                    # Only the partition columns are read. They exist on the
                    # DDL-created scratch table without running the DML.
                    continue
                needs_dml = True
                break
            if "*" in referenced:
                needs_dml = True
                break
            if not referenced <= (declared | projected):
                needs_dml = True
                break
            if not referenced <= declared:
                needs_dml = True
                break
        unit.mode = MODE_FULL if needs_dml else MODE_SCHEMA_ONLY


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def load_manifest(workspace: Path) -> dict[str, dict[str, Any]]:
    """Read the optional ``validation_plan.json``.

    Returns a mapping of unit id -> manifest entry. A missing file is not an
    error: the plan is derived from the workspace files instead.
    """
    path = Path(workspace) / "validation_plan.json"
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PlanError(f"validation_plan.json 无法读取：{exc}") from exc
    units = payload.get("units") if isinstance(payload, dict) else None
    if not isinstance(units, list):
        raise PlanError("validation_plan.json 的 units 必须是数组")
    manifest: dict[str, dict[str, Any]] = {}
    for entry in units:
        if not isinstance(entry, dict):
            raise PlanError("validation_plan.json 的每个 unit 必须是对象")
        unit_id = str(entry.get("id") or "").strip()
        if not unit_id:
            raise PlanError("validation_plan.json 的每个 unit 需要 id")
        if unit_id in manifest:
            raise PlanError(f"validation_plan.json 重复声明了单元 `{unit_id}`")
        manifest[unit_id] = entry
    return manifest


def apply_manifest(units: dict[str, Unit], manifest: dict[str, dict[str, Any]]) -> list[str]:
    """Apply manifest overrides and report the conflicts it introduced."""
    conflicts: list[str] = []
    for unit_id, entry in manifest.items():
        unit = units.get(unit_id)
        if unit is None:
            conflicts.append(f"validation_plan.json 声明了不存在的单元 `{unit_id}`")
            continue
        read_from = entry.get("read_from")
        if read_from is None:
            continue
        if not isinstance(read_from, dict):
            conflicts.append(f"单元 `{unit_id}` 的 read_from 必须是对象")
            continue
        for upstream_id, mode in read_from.items():
            if mode not in {"temp", "production"}:
                conflicts.append(f"单元 `{unit_id}` 的 read_from.{upstream_id} 取值 `{mode}` 非法")
            if upstream_id not in units:
                conflicts.append(
                    f"单元 `{unit_id}` 的 read_from 引用了不存在的单元 `{upstream_id}`"
                )
            if upstream_id == unit_id:
                conflicts.append(f"单元 `{unit_id}` 的 read_from 不能引用自身")
    return conflicts


def _apply_manifest_reads(
    edges: dict[str, tuple[str, ...]], manifest: dict[str, dict[str, Any]]
) -> None:
    """Apply the manifest's ``read_from`` overrides to the dependency edges."""
    for unit_id, entry in manifest.items():
        if unit_id not in edges:
            continue
        read_from = entry.get("read_from")
        if not isinstance(read_from, dict):
            continue
        parents = set(edges.get(unit_id, ()))
        for upstream_id, mode in read_from.items():
            if mode == "temp":
                parents.add(upstream_id)
            elif mode == "production":
                parents.discard(upstream_id)
        edges[unit_id] = tuple(sorted(parents))


# ---------------------------------------------------------------------------
# Plan assembly
# ---------------------------------------------------------------------------


def build_plan(
    workspace: Path,
    *,
    explicit_units: list[str] | None = None,
    unit_overrides: dict[str, Unit] | None = None,
) -> Plan:
    """Build the plan for a workspace.

    ``explicit_units`` narrows the plan to those units plus their transitive
    dependencies. Without it, every discovered unit takes part.

    ``unit_overrides`` replaces discovered units (keyed by unit id) before
    dependency edges are derived. Explicit file paths use it to lock a unit
    to the exact versions the caller passed instead of the newest files the
    workspace scan picks.
    """
    workspace = Path(workspace)
    units = discover_units(workspace)
    if unit_overrides:
        for unit_id, override in unit_overrides.items():
            if unit_id in units:
                units[unit_id] = override
    manifest = load_manifest(workspace)

    conflicts = apply_manifest(units, manifest)
    if conflicts:
        raise PlanError(
            "validation_plan.json 与工作区交付件冲突：\n"
            + "\n".join(f"- {item}" for item in conflicts)
        )

    edges = derive_edges(units)
    _apply_manifest_reads(edges, manifest)
    if explicit_units:
        wanted = dependency_closure(explicit_units, edges)
        units = {unit_id: units[unit_id] for unit_id in wanted}
        edges = {unit_id: edges[unit_id] for unit_id in wanted}

    order = topological_order(edges)
    decide_upstream_mode(units, edges)

    plan = Plan(units=units, order=order)
    for unit_id in order:
        unit = plan.unit(unit_id)
        plan.units[unit_id] = Unit(
            id=unit.id,
            target_table=unit.target_table,
            ddl_path=unit.ddl_path,
            dml_path=unit.dml_path,
            ddl_sql=unit.ddl_sql,
            dml_sql=unit.dml_sql,
            upstream=edges.get(unit_id, ()),
            mode=unit.mode,
            status=unit.status,
            note=unit.note,
        )
    return plan
