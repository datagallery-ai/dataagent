# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# ============================================================================
"""Adapt data-engineering evidence at NL2SQL's per-task boundaries."""

import json
import logging
import re
from pathlib import Path

import sqlglot
from hooks.history_sql import reference_context
from langchain_core.messages import ToolMessage
from sqlglot import exp
from utils.checks import _validate_ddl_comprehensive
from utils.data_task_ir.core import get_ir_context
from utils.data_task_ir.runtime import ir_enabled
from utils.evidence import model_evidence
from utils.schema_ddl import ddl_to_schema_ir, source_schemas_to_ddl
from utils.sql_checker_static import parse_artifact
from utils.sql_identifiers import target_table_parts

from dataagent import SubagentServices

logger = logging.getLogger(__name__)


def prepare_input(state, runtime, *, params):
    """Prepare this task's explicit source_table selection, UDFs, target DDL and SQL rules."""
    context = runtime.context
    question, source_table = _task_arguments(state.get("question", ""))
    selected = set(source_table)
    records = model_evidence(context)
    schemas = {}
    supporting = []
    for record in records:
        kind = record.get("kind")
        if kind == "schema" and record.get("query") in selected:
            schemas[record.get("query")] = record.get("payload")
        elif kind == "udf":
            supporting.append(record)
        elif kind == "retrieve":
            tables = [
                table
                for table in record.get("payload", {}).get("tables", [])
                if table.get("table") in selected
            ]
            if tables:
                supporting.append({**record, "payload": {"tables": tables}})
        elif kind == "joins":
            queried = [table for table in record.get("query", []) if table in selected]
            if queried:
                joins = _selected_joins(record.get("payload", []), selected)
                supporting.append({**record, "query": queried, "payload": joins})
    missing = [table for table in source_table if not schemas.get(table)]
    if missing:
        # A table this session just created is not in the metadata service yet.
        # Its DDL file is the only source of its columns, so read it from there
        # before giving up: without this, a downstream unit cannot reference an
        # upstream unit's table at all.
        from_session = _session_ddl_schemas(context, missing)
        schemas.update(from_session)
        missing = [table for table in source_table if not schemas.get(table)]
    if missing:
        raise ValueError(
            f"Missing source schema evidence for {missing}; "
            "run metadata-recall and get_table_schema for these tables first"
        )
    ddl = _select_ddl(context, question)
    errors = _validate_ddl_comprehensive(ddl)
    if errors:
        raise ValueError("Fix target DDL before generating INSERT: " + "; ".join(errors))
    rules = (
        Path(__file__).resolve().parents[1] / "skills/sql-rules/references/dml_rules.md"
    ).read_text(encoding="utf-8")
    evidence = {
        "source_table": source_table,
        "target_ddl_path": str(ddl),
        "target_ddl": ddl.read_text(encoding="utf-8"),
        "semantic": supporting,
    }
    history_reference = reference_context(context, state.get("question", ""))
    if history_reference is not None:
        evidence["history_sql_reference"] = history_reference
    ir_context = get_ir_context(context) if ir_enabled(context) else ""
    if ir_context:
        evidence["data_task_ir"] = ir_context
    join_relations = [
        relation
        for record in supporting
        if record.get("kind") == "joins"
        for relation in record.get("payload", [])
    ]
    return {
        "question": question,
        "schema_str": source_schemas_to_ddl(
            {table: schemas[table] for table in source_table}, join_relations
        ),
        "evidence": json.dumps(evidence, ensure_ascii=False),
        "sql_rules": rules + "\n只生成与目标 DDL 完全对应的一条 INSERT SQL。禁止执行 SQL。",
    }


def _session_ddl_schemas(context, tables: list[str]) -> dict[str, dict]:
    """Read the schema of tables this session created from their DDL files.

    A table that this session produced does not exist in the metadata service
    yet, so the DDL file is the only place its columns are written down.
    """
    wanted: dict[str, list[str]] = {}
    for table in tables:
        wanted.setdefault(table.casefold(), []).append(table)
    schemas: dict[str, dict] = {}
    root = context.session.outputs.resolve()
    for path in sorted(root.rglob("create_*.sql")):
        if not path.resolve().is_relative_to(root):
            continue
        try:
            sql = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for table, columns in ddl_to_schema_ir(sql).items():
            for requested in wanted.get(table.casefold(), ()):
                schemas[requested] = columns
    return schemas


def _task_arguments(description):
    try:
        arguments = json.loads(description)
    except (ValueError, TypeError):
        arguments = None
    if not isinstance(arguments, dict):
        raise ValueError(
            'NL2SQL task description must be JSON: {"question": "...", "source_table": ["db.table"]}'
        )
    question = arguments.get("question")
    source_table = arguments.get("source_table")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("NL2SQL task question must be a non-empty string")
    if not isinstance(source_table, list) or not source_table:
        raise ValueError(
            "NL2SQL task source_table must be a non-empty list of selected db.table names"
        )
    for table in source_table:
        if (
            not isinstance(table, str)
            or re.fullmatch(r"[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*", table) is None
        ):
            raise ValueError("NL2SQL task source_table must contain lowercase db.table identifiers")
    return question.strip(), list(dict.fromkeys(source_table))


def _selected_joins(payload, selected):
    joins = []
    for relation in payload:
        if _endpoint_table(relation.get("src", "")) not in selected:
            continue
        targets = [
            column
            for column in relation.get("target_column", [])
            if _endpoint_table(column) in selected
        ]
        if targets:
            joins.append({**relation, "target_column": targets})
    return joins


