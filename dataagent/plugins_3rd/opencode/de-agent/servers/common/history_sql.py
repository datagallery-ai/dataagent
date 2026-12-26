"""Offline corpus of historical SQL (``sql_process`` entities).

The corpus is a read-only snapshot of every semantic-service ``sql_process``
entity, materialized as one ``.sql`` file per record.  Filenames follow the
hand-maintained convention: the output table's last segment, uppercased, with
scheduler ``$`` placeholders stripped; collision groups all get a ``_HASH12``
suffix.  A manifest records every file's sha256 so refreshes only prune files
this downloader wrote and never overwrite foreign/modified SQL.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from servers.common.semantic_client import SemanticServiceClient, SemanticServiceError

SQL_PROCESS_TYPE_NAME = "sql_process"
MANIFEST_NAME = ".history_sql_manifest.json"
MAX_PAGE_SIZE = 200
MAX_TABLE_NAME_LENGTH = 180

_FILENAME_RE = re.compile(r"[A-Z0-9_]+")
_HASH12_RE = re.compile(r"[0-9a-fA-F]{12}")
_TABLE_FALLBACK_PATTERNS: tuple[tuple[str, int], ...] = (
    (
        r"INSERT\s+(?:OVERWRITE\s+|INTO\s+)?(?:TABLE\s+)?`?(?P<table>[A-Za-z0-9_.]+)`?",
        re.IGNORECASE,
    ),
    (
        r"LOAD\s+DATA.*?INTO\s+TABLE\s+`?(?P<table>[A-Za-z0-9_.]+)`?",
        re.IGNORECASE | re.DOTALL,
    ),
    (
        r"CREATE\s+(?:EXTERNAL\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?`?(?P<table>[A-Za-z0-9_.]+)`?",
        re.IGNORECASE,
    ),
    (r"ALTER\s+TABLE\s+`?(?P<table>[A-Za-z0-9_.]+)`?", re.IGNORECASE),
)


class CorpusDownloadError(Exception):
    """Network or write failure while preparing the corpus."""


@dataclass
class FetchResult:
    entities: list[dict[str, Any]] = field(default_factory=list)
    pages: int = 0
    duplicates_skipped: int = 0


@dataclass
class CorpusWriteStats:
    unrecognized_properties: int = 0
    unverified: int = 0
    written: int = 0
    bare_names: int = 0
    group_suffixed: int = 0
    fallback_named: int = 0
    total_fetched: int = 0
    duplicates_skipped: int = 0
    pages: int = 0
    skipped: list[tuple[str, str]] = field(default_factory=list)
    pruned: list[str] = field(default_factory=list)
    output_dir: str = ""


@dataclass
class CompareReport:
    shared: list[str] = field(default_factory=list)
    shared_content_diff: list[str] = field(default_factory=list)
    server_only: list[str] = field(default_factory=list)
    corpus_only: list[str] = field(default_factory=list)


def fetch_all_entities(
    client: SemanticServiceClient,
    *,
    page_size: int = MAX_PAGE_SIZE,
    max_attempts: int = 3,
    max_stagnant_pages: int = 3,
) -> FetchResult:
    """Page through ``GET search/basic`` until an empty page.

    The service treats ``(offset, limit)`` as page-based, so offset advances by
    ``page_size``.  Guid dedup only protects against pagination overlap; records
    themselves are never deduplicated.
    """
    page_size = max(1, min(int(page_size), MAX_PAGE_SIZE))
    result = FetchResult()
    seen_guids: set[str] = set()
    offset = 0
    stagnant_pages = 0
    while True:
        page = _fetch_page(client, offset=offset, page_size=page_size, max_attempts=max_attempts)
        result.pages += 1
        if not page:
            break
        new_count = 0
        for entity in page:
            guid = str(entity.get("guid") or "")
            if guid:
                if guid in seen_guids:
                    result.duplicates_skipped += 1
                    continue
                seen_guids.add(guid)
            result.entities.append(entity)
            new_count += 1
        if new_count:
            stagnant_pages = 0
        else:
            stagnant_pages += 1
            if stagnant_pages >= max_stagnant_pages:
                raise CorpusDownloadError(
                    f"分页熔断：连续 {max_stagnant_pages} 页零新增记录（offset={offset} 起全部为重复 guid）"
                )
        offset += page_size
    return result


def _fetch_page(
    client: SemanticServiceClient, *, offset: int, page_size: int, max_attempts: int
) -> list[dict[str, Any]]:
    last_error: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return client.search_entities(SQL_PROCESS_TYPE_NAME, limit=page_size, offset=offset)
        except SemanticServiceError as err:
            last_error = err
        except ValueError as err:
            last_error = err
        if attempt < max_attempts:
            time.sleep(2 ** (attempt - 1))
    raise CorpusDownloadError(
        f"search/basic 重试 {max_attempts} 次仍失败（offset={offset}）：{last_error}"
    ) from last_error


def _base_name(table: str) -> str:
    return table.rsplit(".", 1)[-1].upper().replace("$", "")


def _sql_record_name(attributes: dict[str, Any]) -> str | None:
    sql_id = attributes.get("sql_id")
    if not isinstance(sql_id, str) or not sql_id.strip():
        return None
    stem, _, tail = sql_id.rpartition("_")
    if _HASH12_RE.fullmatch(tail):
        return stem
    return sql_id.strip()


def _unwrap_jsonb(raw: Any) -> dict[str, Any] | None:
    """Unwrap a jsonb attribute arriving through the entity read path.

    The semantic service serializes jsonb columns as a PGobject bean
    ({"type": "jsonb", "value": "<json text>", "null": false}); a plain
    dict is passed through as-is (future-proof for a server-side unwrap),
    and a bare JSON string is parsed leniently. Returns None for null /
    missing / unparsable values so callers treat them as "not verified".
    """
    if raw is None:
        return None
    if isinstance(raw, dict):
        keys = set(raw)
        if raw.get("type") == "jsonb" and keys <= {"type", "value", "null"}:
            value = raw.get("value")
            if not isinstance(value, str):
                return None
            try:
                parsed = json.loads(value)
            except ValueError:
                return None
            return parsed if isinstance(parsed, dict) else None
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


_VERIFIED = "verified"
_UNVERIFIED = "unverified"
_UNRECOGNIZED = "unrecognized"


def _verified_state(entity: dict[str, Any]) -> str:
    """Classify one record for the verified-only filter (membership unchanged).

    Three outcomes the boolean filter historically conflated: ``verified``
    (annotation readable and strictly true), ``unverified`` (annotation
    readable and explicitly not true, or column absent/null - the normal
    no-annotation state), and ``unrecognized`` (the field has a value whose
    shape cannot be parsed - a probable server-side format drift). Only
    ``verified`` enters the corpus; ``unrecognized`` is counted in stats and
    warned, so silent shape drift becomes visible instead of masquerading
    as "no annotations".
    """
    attributes = entity.get("attributes")
    attributes = attributes if isinstance(attributes, dict) else {}
    raw = attributes.get("sql_process_properties")
    if raw is None:
        return _UNVERIFIED
    if isinstance(raw, dict) and raw.get("value") is None and raw.get("null") is True:
        return _UNVERIFIED  # wrapper form of an explicit NULL
    props = _unwrap_jsonb(raw)
    if not isinstance(props, dict):
        return _UNRECOGNIZED  # value present but unreadable
    value = props.get("is_verified")
    if value is True or (isinstance(value, str) and value.strip().lower() == "true"):
        return _VERIFIED
    return _UNVERIFIED


def _is_verified_sql(entity: dict[str, Any]) -> bool:
    """Backward-compatible boolean view: True only for strictly verified records."""
    return _verified_state(entity) == _VERIFIED


def derive_output_table(entity: dict[str, Any]) -> tuple[str | None, str]:
    """Return ``(table, outcome)`` with outcome ``target``/``fallback``/``skip:*``."""
    attributes = entity.get("attributes")
    attributes = attributes if isinstance(attributes, dict) else {}
    status = str(entity.get("status") or attributes.get("status") or "").strip().upper()
    if status == "DELETED":
        return None, "skip:deleted"
    target_table = _clean_table_name(attributes.get("target_table"))
    if target_table:
        if target_table.upper().startswith("DIRECTORY") or "://" in target_table:
            record_name = _sql_record_name(attributes)
            return (record_name, "fallback") if record_name else (None, "skip:not-a-table")
        return target_table, "target"
    expression = attributes.get("expression")
    if isinstance(expression, str) and expression.strip():
        for pattern, flags in _TABLE_FALLBACK_PATTERNS:
            match = re.search(pattern, expression, flags)
            if match:
                table = _clean_table_name(match.group("table"))
                if table:
                    return table, "fallback"
    return None, "skip:no-table"


def _clean_table_name(raw: Any) -> str:
    return str(raw or "").strip().strip("`\"'").strip()


def build_output_filename(
    table: str, *, multi: bool, used: set[str], sql_id: str | None, guid: str
) -> str:
    base = _base_name(table)
    if len(base) > MAX_TABLE_NAME_LENGTH or not _FILENAME_RE.fullmatch(base):
        raise ValueError(
            f"表名不符合语料文件命名约束（[A-Z0-9_]+ 且 ≤{MAX_TABLE_NAME_LENGTH} 字符）：{table!r}"
        )
    name = f"{base}.sql" if not multi else f"{base}_{_hash12(sql_id, guid)}.sql"
    if name in used:
        stem = name[: -len(".sql")]
        suffix = 2
        while f"{stem}_{suffix}.sql" in used:
            suffix += 1
        name = f"{stem}_{suffix}.sql"
    used.add(name)
    return name


def _hash12(sql_id: str | None, guid: str) -> str:
    if sql_id:
        tail = str(sql_id).rsplit("_", 1)[-1]
        if _HASH12_RE.fullmatch(tail):
            return tail.lower()
    return hashlib.sha256(str(guid).encode("utf-8")).hexdigest()[:12]


def write_corpus(entities, output_dir, *, lock=True, source_base_url="", verified_only=False):
    """Stage a complete refresh beside the current corpus. Restore the old tree on publish failure."""
    import fcntl
    import shutil
    import tempfile

    root = Path(output_dir).absolute()
    if root.is_symlink() or root == root.parent:
        raise CorpusDownloadError("Invalid corpus directory")
    root.parent.mkdir(parents=True, exist_ok=True)
    previous = root.with_name("." + root.name + ".previous")
    with root.with_name("." + root.name + ".refresh.lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        if previous.exists():
            if previous.is_symlink() or root.exists() or not (previous / MANIFEST_NAME).is_file():
                raise CorpusDownloadError("Inspect previous refresh before continuing")
            previous.rename(root)
        with tempfile.TemporaryDirectory(dir=root.parent) as tmp:
            staged = Path(tmp) / "snapshot"
            if root.exists():
                if any(p.is_symlink() for p in root.rglob("*")):
                    raise CorpusDownloadError("Refusing corpus containing symbolic links")
                shutil.copytree(root, staged, symlinks=True)
            stats = _write_snapshot(
                entities,
                staged,
                lock=False,
                source_base_url=source_base_url,
                verified_only=verified_only,
            )
            stats.output_dir = str(root)
            if root.exists():
                original_mode = root.stat().st_mode
                root.chmod(original_mode | 0o700)
                root.rename(previous)
            try:
                staged.rename(root)
            except OSError:
                if previous.exists():
                    previous.rename(root)
                    root.chmod(original_mode)
                raise
            if lock:
                _lock_tree(root)
            if previous.exists():
                previous.rename(Path(tmp) / "old")
                _unlock_tree(Path(tmp) / "old")
            return stats


def _write_snapshot(
    entities: list[dict[str, Any]],
    output_dir: str | Path,
    *,
    lock: bool = True,
    source_base_url: str = "",
    verified_only: bool = False,
) -> CorpusWriteStats:
    """Materialize the corpus: unlock → write → manifest prune → manifest → lock."""
    output_dir = Path(output_dir)
    if output_dir.is_symlink():
        raise CorpusDownloadError("Corpus directory must not be a symlink")
    manifest_path = output_dir / MANIFEST_NAME
    if manifest_path.is_symlink():
        raise CorpusDownloadError("Corpus manifest must not be a symlink")
    managed: dict[str, str] = {}
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            for item in manifest["files"]:
                name = item["file"]
                if Path(name).name != name or not name.endswith(".sql"):
                    raise ValueError("invalid managed filename")
                managed[name] = item["sha256"]
        except (ValueError, KeyError, TypeError) as exc:
            raise CorpusDownloadError("Invalid corpus manifest; refusing refresh") from exc

    stats = CorpusWriteStats(output_dir=str(output_dir))
    ordered = sorted(entities, key=lambda entity: str(entity.get("guid") or ""))
    derived: list[tuple[dict[str, Any], str, str]] = []
    base_counts: Counter[str] = Counter()
    for entity in ordered:
        if verified_only:
            state = _verified_state(entity)
            if state != _VERIFIED:
                if state == _UNRECOGNIZED:
                    stats.unrecognized_properties += 1
                else:
                    stats.unverified += 1
                stats.skipped.append((str(entity.get("guid") or "?"), "skip:unverified"))
                continue
        table, outcome = derive_output_table(entity)
        if table is None:
            stats.skipped.append((str(entity.get("guid") or "?"), outcome))
            continue
        attributes = entity.get("attributes")
        attributes = attributes if isinstance(attributes, dict) else {}
        if not str(attributes.get("expression") or "").strip():
            stats.skipped.append((str(entity.get("guid") or "?"), "skip:empty-expression"))
            continue
        derived.append((entity, table, outcome))
        base_counts[_base_name(table)] += 1

    _unlock_tree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        used: set[str] = set()
        manifest_files: list[dict[str, str]] = []
        for entity, table, outcome in derived:
            attributes = entity.get("attributes")
            attributes = attributes if isinstance(attributes, dict) else {}
            try:
                name = build_output_filename(
                    table,
                    multi=base_counts[_base_name(table)] > 1,
                    used=used,
                    sql_id=attributes.get("sql_id"),
                    guid=str(entity.get("guid") or ""),
                )
            except ValueError:
                stats.skipped.append((str(entity.get("guid") or "?"), "skip:invalid-name"))
                continue
            expression = str(attributes.get("expression") or "")
            content = (
                expression if not expression or expression.endswith("\n") else expression + "\n"
            )
            destination = output_dir / name
            if destination.is_symlink():
                raise CorpusDownloadError(f"Refusing corpus symlink: {name}")
            if destination.exists():
                current_hash = hashlib.sha256(destination.read_bytes()).hexdigest()
                if (
                    current_hash != managed.get(name)
                    and destination.read_text(encoding="utf-8") != content
                ):
                    raise CorpusDownloadError(
                        f"Refusing to overwrite unmanaged or modified SQL: {name}"
                    )
            tmp_path = output_dir / f".{name}.tmp"
            tmp_path.write_text(content, encoding="utf-8")
            os.replace(tmp_path, output_dir / name)
            manifest_files.append(
                {"file": name, "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest()}
            )
            stats.written += 1
            if outcome == "fallback":
                stats.fallback_named += 1
            if name == f"{_base_name(table)}.sql":
                stats.bare_names += 1
            else:
                stats.group_suffixed += 1

        current_names = {record["file"] for record in manifest_files}
        for name, previous_hash in managed.items():
            existing = output_dir / name
            if name in current_names or not existing.is_file() or existing.is_symlink():
                continue
            if hashlib.sha256(existing.read_bytes()).hexdigest() != previous_hash:
                continue
            existing.unlink()
            stats.pruned.append(name)

        manifest = {
            "verified_only": verified_only,
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "source": source_base_url,
            "files": manifest_files,
        }
        temporary = output_dir / ".history_sql_manifest.tmp"
        temporary.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(manifest_path)
    finally:
        if lock:
            _lock_tree(output_dir)
    return stats


def compare_corpora(output_dir: str | Path, compare_dir: str | Path) -> CompareReport:
    output_dir = Path(output_dir)
    compare_dir = Path(compare_dir)
    output_names = {path.name for path in output_dir.glob("*.sql")}
    compare_names = {path.name for path in compare_dir.glob("*.sql")}
    report = CompareReport()
    report.shared = sorted(output_names & compare_names)
    report.server_only = sorted(output_names - compare_names)
    report.corpus_only = sorted(compare_names - output_names)
    for name in report.shared:
        if (output_dir / name).read_bytes() != (compare_dir / name).read_bytes():
            report.shared_content_diff.append(name)
    return report


def _unlock_tree(root: Path) -> None:
    if not root.is_dir():
        return
    for path in [root, *root.rglob("*")]:
        try:
            if path.is_file():
                path.chmod(path.stat().st_mode | 0o200)
            elif path.is_dir():
                path.chmod(path.stat().st_mode | 0o700)
        except OSError:
            pass


def _lock_tree(root: Path) -> None:
    if not root.is_dir():
        return
    for path in [*root.rglob("*"), root]:
        try:
            if path.is_file():
                path.chmod(0o444)
            elif path.is_dir():
                path.chmod(0o555)
        except OSError:
            pass


def corpus_files(root: Path) -> list[Path]:
    """Return the corpus SQL files, or an empty list when the corpus is absent."""
    if not root.is_dir():
        return []
    manifest = root / MANIFEST_NAME
    if manifest.is_file():
        files = json.loads(manifest.read_text(encoding="utf-8"))["files"]
        return sorted(
            root / name
            for entry in files
            if (name := entry["file"]) == Path(name).name
            and name.endswith(".sql")
            and (root / name).is_file()
            and not (root / name).is_symlink()
            and hashlib.sha256((root / name).read_bytes()).hexdigest() == entry["sha256"]
        )
    return sorted(path for path in root.glob("*.sql") if path.is_file() and not path.is_symlink())
