"""Native model hooks for bounded SQL delivery and paired artifacts."""

import re
import time

import sqlglot
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.types import Command
from sqlglot import exp
from utils.data_task_ir.session_store import atomic_json
from utils.evidence import output_file
from utils.feedback import confirmed_tables, sync_selection, tables_match
from utils.sql_artifacts import classify_sql_artifact
from utils.sql_validation_plan import derive_edges, discover_units, topological_order
from utils.sql_validation_state import Ledger, digest_text


def _scope(state):
    users = [
        m
        for m in state.get("messages", [])
        if isinstance(m, HumanMessage)
        and not str(m.id or "").startswith(("hitl_feedback_", "delivery_"))
    ]
    if not users:
        return ""
    import hashlib

    return hashlib.sha256(f"{len(users)}:{users[-1].id}:{users[-1].content}".encode()).hexdigest()


def _ledger(context, state):
    import json

    path = context.session.outputs / ".runtime" / "delivery-budget.json"
    try:
        saved = json.loads(path.read_text())
    except (OSError, ValueError):
        saved = {}
    scope = _scope(state)
    if saved.get("scope") != scope:
        saved = {"scope": scope, "started": time.time(), "calls": 0}
    return path, saved


def deadline(state, runtime, *, params):
    options = runtime.context.get_plugin_config("de-agent").get("delivery", {})
    budget = options.get("task_wall_budget_seconds", 0)
    limit = options.get("max_model_calls", 0)
    if not budget and not limit:
        return None
    path, saved = _ledger(runtime.context, state)
    saved["calls"] += 1
    remaining = budget - (time.time() - saved["started"]) if budget else float("inf")
    forcing = remaining <= options.get("forcing_window_seconds", 60) or (
        limit and saved["calls"] >= max(1, limit - options.get("iteration_window", 2))
    )
    if saved.get("forced") or not forcing:
        atomic_json(path, saved)
        return None
    saved["forced"] = True
    atomic_json(path, saved)
    return {
        "messages": [
            HumanMessage(
                id="delivery_deadline_" + saved["scope"],
                content=(
                    "任务接近时间或调用预算上限。停止重复检索，依据用户已确认口径尽快交付可用 SQL；"
                    "生成 create_*.sql 与 insert_*.sql，明确未解决风险，不把未知信息当作确认。"
                ),
            )
        ]
    }


def selection_feedback(state, runtime, *, params):

    sync_selection(runtime.context, state)


def _missing_sources(context, paths):
    """Keep native confirmed-table decisions and AST source extraction."""

    confirmed = confirmed_tables(context)
    if not confirmed:
        return []
    sources = []
    for path in paths:
        try:
            for tree in sqlglot.parse(output_file(context, str(path)).read_text(), dialect="hive"):
                if tree is None:
                    continue
                ctes = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
                target = (
                    tree.this if isinstance(tree, (exp.Insert, exp.Create, exp.Alter)) else None
                )
                if isinstance(target, exp.Schema):
                    target = target.this
                for table in tree.find_all(exp.Table):
                    if table is not target and (table.db or table.name.lower() not in ctes):
                        sources.append(
                            ".".join(filter(None, [table.catalog, table.db, table.name]))
                        )
        except (OSError, ValueError, RecursionError, sqlglot.errors.SqlglotError):
            continue  # Syntax failures remain owned by the SQL checker.
    return [t for t in confirmed if not any(tables_match(t, source) for source in sources)]


# Retain legacy multi-statement tolerance, including quoted identifiers.
_IDENTIFIER = r"`?[a-zA-Z_][\w]*`?(?:\.`?[a-zA-Z_][\w]*`?)*"
_CREATE_TABLE_RE = re.compile(
    r"create\s+(?:external\s+)?table\s+(?:if\s+not\s+exists\s+)?(" + _IDENTIFIER + r")",
    re.IGNORECASE,
)
_INSERT_TARGET_RE = re.compile(
    r"insert\s+(?:into|overwrite)\s+(?:table\s+)?(" + _IDENTIFIER + r")", re.IGNORECASE
)
_SQL_LINE_COMMENT_RE = re.compile(r"--[^\n]*")
_SQL_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)


def _substantive(path):
    try:
        content = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    stripped = _SQL_BLOCK_COMMENT_RE.sub(" ", _SQL_LINE_COMMENT_RE.sub(" ", content))
    return bool(re.sub(r"[\s;]", "", stripped))


def _targets(path, pattern):
    try:
        content = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return set()
    return {m.group(1).split(".")[-1].strip("`").lower() for m in pattern.finditer(content)}


def _missing_inserts(files):
    definitions = []
    targets, insert_names = set(), set()
    for path, (kind, table) in files.items():
        if kind == "ddl":
            definitions.append((path, table))
        else:
            targets.update(_targets(path, _INSERT_TARGET_RE))
            insert_names.add(table)
    missing = []
    for path, table in definitions:
        created = _targets(path, _CREATE_TABLE_RE)
        matched = bool(created & targets) if created else table in insert_names
        if not matched:
            missing.append(path.name)
    return missing


