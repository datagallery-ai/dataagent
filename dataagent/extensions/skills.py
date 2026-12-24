"""Compile Skill sources with the rewritten core metadata parser."""

import logging
import os
from collections.abc import Iterable, Sequence
from pathlib import Path, PurePosixPath
from typing import Annotated, NotRequired

from langchain.agents.middleware.types import PrivateStateAttr

from dataagent.core.middleware.skills import (
    MAX_SKILL_FILE_SIZE,
    SkillsMiddleware,
    SkillsState,
    _derive_source_label,
    _parse_skill_metadata,
)
from dataagent.extensions.loading import contained_path

logger = logging.getLogger(__name__)


class VersionedSkillsState(SkillsState):
    extension_revision: NotRequired[Annotated[str, PrivateStateAttr]]


def _path_key(path: str | PurePosixPath) -> str:
    """Normalize a path for listing comparisons without importing backend helpers."""
    normalized = PurePosixPath(str(path).replace("\\", "/").rstrip("/")).as_posix()
    return normalized.casefold() if os.name == "nt" else normalized


def _skill_pairs_from_entries(source_path: str, entries) -> list[tuple[str, str]]:
    """Choose leaf Skills from one backend listing.

    A source that directly lists ``SKILL.md`` is one single-Skill source, so its
    child directories are ignored. Otherwise only direct child directories are
    candidates, matching discovery and catalog scanning.
    """
    source = PurePosixPath(str(source_path).replace("\\", "/").rstrip("/"))
    own = source / "SKILL.md"
    own_key = _path_key(own)
    directories: list[str] = []
    own_listed = False
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        raw = entry.get("path")
        if not isinstance(raw, str) or not raw:
            continue
        if entry.get("is_dir"):
            directories.append(raw)
        elif _path_key(raw) == own_key:
            own_listed = True
    if own_listed:
        return [(source_path, str(own))]
    return [
        (raw, str(PurePosixPath(raw.replace("\\", "/").rstrip("/")) / "SKILL.md"))
        for raw in directories
    ]


def _listing_entries(result) -> tuple[list, str | None]:
    if isinstance(result, (list, tuple)):
        return list(result), None
    if result is None:
        return [], None
    error = getattr(result, "error", None)
    entries = getattr(result, "entries", None) or []
    return list(entries), error


def _metadata_from_response(response, directory: str, skill_md: str):
    if getattr(response, "error", None):
        return None
    payload = getattr(response, "content", None)
    if payload is None:
        return None
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return None
    directory_name = PurePosixPath(str(directory).replace("\\", "/").rstrip("/")).name
    return _parse_skill_metadata(
        content=text,
        skill_path=skill_md,
        directory_name=directory_name,
    )


def _list_skills_with_errors(backend, source_path: str):
    entries, error = _listing_entries(backend.ls(source_path))
    failure = f"Cannot load skills from '{source_path}': {error}" if error else None
    pairs = _skill_pairs_from_entries(source_path, entries)
    if not pairs:
        return [], failure
    responses = backend.download_files([skill_md for _, skill_md in pairs])
    loaded = []
    for (directory, skill_md), response in zip(pairs, responses, strict=True):
        metadata = _metadata_from_response(response, directory, skill_md)
        if metadata is not None:
            loaded.append(metadata)
    return loaded, failure


async def _alist_skills_with_errors(backend, source_path: str):
    entries, error = _listing_entries(await backend.als(source_path))
    failure = f"Cannot load skills from '{source_path}': {error}" if error else None
    pairs = _skill_pairs_from_entries(source_path, entries)
    if not pairs:
        return [], failure
    responses = await backend.adownload_files([skill_md for _, skill_md in pairs])
    loaded = []
    for (directory, skill_md), response in zip(pairs, responses, strict=True):
        metadata = _metadata_from_response(response, directory, skill_md)
        if metadata is not None:
            loaded.append(metadata)
    return loaded, failure


class VersionedSkillsMiddleware(SkillsMiddleware):
    """Refresh only derived Skill metadata when a host installs a new extension revision."""

    state_schema = VersionedSkillsState

    def __init__(self, *, backend, sources, revision: str):
        super().__init__(backend=backend, sources=sources)
        self.revision = revision

    @property
    def name(self):
        # Replace the native Skill slot, rather than installing a second scanner/prompt.
        return "SkillsMiddleware"

    def _needs_refresh(self, state):
        return state.get("extension_revision") != self.revision or "skills_metadata" not in state

    def _scan(self, state):
        catalog: dict[str, dict] = {}
        errors: list[str] = []
        for source_path in self.sources:
            found, failure = _list_skills_with_errors(self._backend, source_path)
            if failure is not None:
                errors.append(failure)
            for skill in found:
                catalog[skill["name"]] = skill
        if errors:
            logger.warning("Skills load errors: %s", errors)
        return list(catalog.values()), errors

    async def _ascan(self, state):
        catalog: dict[str, dict] = {}
        errors: list[str] = []
        for source_path in self.sources:
            found, failure = await _alist_skills_with_errors(self._backend, source_path)
            if failure is not None:
                errors.append(failure)
            for skill in found:
                catalog[skill["name"]] = skill
        if errors:
            logger.warning("Skills load errors: %s", errors)
        return list(catalog.values()), errors

    def before_agent(self, state, runtime, config):
        if not self._needs_refresh(state):
            return None
        skills, errors = self._scan(state)
        return {
            "skills_metadata": skills,
            "skills_load_errors": errors,
            "extension_revision": self.revision,
        }

    async def abefore_agent(self, state, runtime, config):
        if not self._needs_refresh(state):
            return None
        skills, errors = await self._ascan(state)
        return {
            "skills_metadata": skills,
            "skills_load_errors": errors,
            "extension_revision": self.revision,
        }


