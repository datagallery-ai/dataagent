"""Materialize an example's complete plugin copy without modifying installed plugins.

Usage: uv run python examples/copy_plugin.py nl2sql examples/nl2sql-entry/plugins/nl2sql-entry
The target must already contain the complete .plugin.yaml. Its ID/directory must differ
from the source. Config is not merged: the target manifest is preserved verbatim.
"""

import argparse
import os
import re
import shutil
from pathlib import Path

from dataagent import read_yaml


def copy_plugin(source: Path, target: Path) -> Path:
    """Copy implementation files; keep the example's full, independently editable manifest."""
    source, target = source.resolve(), target.resolve()
    original = read_yaml(source / ".plugin.yaml")
    configured = read_yaml(target / ".plugin.yaml")
    if configured["id"] != target.name or configured["id"] == original["id"]:
        raise ValueError("Example copy needs its own ID matching the target directory")
    if source == target or source in target.parents or target in source.parents:
        raise ValueError("Source and target plugin directories must be independent")
    for path in source.rglob("*"):
        relative = path.relative_to(source)
        if any(part in {"__pycache__", ".git"} for part in relative.parts):
            continue
        if (
            not path.is_file()
            or relative in {Path(".plugin.yaml"), Path(".gitignore")}
            or path.suffix == ".pyc"
        ):
            continue
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        # Bundled plugins with hyphenated IDs use Python package names with
        # underscores, so replacing their ID also updates fixed tool/context refs.
        # NL2SQL's Python package is named nl2sql: preserve module imports and its
        # public compiled-child name, updating only canonical tool references.
        if path.suffix in {".py", ".yaml", ".yml", ".md"}:
            text = path.read_text(encoding="utf-8")
            links = []
            if path.suffix == ".md":
                # Preserve link targets while renaming IDs. External repository
                # resources need a new relative path from the copied document.
                def preserve_link(match):
                    target = match[2]
                    if not target.startswith(("#", "/")) and not re.match(
                        r"[a-zA-Z][a-zA-Z0-9+.-]*:", target
                    ):
                        link_path, separator, anchor = target.partition("#")
                        resolved = (path.parent / link_path).resolve()
                        if not resolved.is_relative_to(source):
                            target = Path(os.path.relpath(resolved, destination.parent)).as_posix()
                            if separator:
                                target += "#" + anchor
                    links.append(target)
                    return f"{match[1]}(__EXAMPLE_LINK_{len(links) - 1}__)"

                text = re.sub(r"(\[[^\]]*\])\(([^)]+)\)", preserve_link, text)
            if "-" in original["id"]:
                text = text.replace(original["id"], configured["id"])
            else:
                text = text.replace(original["id"] + "__", configured["id"] + "__")
                for accessor in ("get_plugin_config", "get_plugin_state", "get_plugin_hitl_config"):
                    for quote in ('"', "'"):
                        text = text.replace(
                            f"{accessor}({quote}{original['id']}{quote})",
                            f"{accessor}({quote}{configured['id']}{quote})",
                        )
            for index, link_target in enumerate(links):
                text = text.replace(f"__EXAMPLE_LINK_{index}__", link_target)
            destination.write_text(text, encoding="utf-8")
        else:
            shutil.copy2(path, destination)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", help="Bundled plugin ID, e.g. nl2sql")
    parser.add_argument(
        "target", type=Path, help="Example plugin directory containing .plugin.yaml"
    )
    args = parser.parse_args()
    import dataagent

    source = Path(dataagent.__file__).parent / "plugins" / args.source
    print(copy_plugin(source, args.target))


if __name__ == "__main__":
    main()
