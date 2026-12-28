"""Test helpers that edit real plugin manifests before preparing the public SDK."""

import json
import shutil
from pathlib import Path
from unittest.mock import patch

import yaml

from dataagent import prepare_runtime


def prepare_plugin_runtime(options, *, plugin_params=None):
    """Install independent fixture manifests; no product-side plugin overrides."""
    directory = Path(options.config).parent if options.config else Path(options.cwd) / "home"
    roots = directory / ".fixture-plugins"
    roots.mkdir(exist_ok=True)
    builtin = Path(__file__).parents[1] / "dataagent/plugins"
    for source in builtin.iterdir():
        if source.is_dir() and (source / ".plugin.yaml").exists():
            target = roots / source.name
            if not target.exists():
                shutil.copytree(
                    source, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
                )
    for plugin_id, params in (plugin_params or {}).items():
        root = roots / plugin_id
        if not root.exists():
            # Custom Home plugins already have an independent source directory.
            from dataagent.bootstrap.paths import home_path

            root = home_path(Path(options.cwd or Path.cwd())) / "plugins" / plugin_id
        path = root / ".plugin.yaml"
        manifest = yaml.safe_load(path.read_text())

        def overlay(left, right):
            result = dict(left)
            for key, value in right.items():
                result[key] = (
                    overlay(result.get(key, {}), value) if isinstance(value, dict) else value
                )
            return result

        manifest["params"] = (
            overlay(manifest.get("params", {}), params) if plugin_id == "de-agent" else params
        )
        path.write_text(json.dumps(manifest, ensure_ascii=False))
        for entries in params.get("run_hooks", {}).values():
            for entry in entries:
                relative = Path(entry["entrypoint"].partition(":")[0])
                source = directory / relative
                if source.is_file():
                    target = root / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
    with patch("dataagent.bootstrap.paths.builtin_plugins_path", return_value=roots):
        return prepare_runtime(options)


def bind_test_plugins(runtime):
    """Explicitly rebuild declarations after a test changes its low-level settings."""
    from dataclasses import replace

    from dataagent.extensions.loading import select_plugins

    return replace(
        runtime,
        plugins=tuple(select_plugins(runtime.settings.plugins, runtime.extensions.plugin_roots)),
    )
