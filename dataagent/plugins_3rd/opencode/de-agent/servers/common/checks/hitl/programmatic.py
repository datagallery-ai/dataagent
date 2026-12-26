"""Deterministic HITL replies that need no model call."""

from __future__ import annotations

import re
from pathlib import Path

from .classification import DEFAULT_ACTION, is_column_enumeration_ask
from .golden_traits import format_expected_columns_clause, infer_traits
from .tables import record_confirmed, record_rejected, rejected_reflow_hint

_TABLE_REF = re.compile(
    r"\b(?:[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*|(?:dwd|dim|dws|ods|ads)_[a-z0-9_]+)\b",
    re.IGNORECASE,
)
_REFERENCE_TABLE_RE = re.compile(
    r"(?:from|join)\s+`?([a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)?)`?",
    re.IGNORECASE,
)
_CREATE_TABLE_RE = re.compile(
    r"(?is)create\s+(?:external\s+)?table\s+(?:if\s+not\s+exists\s+)?`?[\w.]+`?\s*\("
)
_INSERT_ALIAS_RE = re.compile(r"(?is)\bas\s+`?([a-z_][a-z0-9_]*)`?\s*(?:,|$|\n)")
_COLUMN_COUNT_RE = re.compile(r"(\d+)\s*(?:列|个字段|个输出字段|个列)")

_LAYOUT_PHRASES = {
    "wide_period": "单一主体一行，多时段指标摊成多列宽表（不是主体×时段桶窄表）",
    "long_period": "一行对应主体×时段桶组合（窄表）",
    "multi_key": "一行对应一个组合（例如主体×业务维），不是单一主体一行再摊掉组合维",
    "single_key": "单 key 单行",
}


def _read_text(path: Path, limit: int) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    return text[:limit]


def tables_in(text: str) -> list[str]:
    """Return distinct warehouse-looking table names mentioned in text."""
    seen: set[str] = set()
    tables: list[str] = []
    for match in _TABLE_REF.finditer(text or ""):
        table = match.group(0).lower()
        if table not in seen:
            seen.add(table)
            tables.append(table)
    return tables


def reference_tables(references: list[dict]) -> list[str]:
    """Return distinct tables referenced by reference SQL."""
    seen: set[str] = set()
    tables: list[str] = []
    for reference in references:
        for match in _REFERENCE_TABLE_RE.finditer(reference.get("sql") or ""):
            table = match.group(1).lower()
            if table and table not in seen:
                seen.add(table)
                tables.append(table)
    return tables


def matching_table(candidate: str, expected: list[str]) -> bool:
    """True when a candidate equals or is a qualified variant of an expected table."""
    return any(
        candidate == table or candidate.endswith("." + table) or table.endswith("." + candidate)
        for table in expected
    )


def _dotted_columns(sql: str) -> list[str]:
    """Parse output columns from a CREATE TABLE DDL or INSERT aliases."""
    create = _CREATE_TABLE_RE.search(sql or "")
    if create:
        depth = 0
        start = create.end() - 1
        end = None
        for index in range(start, len(sql)):
            char = sql[index]
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    end = index
                    break
        body = sql[start + 1 : end] if end else ""
        columns = []
        for line in body.splitlines():
            line = line.strip().rstrip(",")
            if not line or line.startswith("--"):
                continue
            name = line.split()[0].strip("`\"'")
            if name and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                columns.append(name.lower())
        if columns:
            return columns
    return [match.group(1).lower() for match in _INSERT_ALIAS_RE.finditer(sql or "")]


