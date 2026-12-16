from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_SCRIPT = (
    Path(__file__).resolve().parents[3]
    / "dataagent"
    / "core"
    / "suite"
    / "builtin_suites"
    / "data_analysis"
    / "skill"
    / "user_sampling"
    / "scripts"
    / "materialize_scene.py"
)


def _load_module():
    spec = importlib.util.spec_from_file_location("materialize_scene", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_materialize_copies_named_scene(tmp_path: Path) -> None:
    mod = _load_module()
    scene_dest, md_dest, json_dest = mod.materialize("game_scene", tmp_path, "clickhouse")
    text = scene_dest.read_text(encoding="utf-8")
    assert "scene_id: game_user_targeting" in text
    assert "semantic_scene: game_scene" in text
    assert "match_terms:" in text
    md_text = md_dest.read_text(encoding="utf-8")
    assert "sql_warehouse" in md_text
    payload = json.loads(json_dest.read_text(encoding="utf-8"))
    assert payload["dialect"] == "clickhouse"
    assert payload["resource_id"] == "sql_warehouse"
    assert payload["catalog_columns"] == "system.columns"


def test_materialize_rejects_unknown_or_unsafe_name(tmp_path: Path) -> None:
    mod = _load_module()
    with pytest.raises(FileNotFoundError):
        mod.materialize("missing_scene", tmp_path, "clickhouse")
    with pytest.raises(ValueError):
        mod.materialize("../scene", tmp_path, "clickhouse")
