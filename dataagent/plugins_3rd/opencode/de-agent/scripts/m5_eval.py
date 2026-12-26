#!/usr/bin/env python3
"""Run the first N tasks from ``tasks.json`` through the plugin end to end.

Each task gets an isolated workspace and one non-interactive ``codeagent``
session.  The session runs with ``stream-json`` so the full trajectory is kept
in ``stdout.log``.  Besides structural signals (artifacts, delivery report,
NL2SQL staging), the report scores the generated SQL against the task's golden
SQL on deterministic structural dimensions: target table, source tables,
output columns and functions.  Golden files are read only for scoring and are
never copied into the plugin or the workspace.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import sqlglot
from sqlglot import exp

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
PROMPT_SUFFIX = (
    "\n\n请按 de-agent 插件工作流完成：先检索元数据，再产出 create_*.sql 与 "
    'insert_*.sql 到当前工作目录，并运行 check_sql(stage="delivery")。'
)


def _delivery_reports(workspace: Path) -> list[dict]:
    reports = []
    folder = workspace / "reports"
    if not folder.is_dir():
        return reports
    for path in sorted(folder.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if payload.get("checks", {}).get("stage") == "delivery":
            reports.append(payload)
    return reports


_INTERNAL_DIRS = {"state", "reports", "metadata", ".semantic"}


def _artifacts(workspace: Path, prefix: str) -> list[str]:
    """Find SQL artifacts anywhere except the internal evidence directories."""
    found = []
    for path in sorted(workspace.rglob(f"{prefix}*.sql")):
        relative = path.relative_to(workspace)
        if relative.parts[0] in _INTERNAL_DIRS:
            continue
        found.append(relative.as_posix())
    return found


def _evaluate(workspace: Path) -> dict:
    ddl = _artifacts(workspace, "create_")
    dml = _artifacts(workspace, "insert_")
    reports = _delivery_reports(workspace)
    return {
        "ddl_files": ddl,
        "dml_files": dml,
        "has_pair": bool(ddl and dml),
        "delivery_pass": any(item.get("status") == "PASS" for item in reports),
        "delivery_statuses": [item.get("status") for item in reports],
        "nl2sql_staging": sorted(
            path.name for path in (workspace / "state" / "nl2sql").glob("*.sql")
        ),
        "quality_review": any((workspace / "state" / "quality_reviews").glob("*.json")),
        "dataops_budget": (workspace / "state" / "dataops_budget.json").is_file(),
    }


_NOISE_FUNCS = {
    "and",
    "or",
    "not",
    "if",
    "case",
    "cast",
    "trycast",
    "paren",
    "alias",
    "column",
    "literal",
    "eq",
    "neq",
    "gt",
    "gte",
    "lt",
    "lte",
    "add",
    "sub",
    "mul",
    "div",
    "mod",
    "neg",
    "in",
    "between",
    "like",
    "ilike",
    "is",
    "distinct",
    "collate",
}


def _parse_sql(text: str) -> list:
    # Golden SQL sometimes uses unquoted scheduler macros
    # (``pt_d>=${start_time,-180,yyyyMMdd}``), which is not valid SQL.  Replace
    # them with a neutral token so structural comparison still works.
    sanitized = re.sub(r"\$\{[^}]*\}", "MACRO", text)
    sanitized = re.sub(r"\$[A-Za-z_][A-Za-z0-9_]*", "MACRO", sanitized)
    try:
        return sqlglot.parse(sanitized, read="spark")
    except Exception:  # noqa: BLE001 - a broken artifact must not abort the run
        return []


def _insert_of(stmts: list):
    for statement in stmts:
        insert = statement if isinstance(statement, exp.Insert) else statement.find(exp.Insert)
        if insert is not None:
            return insert
    return None


def _table_name(table: exp.Table) -> str:
    return (table.name or "").lower()


def _target_table(stmts: list) -> str | None:
    insert = _insert_of(stmts)
    if insert is None or not isinstance(insert.this, exp.Table):
        return None
    return _table_name(insert.this)


def _source_tables(stmts: list) -> set[str]:
    ctes = {
        str(cte.alias_or_name).lower() for statement in stmts for cte in statement.find_all(exp.CTE)
    }
    target = _target_table(stmts)
    sources = set()
    for statement in stmts:
        for table in statement.find_all(exp.Table):
            name = _table_name(table)
            if not name or name == target or name in ctes:
                continue
            sources.add(name)
    return sources


def _output_columns(stmts: list) -> set[str]:
    insert = _insert_of(stmts)
    if insert is None:
        return set()
    expression = insert.expression
    # ``INSERT ... SELECT ... UNION ALL SELECT ...`` parses as a Union; use the
    # first branch, which carries the output aliases.
    if isinstance(expression, exp.Union):
        expression = expression.left
    if not isinstance(expression, exp.Select):
        return set()
    return {
        str(item.alias_or_name).lower() for item in expression.expressions if item.alias_or_name
    }


def _ddl_columns(text: str) -> set[str]:
    for statement in _parse_sql(text):
        create = statement if isinstance(statement, exp.Create) else statement.find(exp.Create)
        if create is None or not isinstance(create.this, exp.Schema):
            continue
        return {
            str(column.name).lower()
            for column in create.this.expressions
            if isinstance(column, exp.ColumnDef) and not str(column.name).lower().startswith("pt_")
        }
    return set()


def _function_name(function: exp.Func) -> str:
    if isinstance(function, exp.Anonymous):
        return str(function.name or "").lower()
    return str(function.sql_name() or function.key or "").lower()


def _functions(stmts: list) -> set[str]:
    return (
        {
            _function_name(function)
            for statement in stmts
            for function in statement.find_all(exp.Func)
        }
        - _NOISE_FUNCS
        - {""}
    )


def _partition_columns(stmts: list) -> set[str]:
    columns = set()
    for statement in stmts:
        for where in statement.find_all(exp.Where):
            for column in where.find_all(exp.Column):
                name = str(column.name).lower()
                if name.startswith("pt_"):
                    columns.add(name)
    return columns


def _jaccard(expected: set[str], actual: set[str]) -> float:
    if not expected and not actual:
        return 1.0
    if not expected or not actual:
        return 0.0
    return len(expected & actual) / len(expected | actual)


def _tokens(value: str) -> set[str]:
    return {part for part in value.lower().split("_") if part}


def _normalized(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def _token_similarity(expected: str, actual: str) -> float:
    """Compare names by tokens and by characters.

    Golden names often concatenate words (``appthirdtype_7dlist``) while a
    generated name splits them (``app_sub_type_7d_list``); character similarity
    keeps that from looking like a completely different column.
    """
    token_score = _jaccard(_tokens(expected), _tokens(actual))
    left, right = _normalized(expected), _normalized(actual)
    if not left or not right:
        return token_score
    char_score = difflib.SequenceMatcher(None, left, right).ratio()
    return max(token_score, char_score)


def _fuzzy_set_similarity(expected: set[str], actual: set[str]) -> float:
    """Average best token overlap per expected item, scaled by count coverage.

    Golden names and generated names often differ only by a conventional prefix
    (``ubr_``) or a target-table suffix, so exact set equality would punish
    semantically equivalent SQL.  This keeps the comparison structural without
    requiring the model to guess an unstated naming convention.
    """
    if not expected and not actual:
        return 1.0
    if not expected or not actual:
        return 0.0
    matches = [max(_token_similarity(item, other) for other in actual) for item in expected]
    coverage = min(len(actual), len(expected)) / max(len(actual), len(expected))
    return (sum(matches) / len(matches)) * coverage


def _preferred_artifact(workspace: Path, prefix: str) -> Path | None:
    names = _artifacts(workspace, prefix)
    if not names:
        return None
    return workspace / names[0]


def _ddl_table(path: Path) -> str | None:
    for statement in _parse_sql(path.read_text(encoding="utf-8")):
        create = statement if isinstance(statement, exp.Create) else statement.find(exp.Create)
        if create is not None and isinstance(create.this, exp.Schema):
            table = create.this.this
            if isinstance(table, exp.Table):
                return _table_name(table)
    return None


def _preferred_ddl(workspace: Path, dml_path: Path | None) -> Path | None:
    """Prefer the DDL whose table matches the INSERT target.

    A session may leave more than one DDL draft behind; picking the first file
    alphabetically would score the wrong schema.
    """
    names = _artifacts(workspace, "create_")
    if not names:
        return None
    paths = [workspace / name for name in names]
    if dml_path is not None:
        target = _target_table(_parse_sql(dml_path.read_text(encoding="utf-8")))
        if target:
            for path in paths:
                if _ddl_table(path) == target:
                    return path
    return paths[0]


def _golden_score(workspace: Path, task: dict, tasks_root: Path) -> dict:
    golden_path = tasks_root / str(task.get("golden_sql_path") or "")
    if not golden_path.is_file():
        return {"available": False}
    dml_path = _preferred_artifact(workspace, "insert_")
    if dml_path is None:
        return {"available": True, "score": 0.0, "pass": False, "reason": "no insert SQL"}
    generated = _parse_sql(dml_path.read_text(encoding="utf-8"))
    golden = _parse_sql(golden_path.read_text(encoding="utf-8"))
    if not generated or not golden:
        return {"available": True, "score": 0.0, "pass": False, "reason": "unparsable SQL"}

    target_generated = _target_table(generated)
    target_golden = _target_table(golden)
    target_match = bool(target_generated and target_generated == target_golden)

    schema_path = tasks_root / str(task.get("golden_schema_path") or "")
    expected_sources: set[str] = set()
    if schema_path.is_file():
        try:
            payload = json.loads(schema_path.read_text(encoding="utf-8"))
            expected_sources = {
                str(item.get("table") or "").split(".")[-1].lower()
                for item in payload
                if item.get("table")
            }
        except (OSError, ValueError):
            expected_sources = set()
    if not expected_sources:
        expected_sources = _source_tables(golden)

    ddl_path = _preferred_ddl(workspace, dml_path)
    actual_columns = (
        _ddl_columns(ddl_path.read_text(encoding="utf-8"))
        if ddl_path is not None
        else _output_columns(generated)
    )
    expected_columns = _output_columns(golden)
    components = {
        "target_match": 1.0 if target_match else 0.0,
        "target_similarity": _token_similarity(target_golden or "", target_generated or ""),
        "source_jaccard": _jaccard(expected_sources, _source_tables(generated)),
        "column_similarity": _fuzzy_set_similarity(expected_columns, actual_columns),
        "function_jaccard": _jaccard(_functions(golden), _functions(generated)),
        "partition_jaccard": _jaccard(_partition_columns(golden), _partition_columns(generated)),
    }
    # A golden branch whose output columns cannot be extracted (e.g. only one
    # UNION branch carries aliases) must not be scored as "zero columns"; drop
    # that dimension and renormalize the rest.
    weights = {
        "target_similarity": 0.10,
        "source_jaccard": 0.30,
        "column_similarity": 0.30,
        "function_jaccard": 0.20,
        "partition_jaccard": 0.10,
    }
    if not expected_columns:
        weights.pop("column_similarity")
    total_weight = sum(weights.values())
    score = sum(components[key] * weight for key, weight in weights.items()) / total_weight
    source_ok = not expected_sources or components["source_jaccard"] >= 0.8
    return {
        "available": True,
        "score": round(score, 4),
        "pass": source_ok and score >= 0.7,
        "target_generated": target_generated,
        "target_golden": target_golden,
        "expected_sources": sorted(expected_sources),
        "actual_sources": sorted(_source_tables(generated)),
        "expected_columns": sorted(expected_columns),
        "actual_columns": sorted(actual_columns),
        "expected_functions": sorted(_functions(golden)),
        "actual_functions": sorted(_functions(generated)),
        **components,
    }


def _main_result(text: str) -> dict:
    """Return the main session's result event.

    Background subagents also emit ``result`` events after the main session's
    final result, so the last event is usually a short notification.  The main
    session has the most turns.
    """
    result: dict = {}
    for line in text.splitlines():
        try:
            candidate = json.loads(line)
        except ValueError:
            continue
        if not isinstance(candidate, dict) or candidate.get("type") != "result":
            continue
        if (candidate.get("num_turns") or 0) >= (result.get("num_turns") or 0):
            result = candidate
    return result


def _run_one(task: dict, out: Path, timeout: int, tasks_root: Path, score: bool = True) -> dict:
    name = str(task.get("name") or task.get("task_id"))
    workspace = out / name
    # A previous attempt must not leave SQL or delivery reports behind: they
    # would be counted as this session's output.
    if workspace.exists():
        shutil.rmtree(workspace)
    workspace.mkdir(parents=True)
    prompt = str(task.get("query") or "") + PROMPT_SUFFIX
    (workspace / "prompt.txt").write_text(prompt, encoding="utf-8")
    # The plugin's MCP servers are launched as ``python3``.  Run them with the
    # same interpreter as this script so ``mcp`` is importable; otherwise every
    # MCP tool silently fails and subagents fall back to filesystem guessing.
    interpreter_bin = str(Path(sys.executable).parent)
    env = {
        **os.environ,
        "PATH": interpreter_bin + os.pathsep + os.environ.get("PATH", ""),
        "DE_AGENT_PYTHON": sys.executable,
        "DE_AGENT_WORKSPACE": str(workspace),
        # Fair evaluation: do not let a run read unrelated local artifacts or
        # another session's outputs.
        "DE_AGENT_READ_SCOPE": "on",
        "DE_AGENT_READ_SCOPE_STRICT": "1",
        # A malformed tool_use can otherwise block an MCP call for the default
        # five minutes; fail fast so the model can retry instead of stalling.
        "MCP_STDIO_TOOL_TIMEOUT": os.environ.get("MCP_STDIO_TOOL_TIMEOUT", "120000"),
        # HITL cannot ask a human here; make the degradation explicit instead
        # of letting the model retry AskUserQuestion or silently invent an answer.
        "DE_AGENT_NON_INTERACTIVE": "1",
    }
    command = [
        "codeagent",
        "-p",
        prompt,
        "--plugin-dir",
        str(PLUGIN_ROOT),
        "--skip-safe-check",
        "--add-dir",
        str(workspace),
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-hook-events",
        "--no-session-persistence",
    ]
    record: dict = {"name": name, "task_id": task.get("task_id")}
    # Stream straight to disk: a full trajectory is far too large to hold in
    # memory, and writing live keeps the partial trace even if we time out.
    stdout_path = workspace / "stdout.log"
    stderr_path = workspace / "stderr.log"
    with (
        stdout_path.open("w", encoding="utf-8") as stdout_file,
        stderr_path.open("w", encoding="utf-8") as stderr_file,
    ):
        process = subprocess.Popen(
            command,
            cwd=workspace,
            env=env,
            stdout=stdout_file,
            stderr=stderr_file,
            text=True,
        )
        try:
            process.wait(timeout=timeout)
            record["returncode"] = process.returncode
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            record["returncode"] = "timeout"
    result = _main_result(stdout_path.read_text(encoding="utf-8"))
    return _write_record(workspace, task, tasks_root, record["returncode"], result, score=score)


def _write_record(
    workspace: Path,
    task: dict,
    tasks_root: Path,
    returncode,
    result: dict,
    score: bool = True,
) -> dict:
    record = {
        "name": str(task.get("name") or task.get("task_id")),
        "task_id": task.get("task_id"),
        "returncode": returncode,
        "result": {
            key: result.get(key)
            for key in ("subtype", "is_error", "num_turns", "duration_ms", "result")
        },
        "evaluation": _evaluate(workspace),
        "golden": (
            _golden_score(workspace, task, tasks_root)
            if score
            else {"available": False, "reason": "generation-only"}
        ),
    }
    record["elapsed_seconds"] = round((record["result"].get("duration_ms") or 0) / 1000, 1)
    (workspace / "metadata.json").write_text(
        json.dumps(
            {
                "task": task,
                "returncode": record["returncode"],
                "result": record["result"],
                "evaluation": record["evaluation"],
                "golden": record["golden"],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return record


def _rescore(task: dict, out: Path, tasks_root: Path) -> dict | None:
    """Re-evaluate an existing workspace without running a new session."""
    name = str(task.get("name") or task.get("task_id"))
    workspace = out / name
    if not (workspace / "stdout.log").is_file():
        return None
    returncode = None
    metadata = workspace / "metadata.json"
    if metadata.is_file():
        try:
            returncode = json.loads(metadata.read_text(encoding="utf-8")).get("returncode")
        except (OSError, ValueError):
            returncode = None
    result = _main_result((workspace / "stdout.log").read_text(encoding="utf-8"))
    return _write_record(workspace, task, tasks_root, returncode, result)


def _markdown(records: list[dict], count: int) -> str:
    passed = sum(1 for item in records if item["evaluation"]["delivery_pass"])
    paired = sum(1 for item in records if item["evaluation"]["has_pair"])
    golden_ok = sum(1 for item in records if item.get("golden", {}).get("pass"))
    scored = [
        item["golden"]["score"] for item in records if item.get("golden", {}).get("available")
    ]
    average = round(sum(scored) / len(scored), 4) if scored else 0.0
    lines = [
        f"# M5 端到端评测（前 {count} 题）",
        "",
        f"- 产出 DDL/INSERT 成对：{paired}/{len(records)}",
        f"- 交付检查 PASS：{passed}/{len(records)}",
        f"- Golden 结构评分通过：{golden_ok}/{len(records)}，平均分 {average}",
        "",
        "| 题号 | 返回码 | DDL | INSERT | delivery | golden | 耗时(s) |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for item in records:
        evaluation = item["evaluation"]
        golden = item.get("golden") or {}
        lines.append(
            f"| {item['name']} | {item.get('returncode')} | "
            f"{len(evaluation['ddl_files'])} | {len(evaluation['dml_files'])} | "
            f"{'PASS' if evaluation['delivery_pass'] else '-'} | "
            f"{golden.get('score', '-')} | "
            f"{item.get('elapsed_seconds', '')} |"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tasks", required=True, help="path to tasks.json")
    parser.add_argument("--count", type=int, default=33)
    parser.add_argument("--offset", type=int, default=0, help="skip the first N tasks")
    parser.add_argument("--out", required=True, help="output directory")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--timeout", type=int, default=600, help="seconds per task")
    parser.add_argument(
        "--rescore",
        action="store_true",
        help="re-evaluate existing workspaces instead of running sessions",
    )
    parser.add_argument(
        "--generate-only",
        action="store_true",
        help="run sessions without reading golden; score later with --rescore",
    )
    args = parser.parse_args(argv[1:])

    tasks_path = Path(args.tasks).resolve()
    tasks_root = tasks_path.parent
    tasks = json.loads(tasks_path.read_text(encoding="utf-8"))[
        args.offset : args.offset + args.count
    ]
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)

    if args.rescore:
        records = [_rescore(task, out, tasks_root) for task in tasks]
        records = [item for item in records if item is not None]
        (out / "summary.json").write_text(
            json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (out / "summary.md").write_text(_markdown(records, len(tasks)), encoding="utf-8")
        print(f"rescored {len(records)} tasks -> {out / 'summary.md'}")
        return 0

    probe = subprocess.run(
        [sys.executable, "-c", "import mcp"],
        capture_output=True,
        text=True,
    )
    if probe.returncode != 0:
        print(
            "当前 Python 缺少 mcp 依赖，插件 MCP 工具将不可用；"
            "请用已安装 requirements.txt 的解释器运行本脚本。",
            file=sys.stderr,
        )
        return 2

    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        records = list(
            pool.map(
                lambda task: _run_one(
                    task,
                    out,
                    args.timeout,
                    tasks_root,
                    score=not args.generate_only,
                ),
                tasks,
            )
        )
    (out / "summary.json").write_text(
        json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out / "summary.md").write_text(_markdown(records, len(tasks)), encoding="utf-8")
    print(f"wrote {out / 'summary.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