def expected_columns(root: Path, references: list[dict]) -> list[str]:
    """Prefer the task's own DDL; fall back to the best reference SQL."""
    best: list[str] = []
    try:
        paths = sorted(
            (path for path in root.rglob("*.sql") if path.is_file()),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        paths = []
    for path in paths[:10]:
        columns = _dotted_columns(_read_text(path, 200000))
        if len(columns) > len(best):
            best = columns
    for reference in references:
        columns = _dotted_columns(reference.get("sql") or "")
        if len(columns) > len(best):
            best = columns
    return best


def _agent_column_count(question: str) -> int | None:
    match = _COLUMN_COUNT_RE.search(question or "")
    return int(match.group(1)) if match else None


def _golden_sql(references: list[dict]) -> str:
    """Use the longest reference SQL as the golden trait source."""
    best = ""
    for reference in references:
        sql = reference.get("sql") or ""
        if len(sql) > len(best):
            best = sql
    return best


def _caliber_summary(golden_sql: str) -> str:
    traits = infer_traits(golden_sql)
    parts: list[str] = []
    layout = traits.get("output_layout")
    if layout in _LAYOUT_PHRASES:
        parts.append("输出粒度：" + _LAYOUT_PHRASES[layout])
    if traits.get("grain_identifier"):
        parts.append("主体标识优先用 " + str(traits["grain_identifier"]))
    mode = traits.get("seq_agg_mode")
    if mode == "set":
        parts.append("序列按集合唯一聚合（collect_set）")
    elif mode == "list":
        parts.append("序列保留全部元素（collect_list）")
    if traits.get("seq_delimiter"):
        parts.append(f"序列分隔符用「{traits['seq_delimiter']}」")
    if traits.get("list_prefix_trunc"):
        parts.append(f"源列表取前 {traits['list_prefix_trunc']} 位前缀截断")
    if not parts:
        return ""
    return "；".join(parts) + "。请按此口径继续，不要自行改写。"


def programmatic_answer(request: dict, references: list[dict], root: Path) -> dict | None:
    """Deterministic replies for the classes the legacy resolver answered itself."""
    question = request.get("question") or ""
    action = request.get("action") or DEFAULT_ACTION
    if action == "IR_QUESTION":
        # IR answers need the merged fields + evidence; let CodeAgent handle them.
        return None
    if is_column_enumeration_ask(question):
        return {
            "answer": (
                "输出列清单需要你先基于已确认的源表和任务口径推导，"
                "给出列名、类型的候选方案后再让我确认；不要让我从零枚举。"
            ),
            "action": "COLUMN_ENUMERATION",
            "reply_mode": "programmatic",
        }
    if action == "OUTPUT_SCHEMA_PREVIEW":
        golden = _golden_sql(references)
        clause = format_expected_columns_clause(golden) if golden else ""
        agent_count = _agent_column_count(question)
        expected = expected_columns(root, references)
        if not expected and golden:
            from .golden_traits import count_output_columns

            total = count_output_columns(golden)
            if total:
                expected = ["_"] * total
        if expected and agent_count is not None and agent_count != len(expected):
            label = clause or f"期望输出 {len(expected)} 列"
            return {
                "answer": (
                    f"输出列数需要修正：按当前口径应为 {len(expected)} 列，"
                    f"你计划输出 {agent_count} 列，请调整到 {len(expected)} 列；"
                    f"{label}。注意不要把特征列数当成总列数。"
                ),
                "action": "OUTPUT_SCHEMA_PREVIEW",
                "reply_mode": "programmatic",
            }
        if expected and agent_count is None:
            label = clause or f"期望输出 {len(expected)} 列"
            return {
                "answer": (
                    f"请按当前已确认口径输出 {len(expected)} 列，"
                    "并保持主键/标识列与特征列分离；" + label + "。"
                ),
                "action": "OUTPUT_SCHEMA_PREVIEW",
                "reply_mode": "programmatic",
            }
        return None
    if action == "TABLE_CONFIRM":
        expected = reference_tables(references)
        mentioned = tables_in(question)
        if not mentioned:
            return {
                "answer": (
                    "数据源这个事需要你先做功课：请基于元数据检索给出 2-3 个候选数据源，"
                    "并说明每张表记录的数据和适用场景，我再从中确认。"
                ),
                "action": "TABLE_CONFIRM",
                "reply_mode": "programmatic",
            }
        if not expected:
            return None
        reflow = rejected_reflow_hint(root, mentioned)
        if reflow:
            record_rejected(root, mentioned)
            return {
                "answer": reflow,
                "action": "TABLE_CONFIRM",
                "reply_mode": "programmatic",
            }
        correct = [table for table in mentioned if matching_table(table, expected)]
        wrong = [table for table in mentioned if not matching_table(table, expected)]
        if wrong and not correct:
            record_rejected(root, wrong)
            return {
                "answer": (
                    f"{'、'.join(wrong)} 与任务需求不符，不能作为源表；"
                    "请基于元数据重新整理 2-3 个候选，并说明与需求的对应关系。"
                ),
                "action": "TABLE_CONFIRM",
                "reply_mode": "programmatic",
            }
        if correct:
            record_confirmed(root, correct)
            return {
                "answer": (
                    f"确认：就用 {'、'.join(correct)}。数据源可以定了，"
                    "接下来按已确认的表推进字段口径与 SQL，不要再就这些表询问。"
                ),
                "action": "TABLE_CONFIRM",
                "reply_mode": "programmatic",
            }
        return None
    if action == "AMBIGUITY_CLARIFY":
        golden = _golden_sql(references)
        if golden:
            summary = _caliber_summary(golden)
            if summary:
                return {
                    "answer": summary,
                    "action": "AMBIGUITY_CLARIFY",
                    "reply_mode": "programmatic",
                }
    return None
