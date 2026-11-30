"""Preload semantic discovery once per original query and session."""

import hashlib
import json
import logging
import re
import time
from pathlib import Path
from threading import Lock
from uuid import uuid4
from weakref import WeakValueDictionary

import httpx

from utils.evidence import (
    evidence_age_is_valid,
    retrieval_tables,
    save_evidence,
)
from utils.feedback import filter_candidates, load_rejections

logger = logging.getLogger(__name__)

_LOCKS = WeakValueDictionary()
_LOCKS_GUARD = Lock()


def load_semantic_context(context, query: str, *, turn=None) -> dict:
    """Reuse successful query results; serialize concurrent misses without caching failures."""
    digest = hashlib.sha256(query.encode("utf-8")).hexdigest()
    path = context.session.outputs / ".semantic" / f"{digest}.json"
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(str(path), Lock())
    with lock:
        cached = _read_cache(path, query)
        original_timestamp = (
            _cached_timestamp(context, cached, turn)
            if cached is not None and turn is not None
            else None
        )
        if turn is not None and original_timestamp is None:
            cached = None
        if cached is not None:
            tables = filter_candidates(context, cached["tables"])
            if turn is not None:
                _register_retrieval(turn, query, cached["evidence_path"], tables)
            return {**cached, "tables": tables}
        client = context.semantic_client
        if client is None:
            raise ValueError("de-agent requires the Agent's semantic configuration")
        payload = client.semantic_retrieve(query)
        saved = save_evidence(
            context,
            "retrieve",
            query,
            payload,
            turn_id=turn["turn_id"] if turn is not None else None,
        )
        tables = retrieval_tables(payload)
        if turn is not None:
            _register_retrieval(
                turn, query, saved["evidence_path"], filter_candidates(context, tables)
            )
        if not tables:
            raise ValueError("Semantic retrieval returned no usable table candidates")
        result = {"query": query, "tables": tables, "evidence_path": saved.get("evidence_path")}
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(f".{uuid4().hex}.tmp")
        try:
            temporary.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        return {**result, "tables": filter_candidates(context, tables)}


def _register_retrieval(turn, query, evidence_path, tables):
    turn["retrieval_uses"][query] = (
        Path(evidence_path).resolve(),
        frozenset(table["table"] for table in tables),
    )


def _cached_timestamp(context, cached, turn):
    path = Path(cached["evidence_path"]).resolve()
    if path.suffix != ".json" or path.parent != (context.session.outputs / "metadata").resolve():
        return None
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        not isinstance(record, dict)
        or record.get("kind") != "retrieve"
        or record.get("query") != cached["query"]
    ):
        return None
    stamp = record.get("recorded_at_ns")
    if type(stamp) is not int or stamp <= 0:
        return None
    age = time.time_ns() - stamp
    if record.get("turn_id") != turn["turn_id"] and not evidence_age_is_valid(
        age / 1_000_000_000, turn["evidence_ttl_seconds"]
    ):
        return None
    return stamp


def _read_cache(path, query):
    try:
        cached = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(cached, dict) or cached.get("query") != query or not cached.get("tables"):
        return None
    evidence_path = cached.get("evidence_path")
    if not isinstance(evidence_path, str) or not Path(evidence_path).is_file():
        return None
    return cached


def clean_query(query):
    """Strip injected context and harness tails before generating retrieval keys."""
    for marker in (
        "<semantic_retrieve_context>",
        "原始用户问题（",
        "资源目录：",
        "<system-reminder>",
        "[系统提示]",
        "\n\n工作目录",
    ):
        query = query.split(marker, 1)[0]
    return query.strip()


def recall_candidates(context, query, description, *, turn=None):
    """Keep base candidates on bounded expansion failure; consume only eligible markers."""
    query, description = clean_query(query), clean_query(description)
    base = load_semantic_context(context, query, turn=turn)
    folder = context.session.outputs / ".semantic"
    marker = folder / "hitl_expand_retrieve_request.json"
    expanded = None
    schema_only = bool(
        re.search(r"schema|字段|列信息|表结构", description, re.I)
    ) and not re.search(r"检索|搜索|召回|查找|寻找|search|find", description, re.I)
    if marker.is_file() and description and not schema_only:
        digest = hashlib.sha256(description.encode()).hexdigest()
        if len(list(folder.glob("*.json"))) - 1 >= 3:
            marker.unlink(missing_ok=True)
        elif not (folder / f"{digest}.json").exists():
            marker.unlink(missing_ok=True)
            try:
                expanded = load_semantic_context(context, description, turn=turn)
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning(
                    "Optional metadata expansion failed (%s); retaining base pool",
                    type(exc).__name__,
                )
    tables = {item["table"].lower(): item for item in base["tables"]}
    if expanded:
        tables.update({item["table"].lower(): item for item in expanded["tables"]})
    eligible = {}
    for cache_path in folder.glob("*.json"):
        try:
            cached = json.loads(cache_path.read_text())
            if isinstance(cached, dict) and _read_cache(cache_path, cached.get("query")):
                if turn is not None:
                    if _cached_timestamp(context, cached, turn) is None:
                        continue
                    _register_retrieval(
                        turn,
                        cached["query"],
                        cached["evidence_path"],
                        filter_candidates(context, cached["tables"]),
                    )
                eligible[cache_path] = cached["tables"]
                tables.update({item["table"].lower(): item for item in cached["tables"]})
        except (OSError, ValueError, KeyError, TypeError):
            continue
    base = {**base, "tables": filter_candidates(context, list(tables.values()))}
    ledger = load_rejections(context)
    wants = set(ledger.get("want_tokens", []))
    ranked = {}
    for path in sorted(eligible, key=lambda p: p.stat().st_mtime_ns, reverse=True):
        try:
            items = eligible[path]
        except (OSError, ValueError, AttributeError):
            continue
        for position, item in enumerate(items):
            table = item.get("table", "") if isinstance(item, dict) else item
            hits = len(wants & set(table.lower().rsplit(".", 1)[-1].split("_")))
            if hits and filter_candidates(context, [{"table": table}]):
                ranked.setdefault(table, (-hits, -path.stat().st_mtime_ns, position, table))
    matches = sorted(ranked, key=ranked.get)[:3]
    base["caliber_note"] = (
        "【检索口径对照】优先核对已检索候选的列级证据："
        + "、".join(matches)
        + "。这只是建议；以用户最新反馈为准，不得重新提案已拒绝表。"
        if matches
        else ""
    )
    return base
