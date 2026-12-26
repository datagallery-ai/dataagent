"""Hooks for the local historical-SQL retrieval subagent.

``prepare_search`` refuses to start the child when the feature is disabled or
the corpus is not prepared, and otherwise injects the absolute corpus path.
``guard_files`` keeps the child inside that corpus.  ``prepare_nl2sql`` validates
an explicit, bounded ``history_sql_reference`` in the NL2SQL JSON contract.
"""

from __future__ import annotations

import json
from pathlib import Path

from servers.common.config import load_config, plugin_root
from servers.common.history_sql import corpus_files
from servers.common.hook_io import deny, updated_input, workspace
from servers.common.validation.schema_ir import session_ddl_schemas

REFERENCE_NOTICE = (
    "历史 SQL 仅为未验证的写法参考，不是已确认业务口径。"
    "不得据此补充或覆盖用户需求、DataTaskIR 或口径冻结表；冲突时遵循用户需求与已确认 IR。"
)
_SUBAGENT = "history-sql-recall"
_READ_TOOLS = {"Read", "Glob", "Grep"}
_MARKER = "历史SQL语料根目录（只读）"


def _is_history_agent(payload: dict) -> bool:
    return str(payload.get("agent_type") or "").endswith(_SUBAGENT)


def _corpus_ready() -> tuple[Path | None, str, str]:
    config = load_config()
    if not config.history_sql_enabled:
        return None, "disabled", "历史SQL检索功能未启用；这不是已检索但无匹配。跳过引用。"
    root = config.history_sql_corpus.resolve()
    if not corpus_files(root):
        return (
            None,
            "not_ready",
            "历史SQL语料未准备或没有 SQL 文件；先运行 scripts/download_history_sql.py。",
        )
    return root, "ready", ""


def prepare_search(payload: dict) -> dict | None:
    """Reject disabled/unprepared searches and inject the corpus path."""
    if payload.get("tool_name") not in {"Task", "Agent"}:
        return None
    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return None
    if not str(tool_input.get("subagent_type") or "").endswith(_SUBAGENT):
        return None
    root, status, message = _corpus_ready()
    if root is None:
        return deny(f"{status}: {message}")
    # CodeAgent's Agent tool carries the real task in ``prompt``; AgentKit used
    # ``description``.  Inject into both so either calling convention works.
    description = str(tool_input.get("description") or "")
    prompt = str(tool_input.get("prompt") or "")
    if _MARKER in prompt or _MARKER in description:
        return None
    suffix = (
        f"\n\n{_MARKER}：{root}\n"
        "Glob/Grep 必须显式指定上述 path；只读此语料目录和 history-sql-retrieval skill。\n"
        f"{REFERENCE_NOTICE}"
    )
    updated = {**tool_input, "description": f"{description}{suffix}"}
    if prompt:
        updated["prompt"] = f"{prompt}{suffix}"
    return updated_input(updated)


def _allowed_artifact(path: Path) -> bool:
    """Native large-result spill files live under the session's tool-results dir."""
    return "tool-results" in path.parts and ".cac" in path.parts


def guard_files(payload: dict) -> dict | None:
    """Allow only corpus/skill/artifact reads for the history subagent."""
    if payload.get("tool_name") not in _READ_TOOLS or not _is_history_agent(payload):
        return None
    root, status, message = _corpus_ready()
    if root is None:
        return deny(f"{status}: {message}")
    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return deny("历史SQL子代理只允许文件读取与检索。")
    name = payload.get("tool_name")
    value = tool_input.get("file_path" if name == "Read" else "path")
    if not isinstance(value, str) or not value.strip():
        return deny("历史SQL检索必须显式传入语料目录的绝对路径。")
    path = Path(value).expanduser()
    if not path.is_absolute():
        return deny("历史SQL检索必须使用绝对路径，不能用会话输出目录代替语料目录。")
    path = path.resolve()
    skill = plugin_root() / "skills" / "history-sql-retrieval" / "SKILL.md"
    if name == "Read" and path == skill.resolve():
        return None
    if name == "Read" and _allowed_artifact(path):
        return None
    if not path.is_relative_to(root):
        return deny(f"路径不在历史SQL语料目录内，已拒绝。正确的历史SQL语料目录： {str(root)}")
    if name == "Read" and path.suffix.lower() != ".sql":
        return deny("历史SQL子代理只允许读取语料目录中的 .sql 文件。")
    if name == "Glob":
        pattern = str(tool_input.get("pattern") or "")
        if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
            return deny("Glob pattern 必须是相对于语料目录的相对模式，且不能包含 ..。")
    return None


