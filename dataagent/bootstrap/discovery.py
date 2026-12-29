"""Locate Home and builtin extensions without loading their Python code.

After configuration merging, locate plugins/Skills and bind each Hook to its source.
"""

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from dataagent.bootstrap.config_files import Layer
from dataagent.bootstrap.environment import selected_env_path
from dataagent.bootstrap.paths import RuntimePaths
from dataagent.config.declarations import HookSpec, RunHookSpec
from dataagent.config.settings import Settings

_IGNORED_RESOURCES = {
    "__pycache__",
    ".git",
    ".venv",
    "node_modules",
    ".pytest_cache",
    ".ruff_cache",
}


def extension_revision(runtime) -> str:
    """Fingerprint extension sources, never business inputs or generated session state.

    Directory membership and nanosecond mtimes catch edits/additions/removals without
    reading large plugin assets every query. Directory symlink cycles are skipped.
    """
    home = runtime.paths.home
    roots = {selected_env_path(home, runtime.report.env_file)}
    if runtime.extensions.include_home:
        roots.update((home / "skills", home / ".mcp.yaml"))
    roots.update(item.path for item in runtime.report.configs)
    roots.update(
        root
        for root in (*runtime.extensions.plugin_roots, *runtime.settings.plugins.paths)
        if root.name in runtime.settings.plugins.enabled
    )
    plugins = home / "plugins"
    if plugins.is_dir():
        roots.update(
            root
            for root in plugins.iterdir()
            if root.name in runtime.settings.plugins.enabled
            and root.name not in runtime.paths.build_plugin_ids
        )
    roots.update(
        binding.base_dir / binding.spec.entrypoint.partition(":")[0]
        for binding in runtime.extensions.hooks
    )
    for bindings in runtime.extensions.run_hooks.values():
        roots.update(
            binding.base_dir / binding.spec.entrypoint.partition(":")[0] for binding in bindings
        )
    digest = hashlib.sha256()

    def visit(path: Path, parents=frozenset()):
        digest.update(str(path).encode())
        if not path.exists():
            digest.update(b"missing")
            return
        stat = path.stat()
        real = path.resolve()
        digest.update(str(real).encode())
        if path.is_dir():
            if real in parents:
                return
            for child in sorted(path.iterdir()):
                if child.name not in _IGNORED_RESOURCES:
                    visit(child, parents | {real})
        else:
            digest.update(f"{stat.st_mtime_ns}:{stat.st_ctime_ns}:{stat.st_size}".encode())

    for root in sorted(roots):
        visit(root)
    return digest.hexdigest()


@dataclass(frozen=True)
class HookBinding:
    """One effective Hook declaration and its configuration directory; spec is not copied."""

    base_dir: Path
    spec: HookSpec = field(repr=False)


@dataclass(frozen=True)
class RunHookBinding:
    """One compiled workflow Hook and the directory that declared it."""

    base_dir: Path
    spec: RunHookSpec


@dataclass(frozen=True)
class ExtensionLocations:
    """Plugin/Skill locations, source-bound Hooks and resolved native MCP connections.

    Independent Hooks accumulate across configuration layers. Bindings reference Settings'
    effective declarations and retain each one's directory. Plugin Hooks use plugin roots.
    MCP connection values are frozen and excluded from repr; diagnostics belong to StartupReport.
    include_home enables automatic Home Skills and MCP alongside selected plugins.
    """

    plugin_roots: tuple[Path, ...] = ()
    skill_sources: tuple[tuple[str, str], ...] = ()
    hooks: tuple[HookBinding, ...] = field(default=(), repr=False)
    run_hooks: Mapping[str, tuple[RunHookBinding, ...]] = field(default_factory=dict, repr=False)
    mcp_servers: Mapping = field(default_factory=lambda: MappingProxyType({}), repr=False)
    include_home: bool = True


def locate_extensions(
    paths: RuntimePaths,
    layers: tuple[Layer, ...],
    settings: Settings,
    *,
    include_home: bool = True,
) -> tuple[ExtensionLocations, tuple[tuple[str, tuple[str, ...]], ...]]:
    """Locate extensions and classify candidate plugin origins after configuration merging.

    Hooks come from the effective configuration, not from automatically importing hooks/.
    """
    roots, categories = discover_plugin_roots(paths)
    skill_sources: list[tuple[str, str]] = []
    if include_home:
        _collect_skill_source(paths.home, "User", skill_sources)
    origins = plugin_origins(settings, roots, categories)

    locations = ExtensionLocations(
        plugin_roots=tuple(roots),
        skill_sources=tuple(skill_sources),
        hooks=_bind_hooks(layers, settings.dataagent.hooks),
        include_home=include_home,
    )
    return locations, origins


def discover_plugin_roots(paths: RuntimePaths):
    """Discover installed directories without parsing unrelated manifests."""
    roots: list[Path] = []
    categories: dict[Path, str] = {}
    _collect_plugin_roots("builtin", paths.builtin_plugins, roots, categories)
    # Keep builtin and multiple explicit roots visible to the ambiguity checks.
    _collect_plugin_roots("user", paths.home, roots, categories, skip=paths.build_plugin_ids)
    return roots, categories


