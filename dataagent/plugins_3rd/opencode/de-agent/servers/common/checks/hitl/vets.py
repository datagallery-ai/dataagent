"""Vet chain applied to both programmatic and model HITL replies.

Order matches the legacy resolver: leak scrub → sequence口径 → output shape →
filter口径.  Every vet is conservative: it only fires when the reply makes an
explicit claim that contradicts evidence already present in the golden SQL.
"""

from __future__ import annotations

import re

from .golden_traits import (
    count_output_columns,
    extract_list_prefix_n,
    extract_seq_agg_mode,
    extract_seq_delimiter,
    infer_traits,
)

_FENCE_RE = re.compile(r"```[\s\S]*?```")
_SQL_STATEMENT_RE = re.compile(
    r"(?is)\b(?:select\b[\s\S]*?\bfrom\b|insert\s+(?:into|overwrite)\b|"
    r"create\s+(?:external\s+)?table\b|alter\s+table\b)[\s\S]*"
)
_REFERENCE_TABLE_RE = re.compile(
    r"(?:from|join)\s+`?([a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)?)`?",
    re.IGNORECASE,
)
_IDENTIFIER_RE = re.compile(r"\b[a-z][a-z0-9]*_[a-z0-9_]+\b", re.IGNORECASE)
_COLUMN_COUNT_CLAIM_RE = re.compile(r"(?:输出|共|应为|是)\s*(\d+)\s*列")
_DELIMITER_CLAIM_RE = re.compile(r"(?:分隔符|连接符)\s*[为是用:：\s]*[「『'\"]([#;|,])[」』'\"]")
_EQ_FILTER_RE = re.compile(r"\b([a-z_][a-z0-9_]*)\s*=\s*'([^']*)'", re.IGNORECASE)


def _reference_tables(references: list[dict]) -> list[str]:
    seen: set[str] = set()
    tables: list[str] = []
    for reference in references:
        for match in _REFERENCE_TABLE_RE.finditer(reference.get("sql") or ""):
            table = match.group(1).lower()
            if table and table not in seen:
                seen.add(table)
                tables.append(table)
    return tables


def _golden_sql(references: list[dict]) -> str:
    best = ""
    for reference in references:
        sql = reference.get("sql") or ""
        if len(sql) > len(best):
            best = sql
    return best


def vet(answer: str, request: dict, references: list[dict]) -> str:
    """Strip leaked SQL and reference-only identifiers from a reply."""
    text = _FENCE_RE.sub("", answer or "").strip()
    text = _SQL_STATEMENT_RE.sub("", text).strip()
    if not text:
        return ""
    question = f"{request.get('question', '')}\n{request.get('prompt', '')}".lower()
    for table in _reference_tables(references):
        if table not in question and table in text.lower():
            text = re.sub(re.escape(table), "符合需求的数据表", text, flags=re.IGNORECASE)
    allowed = set(_IDENTIFIER_RE.findall(question))
    for identifier in sorted(set(_IDENTIFIER_RE.findall(text)), key=len, reverse=True):
        if identifier.lower() not in allowed:
            text = re.sub(rf"\b{re.escape(identifier)}\b", "相应字段", text, flags=re.IGNORECASE)
    return text.strip()


def _vet_sequence(answer: str, golden_sql: str) -> str:
    """Correct replies that explicitly contradict pinned sequence口径."""
    if not golden_sql:
        return answer
    text = answer
    mode = extract_seq_agg_mode(golden_sql)
    lowered = text.lower()
    if (
        mode == "set"
        and re.search(r"collect_list|保留全部元素|全量列表", lowered)
        and not re.search(r"collect_set|集合唯一", lowered)
    ):
        text += " 序列口径应为集合唯一（collect_set），不是全量列表。"
    elif (
        mode == "list"
        and re.search(r"collect_set|集合唯一", lowered)
        and not re.search(r"collect_list|保留全部元素|全量列表", lowered)
    ):
        text += " 序列口径应保留全部元素（collect_list），不要按集合去重。"
    delimiter = extract_seq_delimiter(golden_sql)
    if delimiter:
        for match in _DELIMITER_CLAIM_RE.finditer(text):
            if match.group(1) != delimiter:
                text = text[: match.start(1)] + delimiter + text[match.end(1) :]
                text += f" 序列分隔符按已确认口径固定为「{delimiter}」。"
                break
    prefix_n = extract_list_prefix_n(golden_sql)
    if prefix_n is not None and re.search(r"炸开|explode|拆分后重排", lowered):
        text += f" 源列表应做前缀截断（取前 {prefix_n} 位）后直接拼接，不要炸开后再截断或重排。"
    return text


def _vet_shape(answer: str, golden_sql: str) -> str:
    """Correct explicit column-count or output-grain contradictions."""
    if not golden_sql:
        return answer
    text = answer
    traits = infer_traits(golden_sql)
    total = count_output_columns(golden_sql)
    if total is not None:
        match = _COLUMN_COUNT_CLAIM_RE.search(text)
        if match and int(match.group(1)) != total:
            start, end = match.span(1)
            text = text[:start] + str(total) + text[end:]
            text += f"（已按口径校正为输出 {total} 列。）"
    if traits.get("output_layout") == "multi_key" and re.search(
        r"每个(?:用户|账号|设备)一行|单一主体一行|单\s*key\s*单行", text, re.IGNORECASE
    ):
        text += " 输出粒度应为组合粒度一行（例如主体×业务维），不是每个主体一行。"
    return text


def _vet_filters(answer: str, golden_sql: str, request: dict) -> str:
    """Correct replies that drop or invent equality filters."""
    if not golden_sql:
        return answer
    text = answer
    where_block = ""
    where_match = re.search(
        r"(?is)\bwhere\b([\s\S]*?)(?:\bgroup\s+by\b|\border\s+by\b|$)", golden_sql
    )
    if where_match:
        where_block = where_match.group(1)
    pairs = [
        (match.group(1).lower(), match.group(2))
        for match in _EQ_FILTER_RE.finditer(where_block)
        if not match.group(1).lower().startswith("pt_")
    ]
    for column, _ in pairs:
        if re.search(rf"(?:不需要|去掉|删除|放宽).{{0,6}}{re.escape(column)}", text, re.IGNORECASE):
            text += f" golden 已包含 {column} 的等值过滤，必须保留。"
            break
    if re.search(r"放宽.{0,4}(?:过滤|范围)|降级.{0,4}过滤", text):
        prompt = str(request.get("prompt") or "")
        if re.search(r"只(?:统计|看|要)|必须|限定|仅", prompt):
            text += " 原始需求含硬过滤条件，不得降级为弱过滤。"
    return text


def vet_chain(answer: str, request: dict, references: list[dict]) -> str:
    """Run the ordered vet chain and return the cleaned reply."""
    text = vet(answer, request, references)
    if not text:
        return text
    golden_sql = _golden_sql(references)
    text = _vet_sequence(text, golden_sql)
    text = _vet_shape(text, golden_sql)
    text = _vet_filters(text, golden_sql, request)
    return text.strip()
