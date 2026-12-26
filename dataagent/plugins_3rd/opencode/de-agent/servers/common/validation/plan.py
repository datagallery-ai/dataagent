"""Build the validation plan for multi-table SQL deliveries.

A "plan" is the set of DDL/DML pairs in one session's workspace, paired by
target table, plus the dependency edges between them.  The plan is what the
checker executes in topological order.

The workspace files are the source of truth.  An optional
``validation_plan.json`` only disambiguates cases the files cannot settle (see
:func:`load_manifest`).

Unlike the deepagent syntax-check chain, the CodeAgent trial runs against real
data (``dataops.partition_offset_days`` days back).  Every unit therefore runs
its DDL *and* its DML: a schema-only upstream would leave the downstream
reading an empty table and its quality checks would fail for the wrong reason.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import sqlglot
from sqlglot import exp

from servers.common.checks.sql_checker_static import parse_artifact, table_name

#: Directory inside the workspace that may hold deliverables.
SQL_FOLDER = "sql"

#: NL2SQL staging area.  The subagent writes its first INSERT here and the
#: agent copies it to the workspace root; scanning it as a fallback keeps a
#: pair discoverable when that copy has not happened yet.
STAGING_FOLDER = Path("state") / "nl2sql"

#: Execution mode of one unit.  Kept for the report; every unit runs fully.
MODE_FULL = "full"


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


# ---------------------------------------------------------------------------
# Identifier helpers
# ---------------------------------------------------------------------------


def last_segment(ref: str) -> str:
    """Return the table name of a possibly qualified reference.

    ``biads.ads_x`` -> ``ads_x``; ```biads`.`ads_x``` -> ``ads_x``.
    """
    parts = [part.strip() for part in (ref or "").split(".")]
    if not parts:
        return ""
    return parts[-1].strip().strip("`").strip()


def _unit_id(target: str) -> str:
    """Derive a stable unit id from the target table name.

    The database prefix is kept so two tables whose last segments collide
    (``biads.ads_x`` and ``other.ads_x``) still get distinct ids.  The scratch
    table name only keeps the last segment, so such a pair would otherwise
    share one table.
    """
    normalized = re.sub(r"[^a-z0-9_]", "_", (target or "").lower())
    return normalized or "unit"


# ---------------------------------------------------------------------------
# Unit discovery
# ---------------------------------------------------------------------------


def discover_units(workspace: Path) -> dict[str, Unit]:
    """Pair every CREATE TABLE with its INSERT by target table.

    Pairs that do not match are still reported, with one half unset, so the
    caller can name them instead of failing the whole plan.  The full target
    name is the key: two tables whose last segments collide (``biads.ads_x``
    and ``other.ads_x``) are distinct units, and the collision is reported
    later by :func:`find_duplicate_targets`.
    """
    workspace = Path(workspace)
    creators = _target_tables_by_file(workspace, "create")
    fillers = _target_tables_by_file(workspace, "insert")

    units: dict[str, Unit] = {}
    for target in sorted(set(creators) | set(fillers)):
        ddl_path = creators.get(target)
        dml_path = fillers.get(target)
        unit_id = _unit_id(target)
        note = ""
        if dml_path is None:
            note = "缺少配对的 INSERT，未参与校验"
        elif ddl_path is None:
            note = "缺少配对的 CREATE TABLE，未参与校验"
        units[unit_id] = Unit(
            id=unit_id,
            target_table=target,
            ddl_path=ddl_path or Path(),
            dml_path=dml_path,
            ddl_sql=ddl_path.read_text(encoding="utf-8") if ddl_path else "",
            dml_sql=dml_path.read_text(encoding="utf-8") if dml_path else None,
            status="NEW",
            note=note,
        )
    return units


def _target_tables_by_file(workspace: Path, prefix: str) -> dict[str, Path]:
    """Map ``target table -> the newest file that creates or fills it``."""
    kind = "ddl" if prefix == "create" else "dml"
    found: dict[str, tuple[float, Path]] = {}
    for path in _sql_files(workspace, prefix):
        try:
            target = table_name(parse_artifact(path.read_text(encoding="utf-8"), kind))
        except (ValueError, OSError, sqlglot.errors.SqlglotError):
            continue
        if not target:
            continue
        try:
            modified = path.stat().st_mtime
        except OSError:
            modified = 0.0
        current = found.get(target)
        if current is None or modified >= current[0]:
            found[target] = (modified, path)
    return {target: path for target, (_mtime, path) in found.items()}


def _sql_files(workspace: Path, prefix: str) -> list[Path]:
    """Return deliverable SQL files, newest last.

    The workspace root, its ``sql/`` folder and the NL2SQL staging area are
    scanned.  The root holds what the agent just wrote, ``sql/`` holds older
    copies, and ``state/nl2sql/`` holds the first INSERT before it is copied
    to the root.  Without the staging fallback a pair split across the two
    locations looks like a CREATE with no INSERT and the chain cannot form.
    """
    pattern = f"{prefix}_*.sql"
    candidates: list[Path] = []
    for folder in (workspace / SQL_FOLDER, workspace, workspace / STAGING_FOLDER):
        if not folder.is_dir():
            continue
        candidates.extend(path for path in folder.glob(pattern) if path.is_file())
    return sorted(set(candidates))


# ---------------------------------------------------------------------------
# Source references
# ---------------------------------------------------------------------------


def source_references(sql: str) -> set[str]:
    """Return every table a statement reads.

    Uses the AST rather than a regex: a regex misses derived tables, LATERAL
    VIEWs, UNION branches and fully CTE-qualified queries.  The INSERT target
    is excluded - it is written, not read.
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

    references: set[str] = set()
    for statement in statements:
        for table in read_tables(statement):
            name = last_segment(table.name)
            if name:
                references.add(name)
    return references


