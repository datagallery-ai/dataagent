"""Check CREATE/ALTER names against the word-root CSV after a file write."""

from __future__ import annotations

import json

import sqlglot
from servers.common.checks.word_roots import validate_word_roots
from servers.common.config import load_config
from servers.common.hook_io import additional_context, artifact_path, workspace
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError


def _names(sql: str, is_create: bool, is_alter: bool) -> list[str]:
    names: list[str] = []
    for statement in sqlglot.parse(sql, read="hive"):
        if is_alter and isinstance(statement, exp.Alter) and statement.args.get("kind") == "TABLE":
            for action in statement.args.get("actions") or []:
                if isinstance(action, exp.ColumnDef):
                    names.append(action.name)
                elif isinstance(action, exp.Schema):
                    names.extend(
                        column.name
                        for column in action.expressions
                        if isinstance(column, exp.ColumnDef)
                    )
            continue
        if not is_create or not isinstance(statement, exp.Create) or statement.kind != "TABLE":
            continue
        schema = statement.this
        if not isinstance(schema, exp.Schema) or not isinstance(schema.this, exp.Table):
            continue
        names.append(schema.this.name)
        names.extend(
            column.name for column in schema.expressions if isinstance(column, exp.ColumnDef)
        )
        properties = statement.args.get("properties")
        if properties:
            for partition in properties.find_all(exp.PartitionedByProperty):
                names.extend(column.name for column in partition.find_all(exp.ColumnDef))
    return list(dict.fromkeys(names))


def check_word_roots(payload: dict) -> dict | None:
    """Inject unmatched names as context; a missing CSV skips the check."""
    path, outside = artifact_path(payload, workspace(payload, create=False))
    if path is None or path.suffix.lower() != ".sql" or outside or not path.is_file():
        return None
    filename = path.name.lower()
    is_create, is_alter = filename.startswith("create_"), filename.startswith("alter_")
    if not (is_create or is_alter):
        return None
    try:
        sql = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        return additional_context(f"词根校验未完成：读取 {path.name} 失败：{exc}")
    try:
        names = _names(sql, is_create, is_alter)
    except (ParseError, TokenError) as exc:
        return additional_context(f"词根校验未完成：DDL 解析失败：{exc}；请先修正 DDL。")
    if not names:
        return None

    # Table/column names are compounds (``app_id``); the dictionary stores
    # single roots, so split on underscores and validate each root once.
    roots: list[str] = []
    for name in names:
        for root in name.lower().split("_"):
            if root and root not in roots:
                roots.append(root)
    config = load_config()
    report = validate_word_roots([{"english_name": root} for root in roots], config.word_roots_csv)
    if report.get("validation_status") == "skipped":
        return additional_context(
            "词根校验未完成，请配置有效的词典。" + report.get("error_msg", "")
        )
    if report.get("pass"):
        return None

    by_root = {
        item["english_name"]: item for item in report.get("results", []) if not item.get("found")
    }
    failures = []
    for name in names:
        failed = [root for root in name.lower().split("_") if root in by_root]
        if failed:
            failures.append(
                {
                    "name": name,
                    "failed_roots": failed,
                    "candidates": {root: by_root[root].get("candidates", []) for root in failed},
                }
            )
    return additional_context(
        "DDL 词根校验未通过，请根据业务含义和 candidates 修正以下名称：\n"
        + json.dumps(failures, ensure_ascii=False)
    )