def _collect_plugin_roots(
    scope: str,
    root: Path,
    roots: list[Path],
    categories: dict[Path, str],
    *,
    skip: frozenset[str] = frozenset(),
) -> None:
    plugins = root if scope == "builtin" else root / "plugins"
    for real in _plugin_directories(plugins):
        if real.name not in skip and real not in roots:
            roots.append(real)
            categories[real] = scope


def _plugin_directories(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    return [
        child.resolve()
        for child in sorted(root.iterdir())
        if child.is_dir() and not child.name.startswith(".")
    ]


def _skill_entries(directory: Path) -> tuple[list[Path], list[Path]]:
    """Partition one Home source into individual Skills and potential namespaces."""
    own = directory / "SKILL.md"
    if own.exists() or own.is_symlink():
        return [directory], []
    skills, namespaces = [], []
    for child in sorted(directory.iterdir()):
        if child.name in _IGNORED_RESOURCES or child.name.startswith(".") or not child.is_dir():
            continue
        document = child / "SKILL.md"
        if document.exists() or document.is_symlink():
            skills.append(child)
        else:
            namespaces.append(child)
    return skills, namespaces


def home_skill_directories(home: Path, source: str) -> list[str]:
    """Expand a discovered or explicitly selected Home source into read-only mount roots."""
    # An uninstall can race with assembly. Omit only unavailable mounts, never
    # fall back to their parent or mask a path outside Home.
    try:
        skills, _ = _skill_entries(Path(source))
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        return []
    home = home.resolve()
    directories = []
    for skill in skills:
        try:
            directory = skill.resolve(strict=True)
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            continue
        if not directory.is_relative_to(home):
            raise ValueError(f"Skill directory escapes Home: {source}")
        directories.append(str(directory))
    return directories


def _collect_skill_source(
    root: Path,
    label: str | None,
    skill_sources: list[tuple[str, str]],
) -> None:
    """Collect Skill sources under ``root/skills``.

    A directory that directly contains ``SKILL.md`` is one single-skill source.
    A directory whose direct child directories are Skills is a container source.
    Nested namespace containers (for example workspace imports published under
    ``skills/dg-x-<namespace>/<skill>/SKILL.md``) are traversed recursively while
    Skill directories themselves are never descended into. Only sources that
    resolve inside Home are recorded.
    """
    if label is None:
        return
    home = root.resolve()
    seen = {path for path, _ in skill_sources}

    def add(directory: Path) -> None:
        try:
            resolved = directory.resolve()
        except OSError:
            return
        if not resolved.is_relative_to(home):
            return
        source = str(resolved)
        if source not in seen:
            seen.add(source)
            skill_sources.append((source, label))

    def walk(directory: Path, parents: frozenset[Path]) -> None:
        try:
            real = directory.resolve()
        except OSError:
            return
        if not directory.is_dir() or real in parents:
            return
        try:
            skill_children, other_children = _skill_entries(directory)
        except OSError:
            return
        if skill_children:
            add(directory)
        # Skill directories are leaf sources; only recurse into containers such
        # as namespace directories that hold further Skill sources.
        for child in other_children:
            walk(child, parents | {real})

    walk(root / "skills", frozenset())


def plugin_origins(
    settings: Settings,
    roots: list[Path],
    categories: dict[Path, str],
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    origins = []
    for plugin_id in settings.plugins.enabled:
        found = [categories[root] for root in roots if root.name == plugin_id]
        found.extend("explicit" for path in settings.plugins.paths if path.name == plugin_id)
        origins.append((plugin_id, tuple(dict.fromkeys(found))))
    return tuple(origins)


def _bind_hooks(layers: tuple[Layer, ...], hooks: tuple[HookSpec, ...]) -> tuple[HookBinding, ...]:
    """Follow merge's additive order; bind validated declarations without parsing them again."""
    base_dirs = (
        layer.path.parent.resolve()
        for layer in layers
        for _ in layer.data.get("dataagent", {}).get("hooks", ())
    )
    return tuple(
        HookBinding(base_dir, spec) for base_dir, spec in zip(base_dirs, hooks, strict=True)
    )


def bind_run_hooks(selected) -> Mapping[str, tuple[RunHookBinding, ...]]:
    """Workflow hooks belong to the plugin whose params declare them."""
    bindings = {}
    for root, plugin in selected:
        groups = plugin.params.get("run_hooks", {})
        source = root / ".plugin.yaml"
        if not isinstance(groups, Mapping):
            raise ValueError(f"{source}: params.run_hooks must group before_run/after_run")
        for event, entries in groups.items():
            if event not in {"before_run", "after_run"} or not isinstance(entries, (tuple, list)):
                raise ValueError(f"{source}: invalid workflow Hook group {event!r}")
            for entry in entries:
                if not isinstance(entry, Mapping) or "event" in entry:
                    raise ValueError(f"{source}: workflow Hook group supplies its event")
                spec = RunHookSpec.model_validate({**entry, "event": event})
                bindings.setdefault(plugin.id, []).append(RunHookBinding(root, spec))
    return MappingProxyType({key: tuple(value) for key, value in bindings.items()})
