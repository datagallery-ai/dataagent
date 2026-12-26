"""PreToolUse hook: preload semantic candidates for ``metadata-recall``.

The semantic backend's ``semantic/retrieve`` endpoint is slow (observed around
three minutes), so the timeout must stay above that.  On failure the hook
degrades to an unchanged call instead of blocking metadata recall.  Candidates
are cached per query and per workspace, so only the first call pays the cost.
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path
from uuid import uuid4

from servers.common.checks.hitl.tables import read_confirmed, read_rejected
from servers.common.checks.lifecycle import fingerprint
from servers.common.config import load_config
from servers.common.hook_io import deny, updated_input, workspace
from servers.common.semantic_client import SemanticServiceClient, SemanticServiceError
from servers.common.session_paths import (
    ensure_task_workspace,
    retrieval_tables,
    save_evidence,
)

TARGET_SUFFIX = "metadata-recall"
CONTEXT_FILE = "semantic_recall_context.md"


def _context_path(root: Path) -> Path:
    """Stable per-task file the subagent can read when prompt injection is lost."""
    return root / "state" / CONTEXT_FILE


def _write_context(root: Path, text: str) -> None:
    """Persist the injection so a subagent can fall back to reading it.

    The harness does not always apply ``updatedInput.prompt`` to a spawned
    subagent, so the injected candidates also live on disk.  A failure here
    must never break the hook: the in-memory injection is still returned.
    """
    path = _context_path(root)
    temporary = path.with_suffix(f".{uuid4().hex}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(path)
    except OSError as exc:
        print(
            f"prepare_recall: context_file_degraded=true ({type(exc).__name__}: {exc})",
            file=sys.stderr,
        )
    finally:
        temporary.unlink(missing_ok=True)


def _cache_path(root: Path, query: str) -> Path:
    digest = hashlib.sha256(query.encode("utf-8")).hexdigest()
    return root / ".semantic" / f"{digest}.json"


def _read_cache(path: Path, query: str) -> dict | None:
    try:
        cached = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(cached, dict) or cached.get("query") != query or not cached.get("tables"):
        return None
    cfg = load_config()
    ttl = cfg.ir_policy.get("evidence_ttl_seconds", 86400)
    if cached.get("fingerprint") != fingerprint(cfg) or (
        ttl > 0 and time.time() - cached.get("observed", 0) >= ttl
    ):
        return None
    evidence_path = cached.get("evidence_path")
    if not isinstance(evidence_path, str) or not Path(evidence_path).is_file():
        return None
    return cached


def _retrieve(root: Path, query: str) -> dict:
    config = load_config()
    semantic = config.semantic
    timeout = min(semantic.timeout, semantic.recall_timeout)
    with SemanticServiceClient(
        semantic.base_url,
        auth=semantic.auth,
        timeout=timeout,
        verify=semantic.verify_tls,
    ) as client:
        payload = client.semantic_retrieve(query)
    tables = retrieval_tables(payload)
    if not tables:
        raise ValueError("semantic retrieval returned no usable table candidates")
    saved = save_evidence(root, "retrieve", query, payload)
    result = {
        "observed": time.time(),
        "fingerprint": fingerprint(config),
        "query": query,
        "tables": tables,
        "evidence_path": saved["evidence_path"],
    }
    path = _cache_path(root, query)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f".{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return result


def _original_query(root: Path, tool_input: dict) -> str:
    try:
        cached = (root / "state" / "last_user_prompt.txt").read_text(encoding="utf-8").strip()
    except OSError:
        cached = ""
    if cached:
        return cached
    return str(tool_input.get("description") or "").strip()


def _injection(query: str, tables: list[dict]) -> str:
    context_text = json.dumps(tables, ensure_ascii=False)
    return (
        "\n\n原始用户问题（只作为检索背景）：\n"
        + query
        + "\n\n<semantic_retrieve_context>\n"
        + context_text
        + "\n</semantic_retrieve_context>\n"
        + "以上候选表已由前置 Hook 按原始用户问题召回并缓存。"
        + "按需补充 schema、UDF、Join 证据；无需再做语义粗召回。"
        + "（若本块未出现在任务中，请读取 state/semantic_recall_context.md 兜底。）"
    )


def prepare_recall(payload: dict) -> dict | None:
    """Inject cached candidates into the ``metadata-recall`` subagent prompt."""
    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return None
    if not str(tool_input.get("subagent_type") or "").endswith(TARGET_SUFFIX):
        return None

    root = workspace(payload, create=False)
    if not root.is_dir():
        # The model is already calling metadata-recall, so this is a real data
        # task even if the prompt missed the keyword gate.  Create the task
        # folder now; otherwise the hook silently skips semantic retrieval.
        root = ensure_task_workspace(load_config(), cwd=payload.get("cwd"))
    query = _original_query(root, tool_input)
    if not query:
        return None

    cached = _read_cache(_cache_path(root, query), query)
    if cached is None:
        try:
            cached = _retrieve(root, query)
        except (SemanticServiceError, ValueError, OSError) as exc:
            _context_path(root).unlink(missing_ok=True)
            if not load_config().semantic.base_url:
                return deny("未配置语义服务地址，请设置 SEMANTIC_BASE_URL 后重启 CodeAgent。")
            return deny(f"基础召回失败，未使用旧候选。{type(exc).__name__}")
    rejected = set(read_rejected(root))
    confirmed = read_confirmed(root)
    candidates = {t["table"]: t for t in cached["tables"] if t["table"] not in rejected}
    supplement = str(tool_input.get("description", "")).removeprefix("补查:").strip()
    if str(tool_input.get("description", "")).startswith("补查:") and supplement:
        try:
            more = _read_cache(_cache_path(root, supplement), supplement) or _retrieve(
                root, supplement
            )
            for table in more["tables"]:
                if table["table"] not in rejected:
                    candidates[table["table"]] = table
        except (SemanticServiceError, ValueError, OSError):
            print("补查失败，保留基础候选", file=sys.stderr)
    ranked = sorted(
        candidates.values(),
        key=lambda t: (t["table"] not in confirmed, -sum(w in str(t) for w in supplement.split())),
    )
    injection = _injection(query, ranked)
    _write_context(root, injection)
    updated = dict(tool_input)
    field = "prompt" if str(tool_input.get("prompt") or "").strip() else "description"
    updated[field] = str(tool_input.get(field) or "") + injection
    return updated_input(updated)