def prepare_nl2sql(payload: dict) -> dict | None:
    """Validate the NL2SQL JSON contract and guarantee a ``prompt`` field."""
    if payload.get("tool_name") not in {"Task", "Agent"}:
        return None
    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return None
    if not str(tool_input.get("subagent_type") or "").endswith("nl2sql"):
        return None
    # CodeAgent's Agent tool carries the real task in ``prompt``; AgentKit used
    # ``description``.  Prefer ``prompt`` so the JSON contract is validated
    # wherever the caller put it.
    raw = str(tool_input.get("prompt") or tool_input.get("description") or "").strip()
    if not raw.startswith("{"):
        return deny("nl2sql 需要 JSON prompt，包含 question 和 source_table。")
    try:
        request = json.loads(raw)
    except ValueError:
        return deny("nl2sql 的 prompt 必须是合法 JSON。")
    if not isinstance(request, dict):
        return deny("nl2sql 的 prompt 必须是 JSON 对象。")
    reference = request.get("history_sql_reference")
    if reference is not None:
        config = load_config()
        if not config.history_sql_enabled:
            return deny("history_sql_reference 已提供，但 history_sql.enabled=false。")
        if not isinstance(reference, str) or not reference.strip():
            return deny("history_sql_reference 必须是非空字符串。")
        if len(reference) > config.history_sql_max_reference_chars:
            return deny(
                f"history_sql_reference 超过 {config.history_sql_max_reference_chars} 字符上限。"
            )
    # A table this session just created is not in the metadata service yet.
    # Attach the columns from its CREATE TABLE file so a downstream unit can
    # reference it; the subagent still prefers metadata evidence when present.
    changed = False
    sources = request.get("source_table")
    if isinstance(sources, list) and not request.get("session_ddl_schema"):
        found = session_ddl_schemas(
            workspace(payload, create=False), [str(table) for table in sources]
        )
        if found:
            request = {**request, "session_ddl_schema": found}
            changed = True

    import re

    from servers.common.checks import lifecycle
    from servers.common.checks.hitl.tables import read_rejected
    from servers.common.checks.ir_render import render_fields

    root = workspace(payload, create=False)
    cfg = load_config()
    if (
        not isinstance(request.get("question"), str)
        or not request["question"].strip()
        or not isinstance(sources, list)
        or not sources
        or not all(
            isinstance(t, str) and re.fullmatch(r"[a-z_]\w*\.[a-z_]\w*", t) and t == t.lower()
            for t in sources
        )
    ):
        return deny("请提供问题和小写 db.table 来源表清单")
    target = str(request.get("target_table") or "").lower()
    names = set(re.findall(r"\b[a-z_]\w*\.[a-z_]\w*\b", request["question"].lower())) - set(sources)
    if not target and len(names) == 1:
        target = names.pop()
    if not re.fullmatch(r"[a-z_]\w*\.[a-z_]\w*", target) or target in sources:
        return deny("请明确唯一目标 target_table，并与来源表分开")
    request.update(
        target_table=target,
        workspace=str(root),
        original_question=lifecycle.turn(root).get("prompt", ""),
    )
    if set(sources) & set(read_rejected(root)):
        return deny("来源包含用户已拒绝的表，需重新选表")
    records = lifecycle.evidence(root, cfg)
    found = session_ddl_schemas(root, sources)
    request["session_ddl_schema"] = found
    schema = {
        r["query"]: r["source"]
        for r in records
        if r["kind"] == "schema" and r.get("payload") and r["query"] in sources
    }
    missing = set(sources) - set(schema) - set(found)
    if missing:
        return deny("先用 get_table_schema 取证：" + ",".join(sorted(missing)))
    request["schema_evidence"] = schema
    request["join_evidence"] = [
        r["source"]
        for r in records
        if r["kind"] == "joins" and r["query"] and set(r["query"]) <= set(sources)
    ]
    request.pop("data_task_ir", None)
    if cfg.ir_enabled:
        status = lifecycle.refresh(root, cfg)
        if not status["ok"]:
            return deny(lifecycle.instruction(status))
        if status["status"] == "committed":
            request["data_task_ir"] = render_fields(
                lifecycle.snapshot(root)["fields"], constraints=True
            )
    changed = True
    # CodeAgent requires ``prompt``.  Older callers put the JSON in
    # ``description`` only; move it over instead of failing the tool call.
    if not str(tool_input.get("prompt") or "").strip() or changed:
        updated = {
            **tool_input,
            "prompt": json.dumps(request, ensure_ascii=False),
        }
        if str(tool_input.get("description") or "").strip().startswith("{"):
            updated["description"] = "nl2sql"
        return updated_input(updated)
    return None
