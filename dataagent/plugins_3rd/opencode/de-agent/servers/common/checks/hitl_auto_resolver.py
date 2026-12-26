"""CodeAgent-backed HITL auto resolver (stage one).

The hook process cannot ask a person and cannot call a model directly (the
plugin's Python layer is model-free by design).  This module bridges the gap:
it turns one ``AskUserQuestion`` call into a bounded prompt, asks a bare
``codeagent -p`` subprocess for a reply, and returns a ``PreToolUse`` denial
whose reason carries the answer back to the main agent.

Budget and de-duplication mirror the legacy ``hitl_answers`` module: answers
are counted per auto-resolver turn, identical normalized questions reuse the
earlier reply, and exhausted budgets converge instead of asking forever.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from ..config import _home_dir
from ..history_sql import corpus_files
from ..session_paths import (
    artifacts_manifest_path,
    evidence_manifest_path,
    ir_path,
)
from .hitl import build_prompt as _build_action_prompt
from .hitl import (
    classify_question,
    is_column_enumeration_ask,
    programmatic_answer,
    read_confirmed,
    read_rejected,
    vet,
    vet_chain,
)
from .hitl import ensure_subask_coverage as _ensure_subask_coverage
from .hitl.prompts import SYSTEM_PROMPT as _SYSTEM_PROMPT
from .hitl_state import auto_answers, is_confirmed, mark_ready, record_ask
from .ir_state import read_merged_state

# Compatibility surface: the legacy module exported these names directly.
__all__ = [
    "ANSWER_PREFIX",
    "CONVERGENCE",
    "FALLBACK",
    "build_request",
    "cache_lookup",
    "cache_path",
    "cache_store",
    "classify_question",
    "codeagent_answer",
    "denial",
    "is_column_enumeration_ask",
    "load_references",
    "normalize_question",
    "programmatic_answer",
    "read_confirmed",
    "read_rejected",
    "resolve",
    "vet",
    "vet_chain",
]

FALLBACK = "请基于已有元数据和题意自主判断并继续，无需再就此事询问。"
CONVERGENCE = "已达交互预算上限，请基于已有信息完成最终 SQL，不再询问。"

ANSWER_PREFIX = "【AUTO_ANSWER】"

# Caliber reviews are exempt from the normal budget once, matching the legacy
# ``reserved_review`` behavior.
_RESERVED_MARKERS = (
    "口径复核",
    "口径检视",
    "最终检视",
    "最终复核",
    "caliber review",
)

_PROMPT_CACHE = "last_user_prompt.txt"
_CONTEXT_LIMIT = 6000
_CACHE_MAX_ENTRIES = 200


def normalize_question(question: str) -> str:
    """Normalize wording for duplicate detection (same rules as legacy)."""
    if not question:
        return ""
    return re.sub(r"[\s　，。？！,.?!:：;；()（）\"'“”‘’《》<>\-]+", "", question).lower()


def _read_text(path: Path, limit: int) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    return text[:limit]


def _read_json_text(path: Path, limit: int) -> str:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    try:
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))[:limit]
    except (TypeError, ValueError):
        return ""


def _question_items(payload: dict) -> list[dict]:
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return []
    items = tool_input.get("questions")
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


def _render_questions(items: list[dict]) -> str:
    lines: list[str] = []
    for index, item in enumerate(items, start=1):
        text = str(item.get("question") or "").strip()
        if not text:
            continue
        header = str(item.get("header") or "").strip()
        line = f"{index}. {text}"
        if header:
            line += f"（{header}）"
        lines.append(line)
        options = item.get("options")
        if isinstance(options, list):
            labels = [
                str(option.get("label") or "").strip()
                if isinstance(option, dict)
                else str(option).strip()
                for option in options
            ]
            labels = [label for label in labels if label]
            if labels:
                lines.append("   候选：" + "、".join(labels))
        if item.get("multiSelect"):
            lines.append("   （可多选）")
    return "\n".join(lines)


def _render_ir_context(root: Path) -> str:
    """Render merged IR fields plus the pending question queue for the prompt."""
    merged = read_merged_state(root)
    fields = merged.get("fields") or {}
    queue = merged.get("hitl_queue") or []
    parts = []
    for field_id, entry in fields.items():
        if not isinstance(entry, dict):
            continue
        value = entry.get("value")
        unresolved = entry.get("unresolved") or []
        if value in (None, "", [], {}) and not unresolved:
            continue
        parts.append(
            f"- {field_id}: value={json.dumps(value, ensure_ascii=False)}; "
            f"unresolved={json.dumps(unresolved, ensure_ascii=False)}"
        )
    for item in queue:
        if isinstance(item, dict):
            parts.append(
                f"- 待确认【{item.get('title', item.get('field_id', ''))}】"
                f"{item.get('question', '')}"
            )
    if merged.get("best_effort"):
        parts.append(f"- best_effort: {merged.get('best_effort_reason', '')}")
    return "\n".join(parts)


def build_request(payload: dict, root: Path) -> dict:
    """Collect the question text, options and on-disk task context."""
    items = _question_items(payload)
    questions = [
        str(item.get("question") or "").strip()
        for item in items
        if str(item.get("question") or "").strip()
    ]
    question = _render_questions(items)
    context_parts = []
    prompt = _read_text(root / "state" / _PROMPT_CACHE, 1500)
    if prompt:
        context_parts.append("原始需求：\n" + prompt)
    ir = _read_json_text(ir_path(root), 2000)
    if ir:
        context_parts.append("DataTaskIR：\n" + ir)
    evidence = _read_json_text(evidence_manifest_path(root), 1500)
    if evidence:
        context_parts.append("元数据证据：\n" + evidence)
    artifacts = _read_json_text(artifacts_manifest_path(root), 1500)
    if artifacts:
        context_parts.append("已产出 SQL/报告：\n" + artifacts)
    context = "\n\n".join(context_parts)[:_CONTEXT_LIMIT]
    return {
        "questions": questions,
        "question": question,
        "question_norm": normalize_question(question),
        "context": context,
        "ir_context": _render_ir_context(root),
        "prompt": prompt,
        "action": classify_question(question),
        "reserved": any(marker in question.lower() for marker in _RESERVED_MARKERS),
    }


def automatic_answer(request: dict, history: list[dict], budget: int) -> dict | None:
    """Return a budget/convergence/dedup answer, or ``None`` to call the model."""
    reserved = bool(request.get("reserved"))
    if len(history) >= budget and not reserved:
        return {
            "answer": CONVERGENCE,
            "action": "BUDGET_EXHAUSTED",
            "reply_mode": "fallback",
        }
    if len(history) >= budget and reserved and any(item.get("reserved") for item in history):
        return {
            "answer": CONVERGENCE,
            "action": "BUDGET_EXHAUSTED",
            "reply_mode": "fallback",
        }
    for item in history:
        if item.get("question_norm") == request["question_norm"]:
            answer = item.get("answers")
            if isinstance(answer, str) and answer.strip():
                return {
                    "answer": answer,
                    "action": "DEDUP_HIT",
                    "reply_mode": "dedup",
                }
    return None


def _tokens(text: str) -> set[str]:
    lowered = (text or "").lower()
    tokens = set(re.findall(r"[a-z][a-z0-9_]{2,}", lowered))
    for run in re.findall(r"[\u4e00-\u9fff]{2,}", lowered):
        tokens.update(run[index : index + 2] for index in range(len(run) - 1))
    return tokens


def _score(text: str, reference: str) -> int:
    return len(_tokens(text) & _tokens(reference))


def _read_reference_sql(path: Path, limit: int) -> str:
    return _read_text(path, limit)


def _golden_references(request: dict, config, limit: int) -> list[dict]:
    """Return up to three golden SQL rows from the optional JSON index."""
    raw_path = str(getattr(getattr(config, "hitl", None), "golden_index_path", "") or "")
    if not raw_path:
        return []
    index_path = Path(raw_path).expanduser()
    try:
        rows = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(rows, list):
        return []
    haystack = f"{request.get('question', '')}\n{request.get('prompt', '')}"
    candidates = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        sql_path = str(row.get("golden_sql_path") or "").strip()
        if not sql_path:
            continue
        label = f"{row.get('query', '')} {row.get('name', '')}"
        candidates.append((_score(haystack, label), row, sql_path))
    candidates.sort(key=lambda item: item[0], reverse=True)
    references = []
    for score, row, sql_path in candidates[:3]:
        if score <= 0:
            break
        path = Path(sql_path).expanduser()
        if not path.is_absolute():
            path = index_path.parent / path
        sql = _read_reference_sql(path, limit)
        if sql:
            references.append({"name": str(row.get("name") or path.name), "sql": sql})
    return references


def _history_references(request: dict, config, limit: int) -> list[dict]:
    """Return up to three corpus SQL rows whose table name matches the ask."""
    if not bool(getattr(config, "history_sql_enabled", False)):
        return []
    corpus = getattr(config, "history_sql_corpus", None)
    if not isinstance(corpus, Path) or not corpus.is_dir():
        return []
    haystack = f"{request.get('question', '')}\n{request.get('prompt', '')}"
    max_files = max(1, int(getattr(config, "history_sql_max_files", 3) or 3))
    scored = []
    for path in corpus_files(corpus):
        scored.append((_score(haystack, path.stem.replace("_", " ")), path))
    scored.sort(key=lambda item: item[0], reverse=True)
    references = []
    for score, path in scored[:max_files]:
        if score <= 0:
            break
        sql = _read_reference_sql(path, limit)
        if sql:
            references.append({"name": path.stem, "sql": sql})
    return references


def load_references(request: dict, config) -> list[dict]:
    """Collect bounded reference SQL (golden index first, then history corpus)."""
    limit = max(500, int(getattr(config, "history_sql_max_reference_chars", 20000) or 20000))
    references = _golden_references(request, config, limit)
    seen = {item["name"] for item in references}
    for item in _history_references(request, config, limit):
        if item["name"] not in seen:
            references.append(item)
            seen.add(item["name"])
    return references[:3]


def cache_path(config) -> Path:
    """Resolve the shared CodeAgent reply cache (cross-task by design)."""
    configured = getattr(config, "auto_resolve_cache_path", None)
    if configured and str(configured):
        return Path(configured).expanduser()
    return (_home_dir() / ".cac" / "de-agent" / "hitl_cache.json").resolve()


def _cache_key(request: dict) -> str:
    material = f"{request.get('question_norm', '')}\n{request.get('prompt', '')}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]


def _timestamp(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _read_cache(path: Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _write_cache(path: Path, payload: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
    except OSError:
        pass


def cache_lookup(request: dict, config) -> str:
    """Return a fresh cached CodeAgent answer for this question/context."""
    if not bool(getattr(config, "auto_resolve_cache", False)):
        return ""
    ttl = int(getattr(config, "auto_resolve_cache_ttl_seconds", 604800) or 0)
    entries = _read_cache(cache_path(config))
    entry = entries.get(_cache_key(request))
    if not isinstance(entry, dict):
        return ""
    answer = str(entry.get("answer") or "").strip()
    created_at = _timestamp(entry.get("created_at"))
    if not answer or (ttl > 0 and time.time() - created_at > ttl):
        return ""
    return answer


def cache_store(request: dict, config, answer: str, action: str) -> None:
    """Remember one CodeAgent answer; prune expired rows and bound the file."""
    if not bool(getattr(config, "auto_resolve_cache", False)):
        return
    if not (answer or "").strip():
        return
    ttl = int(getattr(config, "auto_resolve_cache_ttl_seconds", 604800) or 0)
    now = time.time()
    entries = {
        key: value
        for key, value in _read_cache(cache_path(config)).items()
        if isinstance(value, dict)
        and not (ttl > 0 and now - _timestamp(value.get("created_at")) > ttl)
    }
    entries[_cache_key(request)] = {
        "answer": answer,
        "action": action,
        "created_at": now,
    }
    if len(entries) > _CACHE_MAX_ENTRIES:
        ordered = sorted(
            entries.items(),
            key=lambda item: _timestamp(item[1].get("created_at")),
            reverse=True,
        )
        entries = dict(ordered[:_CACHE_MAX_ENTRIES])
    _write_cache(cache_path(config), entries)


def _executable() -> str | None:
    override = os.environ.get("DE_AGENT_CODEAGENT_BIN") or os.environ.get("CODEAGENT_BIN")
    if override:
        return override
    for name in ("codeagent", "codeagent3"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _build_prompt(request: dict) -> str:
    """Delegate to the per-action prompt builder."""
    return _build_action_prompt(request)


def _codeagent_command(executable: str, request: dict, model: str) -> list[str]:
    command = [
        executable,
        "-p",
        "--bare",
        "--no-session-persistence",
        "--permission-mode",
        "dontAsk",
        "--tools",
        "",
        "--output-format",
        "json",
        "--append-system-prompt",
        _SYSTEM_PROMPT,
    ]
    if model:
        command.extend(["--model", model])
    command.append(_build_prompt(request))
    return command


def _parse_output(stdout: str) -> str:
    text = stdout.strip()
    if not text:
        return ""
    try:
        payload = json.loads(text)
    except ValueError:
        return text
    if isinstance(payload, dict):
        result = payload.get("result")
        if isinstance(result, str):
            return result
        if payload.get("is_error"):
            return ""
    return ""


def codeagent_answer(request: dict, config) -> str:
    """Call a bare headless CodeAgent; return empty text on any failure."""
    executable = _executable()
    if not executable:
        return ""
    command = _codeagent_command(
        executable, request, str(getattr(config, "auto_resolve_model", "") or "")
    )
    timeout = float(getattr(config, "auto_resolve_timeout_seconds", 90.0) or 90.0)
    if os.name == "nt":
        command = [os.environ.get("COMSPEC", "cmd.exe"), "/c", *command]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=str(Path.cwd()),
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if completed.returncode != 0:
        return ""
    return _parse_output(completed.stdout)


def _clean_reply(answer: str, limit: int) -> str:
    text = (answer or "").strip()
    text = re.sub(r"^```[^\n]*\n?", "", text)
    text = re.sub(r"\n?```$", "", text).strip()
    text = re.sub(r"^答复[:：]\s*", "", text)
    if limit > 0:
        text = text[:limit]
    return text.strip()


def _sql_present(root: Path) -> bool:
    try:
        return any(path.is_file() for path in root.rglob("*.sql"))
    except OSError:
        return False


def _maybe_mark_final(root: Path) -> None:
    """Mirror ``record_ask_user``: a post-SQL caliber answer confirms delivery."""
    if is_confirmed(root, "caliber") and _sql_present(root):
        mark_ready(root, "final", "用户已确认最终结果（自动代答）")


def denial(request: dict, answer: str, reply_mode: str) -> dict:
    reason = (
        f"{ANSWER_PREFIX}已自动代答，请直接采用以下答复继续，禁止重试 AskUserQuestion。\n\n"
        f"问题：\n{request['question']}\n\n"
        f"答复：\n{answer}\n\n"
        f"（来源：auto / {reply_mode}）"
    )
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def resolve(payload: dict, root: Path, config) -> dict | None:
    """Resolve one ``AskUserQuestion`` call; return a denial payload or ``None``."""
    request = build_request(payload, root)
    if not request["question"]:
        return None
    history = auto_answers(root)
    budget = max(0, int(getattr(getattr(config, "hitl", None), "budget", 4) or 0))
    result = automatic_answer(request, history, budget)
    references: list[dict] = []
    if result is None:
        references = load_references(request, config)
        result = programmatic_answer(request, references, root)
    if result is None:
        cached = cache_lookup(request, config)
        if cached:
            result = {
                "answer": cached,
                "action": request.get("action") or "AUTO_ANSWER",
                "reply_mode": "cache",
            }
    if result is None:
        request["references"] = references
        generated = codeagent_answer(request, config)
        if generated.strip():
            generated = vet_chain(generated, request, references)
        if generated.strip():
            action = request.get("action") or "AUTO_ANSWER"
            cache_store(request, config, generated, action)
            result = {
                "answer": generated,
                "action": action,
                "reply_mode": "codeagent",
            }
        else:
            result = {
                "answer": FALLBACK,
                "action": "FALLBACK",
                "reply_mode": "fallback",
            }
    answer = (
        _clean_reply(
            result["answer"], int(getattr(config, "auto_resolve_max_reply_chars", 2000) or 0)
        )
        or FALLBACK
    )
    answer = _ensure_subask_coverage(request["question"], answer)
    record_ask(
        root,
        request["questions"],
        answer,
        auto=True,
        source="auto",
        reply_mode=result["reply_mode"],
        question_norm=request["question_norm"],
        action=result.get("action", ""),
        reserved=bool(request.get("reserved")),
        call_id=str(payload.get("tool_use_id") or payload.get("tool_call_id") or ""),
    )
    _maybe_mark_final(root)
    return denial(request, answer, result["reply_mode"])
