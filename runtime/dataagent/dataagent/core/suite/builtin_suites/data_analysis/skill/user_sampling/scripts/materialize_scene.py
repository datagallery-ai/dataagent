"""Copy the named scene file into the workspace and materialize the warehouse profile.

The warehouse is chosen with ``--warehouse`` (required — there is deliberately no
default dialect: guessing one renders a profile for the wrong warehouse and only
fails later, at the warehouse, after wasting a run); the profile from
``sql_dialect.py`` renders both ``data_source.md`` and the machine-readable
``data_source.json`` into the workspace, so switching warehouses never edits a
document by hand.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path

_SCENE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
SUITE_ROOT = Path(__file__).resolve().parents[3]
SCENES_DIR = SUITE_ROOT / "config" / "scenes"

if str(SUITE_ROOT) not in sys.path:
    sys.path.insert(0, str(SUITE_ROOT))

import sql_dialect  # noqa: E402  (suite-root module, path set above)


def materialize(
    scene_name: str,
    dest_dir: Path,
    warehouse: str,
) -> tuple[Path, Path, Path]:
    name = str(scene_name or "").strip()
    if not _SCENE_NAME.fullmatch(name):
        raise ValueError(f"scene_name must match a file in config/scenes: {scene_name!r}")
    source = SCENES_DIR / f"{name}.yaml"
    if not source.is_file():
        raise FileNotFoundError(f"scene file not found: config/scenes/{name}.yaml")
    if not str(warehouse or "").strip():
        raise ValueError("warehouse（仓方言）必须显式指定；任务文本未指明时停下询问，禁止默认值")
    profile = sql_dialect.get_profile(warehouse)

    dest_dir.mkdir(parents=True, exist_ok=True)
    scene_dest = dest_dir / "scene.yaml"
    shutil.copyfile(source, scene_dest)
    md_dest = dest_dir / "data_source.md"
    md_dest.write_text(sql_dialect.render_data_source_md(profile), encoding="utf-8")
    json_dest = dest_dir / "data_source.json"
    json_dest.write_text(
        json.dumps(profile.data_source_payload(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return scene_dest, md_dest, json_dest


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Copy one scene yaml and materialize the warehouse profile into the workspace"
    )
    parser.add_argument("--scene-name", required=True, help="Stem of config/scenes/<scene_name>.yaml")
    parser.add_argument(
        "--warehouse",
        choices=sql_dialect.SUPPORTED_DIALECTS,
        required=True,
        help="Warehouse dialect; renders data_source.json / data_source.md from its profile",
    )
    parser.add_argument("--dest", type=Path, default=Path("."), help="Workspace directory")
    args = parser.parse_args(argv)
    try:
        scene_dest, md_dest, json_dest = materialize(args.scene_name, args.dest, args.warehouse)
    except (ValueError, FileNotFoundError, OSError) as exc:
        raise SystemExit(f"materialize_scene failed: {exc}") from exc
    print(scene_dest.resolve())
    print(md_dest.resolve())
    print(json_dest.resolve())


if __name__ == "__main__":
    main(sys.argv[1:])
