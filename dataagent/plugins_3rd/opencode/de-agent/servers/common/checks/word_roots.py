"""Local word-root validation against the configured CSV.

Only deterministic exact and special-regex matching lives here.  Candidate
ranking for unmatched names is semantic and is left to the caller (the model),
matching the migration plan's split between code and model.
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

MAX_K = 20
MAX_UNIQUE_ITEMS = 20

DEFAULT_COLUMNS = {
    "english_name_column": "词根英文名",
    "chinese_name_column": "词根中文名",
    "description_column": "描述",
    "type_column": "词根类型",
    "regex_column": "特殊词根规则",
    "special_type_value": "特殊词根",
}


@dataclass(frozen=True)
class WordRootRecord:
    row_number: int
    values: dict[str, str]
    english_name: str
    is_special: bool
    pattern: re.Pattern[str] | None


@dataclass(frozen=True)
class WordRootTable:
    fingerprint: str
    records: tuple[WordRootRecord, ...]


def _normalize(value: str) -> str:
    return " ".join(value.strip().split())


def _compile_pattern(expression: str) -> re.Pattern[str]:
    pattern, flags = expression, 0
    if expression.startswith("/"):
        closing = expression.rfind("/")
        if closing > 0:
            suffix = expression[closing + 1 :]
            flag_map = {"i": re.IGNORECASE, "m": re.MULTILINE, "s": re.DOTALL, "x": re.VERBOSE}
            if all(char in flag_map for char in suffix):
                pattern = expression[1:closing]
                for char in suffix:
                    flags |= flag_map[char]
    return re.compile(pattern, flags)


@lru_cache(maxsize=8)
def _load_cached(path: str, _mtime: int, _size: int) -> WordRootTable:
    raw = Path(path).read_bytes()
    text = raw.decode("utf-8-sig")
    try:
        delimiter = csv.Sniffer().sniff(text[:8192], delimiters=",\t;|").delimiter
    except csv.Error:
        delimiter = ","
    reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=delimiter)
    headers = set(reader.fieldnames or [])
    missing = sorted(
        set(DEFAULT_COLUMNS.values()) - {DEFAULT_COLUMNS["special_type_value"]} - headers
    )
    if missing:
        raise ValueError(f"word-root CSV is missing required columns: {', '.join(missing)}")

    special_value = DEFAULT_COLUMNS["special_type_value"].casefold()
    records = []
    for row_number, raw_row in enumerate(reader, start=2):
        values = {str(key): str(value or "") for key, value in raw_row.items() if key is not None}
        is_special = (
            values.get(DEFAULT_COLUMNS["type_column"], "").strip().casefold() == special_value
        )
        pattern = None
        if is_special:
            expression = values.get(DEFAULT_COLUMNS["regex_column"], "").strip()
            if not expression:
                raise ValueError(f"special word-root row {row_number} has an empty regex")
            try:
                pattern = _compile_pattern(expression)
            except re.error as exc:
                raise ValueError(f"invalid regex in word-root CSV row {row_number}: {exc}") from exc
        records.append(
            WordRootRecord(
                row_number=row_number,
                values=values,
                english_name=values.get(DEFAULT_COLUMNS["english_name_column"], "").strip(),
                is_special=is_special,
                pattern=pattern,
            )
        )
    if not records:
        raise ValueError("empty word-root dictionary")
    return WordRootTable(hashlib.sha256(raw).hexdigest(), tuple(records))


def load_word_root_table(csv_path: Path | None) -> WordRootTable:
    """Load the CSV, raising ``FileNotFoundError`` when it is not configured."""
    if csv_path is None or not csv_path.is_file():
        raise FileNotFoundError(f"word-root CSV does not exist: {csv_path}")
    stat = csv_path.stat()
    return _load_cached(str(csv_path), stat.st_mtime_ns, stat.st_size)


def _candidates(
    table: WordRootTable, english_name: str, k: int, description: str = ""
) -> list[dict[str, str]]:
    """Rank known roots by token overlap so callers get ``k`` usable hints."""
    tokens = {token for token in re.split(r"[_\W]+", english_name.casefold()) if token}
    if not tokens:
        return []
    scored: list[tuple[int, int, WordRootRecord]] = []
    for record in table.records:
        if record.is_special or not record.english_name:
            continue
        root_tokens = {
            token for token in re.split(r"[_\W]+", record.english_name.casefold()) if token
        }
        overlap = len(tokens & root_tokens) * 10 + len(
            set(description.strip())
            & set(record.values.get("词根中文名", "") + record.values.get("描述", ""))
        )
        if not overlap:
            continue
        scored.append((overlap, len(root_tokens), record))
    scored.sort(key=lambda item: (-item[0], item[1], item[2].row_number))
    return [
        {
            "english_name": record.english_name,
            "chinese_name": record.values.get(DEFAULT_COLUMNS["chinese_name_column"], ""),
            "description": record.values.get(DEFAULT_COLUMNS["description_column"], ""),
        }
        for _, _, record in scored[:k]
    ]


def _match(table: WordRootTable, english_name: str) -> dict[str, Any] | None:
    normalized = _normalize(english_name)
    exact = [
        record
        for record in table.records
        if not record.is_special and _normalize(record.english_name) == normalized
    ]
    if exact:
        return {"found": True, "match_type": "exact", "matches": [r.values for r in exact]}
    short = [
        r.values
        for r in table.records
        if not r.is_special
        and r.values.get("词根简称")
        and _normalize(r.values["词根简称"]) == normalized
    ]
    if short:
        return {"found": True, "match_type": "abbreviation", "matches": short}
    regex = [
        record
        for record in table.records
        if record.is_special
        and record.pattern is not None
        and record.pattern.fullmatch(english_name)
    ]
    if regex:
        return {"found": True, "match_type": "regex", "matches": [r.values for r in regex]}
    return None


def validate_word_roots(
    items: list[dict[str, str | None]], csv_path: Path | None, k: int = 5
) -> dict[str, Any]:
    """Validate a batch of names; unmatched items are returned for the caller to rank."""
    if not isinstance(items, list) or not items:
        raise ValueError("items must be a non-empty list")
    if not isinstance(k, int) or isinstance(k, bool) or not 1 <= k <= MAX_K:
        raise ValueError(f"k must be an integer between 1 and {MAX_K}")

    normalized = []
    seen = {}
    expansion = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"items[{index}] must be an object")
        english_name = item.get("english_name")
        description = item.get("chinese_description")
        if not isinstance(english_name, str) or not english_name.strip():
            raise ValueError(f"items[{index}].english_name must be a non-empty string")
        if description is not None and not isinstance(description, str):
            raise ValueError(f"items[{index}].chinese_description must be a string when provided")
        entry = {
            "english_name": english_name.strip(),
            "chinese_description": (description or "").strip(),
        }
        identity = (entry["english_name"], entry["chinese_description"])
        if identity not in seen:
            seen[identity] = len(normalized)
            normalized.append(entry)
        expansion.append(seen[identity])
    if len(normalized) > MAX_UNIQUE_ITEMS:
        chunks = [
            validate_word_roots(normalized[i : i + MAX_UNIQUE_ITEMS], csv_path, k)
            for i in range(0, len(normalized), MAX_UNIQUE_ITEMS)
        ]
        rows = [item for chunk in chunks for item in chunk["results"]]
        return {
            **chunks[0],
            "batches": len(chunks),
            "pass": None
            if any(c["pass"] is None for c in chunks)
            else all(c["pass"] for c in chunks),
            "results": [dict(rows[idx], index=i) for i, idx in enumerate(expansion)],
        }

    try:
        table = load_word_root_table(csv_path)
    except (OSError, ValueError, csv.Error) as exc:
        return {
            "validation_status": "skipped",
            # ``None`` means "not checked".  ``True`` would let callers mistake a
            # missing CSV for a successful validation.
            "pass": None,
            "reason": "word_root_csv_missing"
            if isinstance(exc, FileNotFoundError)
            else "word_root_csv_invalid",
            "error_msg": str(exc),
            "results": [
                {
                    "index": index,
                    **entry,
                    "found": None,
                    "match_type": None,
                    "matches": [],
                    "candidates": [],
                }
                for index, entry in enumerate(normalized[idx] for idx in expansion)
            ],
        }

    results = []
    for index, entry in enumerate(normalized):
        matched = _match(table, entry["english_name"])
        results.append(
            {
                "index": index,
                **entry,
                "found": bool(matched),
                "match_type": (matched or {}).get("match_type"),
                "matches": (matched or {}).get("matches", []),
                "candidates": (
                    []
                    if matched
                    else _candidates(table, entry["english_name"], k, entry["chinese_description"])
                ),
            }
        )

    expanded = []
    for original_index, unique_index in enumerate(expansion):
        expanded.append({**results[unique_index], "index": original_index})
    return {
        "validation_status": "ok",
        "pass": all(item["found"] for item in expanded),
        "results": expanded,
        "table_fingerprint": table.fingerprint,
    }