def _endpoint_table(endpoint):
    return ".".join(endpoint.split("@", 1)[0].split(".")[:2])


def finish_output(result, runtime, *, params):
    """Save generated INSERT as a session artifact and preserve workflow failures."""
    if result.get("error"):
        return result
    sql = result.get("sql", "").strip()
    dialect = "hive"
    # Scheduler substitutions are not SQL tokens; normalize only the parse copy.
    parsed = sqlglot.parse(re.sub(r"\$\{[^}]+\}", "scheduler_value", sql), read=dialect)
    if len(parsed) != 1 or not isinstance(parsed[0], exp.Insert):
        raise ValueError("NL2SQL must return exactly one INSERT statement")
    actual_parts = target_table_parts(parsed[0])
    if len(actual_parts) < 2:
        raise ValueError("Generated INSERT must use a fully qualified target table")
    ddl = _select_ddl(runtime.context, result.get("question", ""))
    expected_parts = _ddl_table_parts(ddl)
    actual = ".".join(actual_parts)
    if actual_parts != expected_parts:
        raise ValueError(
            f"INSERT target {actual} differs from target DDL {'.'.join(expected_parts)}"
        )
    try:
        sql = sqlglot.parse_one(sql, read=dialect).sql(dialect=dialect, pretty=True)
    except Exception:
        try:
            import sqlparse

            sql = sqlparse.format(sql, reindent=True, keyword_case="upper")
        except Exception:
            logger.warning("SQL cannot be reformatted.")
    folder = runtime.context.session.outputs / "sql"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"insert_{actual}.sql"
    path.write_text(sql + "\n", encoding="utf-8")
    return {**result, "artifact_path": str(path), "ddl_path": str(ddl)}


def _ddl_table(path):
    parts = _ddl_table_parts(path)
    if len(parts) < 2:
        raise ValueError(f"Target DDL in {path.name} must use a fully qualified table")
    return ".".join(parts)


def _ddl_table_parts(path):
    """Read a single CREATE TABLE, reporting the offending file on any parse failure."""
    try:
        return target_table_parts(parse_artifact(path.read_text(encoding="utf-8"), "ddl"))
    except (ValueError, OSError, sqlglot.errors.SqlglotError) as exc:
        raise ValueError(f"Cannot read or parse target DDL {path}: {exc}") from exc


def _select_ddl(context, question):
    root = context.session.outputs.resolve()
    candidates = sorted(
        path for path in root.rglob("create_*.sql") if path.resolve().is_relative_to(root)
    )
    named = []
    errors = {}
    for path in candidates:
        try:
            parts = _ddl_table_parts(path)
        except ValueError as exc:
            errors[path] = exc
            continue
        pattern = r"\s*\.\s*".join(rf"`?{re.escape(part)}`?" for part in parts)
        if re.search(rf"(?<![\w.]){pattern}(?![\w.])", question, re.IGNORECASE):
            named.append(path)
    # Keep all candidates in the fallback: a broken draft may be the intended target.
    selected = named or candidates
    if len(selected) != 1:
        details = "; ".join(str(error) for error in errors.values())
        raise ValueError(
            "Write one create_*.sql, or name exactly one target table in the task description"
            + (f". Invalid candidates: {details}" if details else "")
        )
    if selected[0] in errors:
        raise errors[selected[0]]
    return selected[0]


def _is_task(call):
    return call["name"] == "task" and call.get("args", {}).get("subagent_type") == "nl2sql"


def before_task(request, *, params):
    """Supply evidence as task input; never configure the NL2SQL plugin."""
    if not _is_task(request.tool_call):
        return None
    try:
        inputs = prepare_input(
            {"question": request.tool_call["args"].get("description", "")},
            request.runtime,
            params=params,
        )
    except (ValueError, OSError, sqlglot.errors.SqlglotError) as exc:
        return ToolMessage(
            content=f"NL2SQL task input: {exc}. Correct the task input and retry.",
            name=request.tool_call["name"],
            tool_call_id=request.tool_call["id"],
            status="error",
        )
    return SubagentServices.with_task_input(request, inputs)


def after_task(request, result, *, params):
    """Register the generated INSERT while retaining native tool/state correlation."""
    from dataclasses import replace

    from langchain_core.messages import ToolMessage
    from langgraph.types import Command

    if not _is_task(request.tool_call):
        return None
    if isinstance(result, list):
        # Preserve reducer deltas, including both approval records, in their original order.
        return [
            after_task(request, item, params=params)
            if isinstance(item, Command) and isinstance(item.update, dict)
            else item
            for item in result
        ]
    if isinstance(result, Command) and "messages" not in result.update:
        return result
    messages = result.update.get("messages", []) if isinstance(result, Command) else [result]
    updated = []
    for message in messages:
        if not isinstance(message, ToolMessage) or message.tool_call_id != request.tool_call["id"]:
            updated.append(message)
            continue
        try:
            payload = json.loads(message.text)
        except (ValueError, TypeError):
            updated.append(message)
            continue
        if not isinstance(payload, dict) or payload.get("error"):
            updated.append(message)
            continue
        try:
            payload = finish_output(payload, request.runtime, params=params)
        except (ValueError, OSError, sqlglot.errors.SqlglotError) as exc:
            payload = {**payload, "error": str(exc)}
        updated.append(
            message.model_copy(
                update={
                    "content": json.dumps(payload, ensure_ascii=False),
                    "status": "error" if payload.get("error") else message.status,
                }
            )
        )
    if isinstance(result, Command):
        return replace(result, update={**result.update, "messages": updated})
    return updated[0]
