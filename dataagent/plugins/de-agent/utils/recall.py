"""Preload semantic discovery once per original query and session."""

import hashlib
import json
import time
from pathlib import Path
from threading import Lock
from uuid import uuid4
from weakref import WeakValueDictionary

from utils.evidence import (
    evidence_age_is_valid,
    retrieval_tables,
    save_evidence,
)
from utils.feedback import filter_candidates

_LOCKS = WeakValueDictionary()
_LOCKS_GUARD = Lock()


def load_semantic_context(context, query: str, *, turn) -> dict:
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
        tables = filter_candidates(context, retrieval_tables(payload))
        if turn is not None:
            _register_retrieval(turn, query, saved["evidence_path"], tables)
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
        return result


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