def delivery_guard(state, runtime, *, params):
    """Legacy L3/L4 delivery checks, only for unattended HITL, at most twice."""
    context = runtime.context
    hitl = context.get_plugin_hitl_config("de-agent")
    if not (hitl.enabled and hitl.hitl_auto_resolve):
        return None
    messages = state.get("messages", [])
    last = messages[-1] if messages else None
    if not isinstance(last, AIMessage) or last.tool_calls:
        return None
    sync_selection(context, state)
    # Persist across follow-up turns / context reconstruction, as in the legacy
    # workspace ledger. Deadline reminders keep their separate turn-scoped ledger.
    path = context.session.outputs / ".runtime" / "delivery-guard.json"
    import json

    try:
        fires = int(json.loads(path.read_text()).get("fires", 0))
    except (OSError, ValueError, TypeError, AttributeError):
        fires = 0
    if fires >= 2:
        return None
    substantive, hollow = {}, []
    for candidate in sorted(context.session.outputs.rglob("*.[sS][qQ][lL]")):
        artifact = classify_sql_artifact(candidate)
        if artifact is None or not candidate.is_file():
            continue
        file = output_file(context, str(candidate))
        if _substantive(file):
            substantive[file] = artifact
        else:
            hollow.append(file.name)
    missing = _missing_inserts(substantive)
    sources = _missing_sources(context, substantive)
    issues = []
    if not substantive and not hollow:
        issues.append("尚未发现交付 SQL，请补齐 create_*.sql / insert_*.sql。")
    if hollow:
        issues.append("以下 SQL 为空或仅含注释：" + "、".join(hollow))
    if missing:
        issues.append("以下建表/加列脚本缺少对应写入 SQL：" + "、".join(missing))
    if sources:
        issues.append("用户已确认但交付 SQL 未引用的源表：" + "、".join(sources[:8]))
    if not issues:
        return None
    fires += 1
    atomic_json(path, {"fires": fires})
    reminder = "交付检查：\n" + "\n".join(issues)
    reminder += (
        "\n停止重复检索和扩池，依据用户已确认需求及现有证据直接补齐或修复 SQL；"
        "不得使用已拒绝的表。未决项写入交付说明，不得补造确认。"
        "若确认表已撤回或仅作对照，请说明并更新选择，禁止静默替换。"
    )
    if fires == 2:
        reminder += "\n这是最后一次自动拦截，此后将放行结束任务。"
    return Command(
        goto="model",
        update={"messages": [HumanMessage(id=f"delivery_guard_{fires}", content=reminder)]},
    )


def remind_validation(state, runtime, *, params):
    """Tell the agent which delivery units still need checking.

    The checker's own state is not trusted here: a unit that was validated
    and then edited has an invalid result, and a unit that was never
    validated has no result at all. Both are reported so the agent knows what
    to call the checker for.

    This hook only reads files. It never runs DataOps, so it stays cheap
    enough to run after every model turn.
    """
    options = runtime.context.get_plugin_config("de-agent").get("delivery", {})
    if options.get("remind_sql_validation", True) is not True:
        return None
    messages = state.get("messages", [])
    last = messages[-1] if messages else None
    if not isinstance(last, AIMessage) or last.tool_calls:
        return None

    outputs = runtime.context.session.outputs
    try:
        units = discover_units(outputs)
    except Exception:  # noqa: BLE001
        return None
    complete = {uid: unit for uid, unit in units.items() if unit.is_complete}
    if not complete:
        return None

    edges = derive_edges(complete)
    ledger = Ledger.load(outputs, turn=0)

    needs_check: list[str] = []
    for unit_id, unit in complete.items():
        digest = {"ddl": digest_text(unit.ddl_sql), "dml": digest_text(unit.dml_sql)}
        entry = ledger.entry(unit_id)
        if entry is None or not entry.last_validated_digest:
            needs_check.append(f"单元 `{unit_id}` 尚未校验")
            continue
        if entry.last_validated_digest != digest:
            needs_check.append(f"单元 `{unit_id}` 在上次校验后被修改，结论已失效")
            continue
        if ledger.upstream_changed(unit_id):
            needs_check.append(f"单元 `{unit_id}` 的上游已变更，结论已失效")
    if not needs_check:
        return None

    path, saved = _ledger(runtime.context, state)
    if saved.get("validation_reminder") == sorted(needs_check):
        return None
    saved["validation_reminder"] = sorted(needs_check)
    atomic_json(path, saved)

    chain = _dependency_chain(complete, edges)
    return {
        "messages": [
            HumanMessage(
                id="delivery_validation_" + saved["scope"],
                content=(
                    f"交付检查：检测到 {len(complete)} 个交付单元（{chain}）。"
                    + "；".join(needs_check)
                    + "。请调用 check_and_repair_sql() 完成校验；"
                    "该调用会自动发现全部单元并按依赖顺序执行，不要逐对调用。"
                ),
            )
        ]
    }


def _dependency_chain(units, edges) -> str:
    """Render the dependency order of the units for the reminder."""
    try:
        order = topological_order(edges)
    except Exception:  # noqa: BLE001
        order = sorted(units)
    return "->".join(order) if order else "无"