def skill_source_label(source) -> str:
    """Display label for one configured Skill source."""
    return _derive_source_label(source)


def skill_name_in_directory(child: Path, *, root: Path | None = None) -> str | None:
    """Read the frontmatter name of one Skill directory, or None when invalid."""
    document = child / "SKILL.md"
    if (
        not child.is_dir()
        or not (document.exists() or document.is_symlink())
        or not document.is_file()
    ):
        return None
    try:
        real = contained_path(root, str(document.relative_to(root))) if root else document.resolve()
        text = real.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    metadata = _parse_skill_metadata(text, str(document), child.name)
    return metadata["name"].strip() if metadata and metadata["name"].strip() else None


def selected_skill_sources(
    sources: Sequence[tuple[str, str]], wanted: set[str]
) -> tuple[tuple[str, str], ...]:
    """Resolve selected Skill names to their containing single-skill source directories."""
    selected: list[tuple[str, str]] = []
    seen: set[str] = set()
    for path, label in sources:
        directory = Path(path)
        own = directory / "SKILL.md"
        if own.exists() or own.is_symlink():
            candidates = [directory]
        else:
            try:
                candidates = sorted(directory.iterdir())
            except OSError:
                continue
        for child in candidates:
            if skill_name_in_directory(child) not in wanted:
                continue
            try:
                source = str(child.resolve())
            except OSError:
                continue
            if source not in seen:
                seen.add(source)
                selected.append((source, label))
    return tuple(selected)


def skill_document(
    path: Path, *, root: Path | None = None, limit: int = MAX_SKILL_FILE_SIZE
) -> dict:
    """Read one validated SKILL.md and return its metadata plus original Markdown."""
    if root is not None and not path.is_relative_to(root):
        raise ValueError(f"Skill path escapes Home: {path}")
    real = contained_path(root, str(path.relative_to(root))) if root else path.resolve()
    text = real.read_text(encoding="utf-8")
    if len(text.encode("utf-8")) > limit:
        raise ValueError(f"SKILL.md exceeds the size limit: {path}")
    metadata = _parse_skill_metadata(text, str(path), path.parent.name)
    if metadata is None:
        raise ValueError(f"Invalid Skill metadata: {path}")
    return {"metadata": metadata, "content": text}


read_skill_document = skill_document


def scan_skill_directory(
    source: Path,
    names: dict[str, Path],
    *,
    root: Path | None = None,
) -> bool:
    if not source.is_dir():
        raise ValueError(f"Skill source must be a directory: {source}")
    own = source / "SKILL.md"
    own_source = own.exists() or own.is_symlink()
    found = False
    candidates = (
        [source]
        if own_source
        else [
            child
            for child in sorted(source.iterdir())
            if child.is_dir()
            and ((child / "SKILL.md").exists() or (child / "SKILL.md").is_symlink())
        ]
    )
    for child in candidates:
        path = child / "SKILL.md"
        if not path.is_file():
            raise ValueError(f"SKILL.md must be a regular file: {path}")
        real = contained_path(root, str(path.relative_to(root))) if root else path.resolve()
        metadata = _parse_skill_metadata(real.read_text(encoding="utf-8"), str(path), child.name)
        if metadata is None:
            raise ValueError(f"Invalid Skill metadata: {path}")
        name = metadata["name"]
        if name in names and names[name] != real:
            raise ValueError(f"Duplicate Skill name: {name}: {names[name]}, {real}")
        names[name] = real
        found = True
    return found


def compile_skill_sources(
    root: Path,
    paths: list[str],
    names: dict[str, Path] | None = None,
    *,
    label: str,
) -> list[tuple[str, str]]:
    # Use the rewritten core parser: a configured Skill must not be silently
    # skipped by discovery middleware.
    names = {} if names is None else names
    sources = []
    for relative in paths:
        source = contained_path(root, relative)
        if not scan_skill_directory(source, names, root=root):
            raise ValueError(f"Skill source contains no SKILL.md files: {relative}")
        sources.append((str(source), label))
    return sources


def collect_loose_skills(
    sources: Iterable[tuple[str, str]],
    names: dict[str, Path],
) -> list[tuple[str, str]]:
    result = []
    for path, label in sources:
        if scan_skill_directory(Path(path), names):
            result.append((path, label))
    return result