def read_tables(statement: exp.Expression) -> list[exp.Table]:
    """Return the tables a statement reads, leaving out its write target."""
    targets: set[int] = set()
    if isinstance(statement, exp.Insert):
        target = statement.this
        if isinstance(target, exp.Schema):
            target = target.this
        if isinstance(target, exp.Table):
            targets.add(id(target))
    return [table for table in statement.find_all(exp.Table) if id(table) not in targets]


# ---------------------------------------------------------------------------
# Dependency edges
# ---------------------------------------------------------------------------


def derive_edges(units: dict[str, Unit]) -> dict[str, tuple[str, ...]]:
    """Derive the upstream ids of every unit from its source references.

    A reference matches an upstream unit when the reference's last segment
    equals that unit's target table name.
    """
    by_target = {last_segment(unit.target_table): unit_id for unit_id, unit in units.items()}
    edges: dict[str, tuple[str, ...]] = {}
    for unit_id, unit in units.items():
        references = source_references(unit.dml_sql or "")
        upstream = tuple(
            sorted(
                {
                    by_target[name]
                    for name in references
                    if name in by_target and by_target[name] != unit_id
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
        key = last_segment(unit.target_table)
        counts.setdefault(key, []).append(unit.id)
    return sorted(key for key, owners in counts.items() if len(owners) > 1)


def unit_has_session_upstream(units: dict[str, Unit], unit_id: str) -> bool:
    """Whether one unit reads another unit of the same session.

    A unit that reads a table this session produced cannot be checked on its
    own: the production table does not exist yet, and the upstream's scratch
    table is not created either.  It has to be checked as part of the chain.
    """
    unit = units.get(unit_id)
    if unit is None:
        return False
    references = source_references(unit.dml_sql or "")
    produced = {
        last_segment(other.target_table) for other_id, other in units.items() if other_id != unit_id
    }
    return bool(references & produced)


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def load_manifest(workspace: Path) -> dict[str, dict[str, Any]]:
    """Read the optional ``validation_plan.json``.

    Returns a mapping of unit id -> manifest entry.  A missing file is not an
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
        if isinstance(read_from, dict):
            for upstream_id, mode in read_from.items():
                if mode not in {"temp", "production"}:
                    conflicts.append(
                        f"单元 `{unit_id}` 的 read_from.{upstream_id} 取值 `{mode}` 非法"
                    )
    return conflicts


# ---------------------------------------------------------------------------
# Plan assembly
# ---------------------------------------------------------------------------


def build_plan(
    workspace: Path,
    *,
    explicit_units: list[str] | None = None,
) -> Plan:
    """Build the plan for a workspace.

    ``explicit_units`` narrows the plan to those units plus their transitive
    dependencies.  Without it, every discovered unit takes part.
    """
    workspace = Path(workspace)
    units = discover_units(workspace)
    manifest = load_manifest(workspace)

    conflicts = apply_manifest(units, manifest)
    if conflicts:
        raise PlanError(
            "validation_plan.json 与工作区交付件冲突：\n"
            + "\n".join(f"- {item}" for item in conflicts)
        )

    edges = derive_edges(units)
    if explicit_units:
        wanted = dependency_closure(explicit_units, edges)
        missing = [unit_id for unit_id in wanted if unit_id not in units]
        if missing:
            raise PlanError(f"找不到交付单元：{', '.join(missing)}")
        units = {unit_id: units[unit_id] for unit_id in wanted}
        edges = {unit_id: edges[unit_id] for unit_id in wanted}

    duplicates = find_duplicate_targets(units)
    if duplicates:
        raise PlanError(
            "交付单元的目标表名冲突（{}）：临时表名只保留最后一段，"
            "冲突的单元会互相覆盖。请先消除重名。".format(", ".join(duplicates))
        )

    order = topological_order(edges)
    plan = Plan(units=units, order=order)
    for unit_id in order:
        unit = plan.unit(unit_id)
        unit.upstream = edges.get(unit_id, ())
        unit.mode = MODE_FULL
    return plan
