"""Example copies keep their complete configuration while materializing code."""

import os
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest

from examples.copy_plugin import copy_plugin


def test_bird_example_builds_in_a_clean_python_process(tmp_path):
    """Unit imports must not mask plugin factories importing after loader cleanup."""
    project = Path(__file__).resolve().parents[1]
    script = dedent("""\
        import json
        import sys
        from pathlib import Path

        from dataagent import LaunchOptions, create_agent, prepare_runtime, read_yaml
        from examples.copy_plugin import copy_plugin

        project, directory = map(Path, sys.argv[1:])
        source = project / "examples/nl2sql-bird-workflow"
        config = read_yaml(source / "config.yaml")
        target = directory / "plugins/nl2sql-bird"
        target.mkdir(parents=True)
        manifest = read_yaml(source / "plugins/nl2sql-bird/.plugin.yaml")
        manifest_path = target / ".plugin.yaml"
        manifest_path.write_text(json.dumps(manifest))
        copy_plugin(project / "dataagent/plugins/nl2sql", target)
        config["plugins"]["paths"] = [str(target)]
        config_path = directory / "config.yaml"
        config_path.write_text(json.dumps(config))
        env_file = directory / "test.env"
        env_file.write_text("")
        options = LaunchOptions(config=config_path, env_file=env_file)

        assert "nl2sql" not in sys.modules
        with create_agent(prepare_runtime(options)) as agent:
            assert agent.graph is not None
        assert "nl2sql" not in sys.modules

        manifest["params"]["bird-validator"]["checkers"] = ["not-a-checker"]
        manifest_path.write_text(json.dumps(manifest))
        try:
            with create_agent(prepare_runtime(options)) as agent:
                agent.graph
        except ValueError as error:
            assert "unknown bird-validator.checkers" in str(error), error
        else:
            raise AssertionError("Invalid checker should fail validation")
        print("BIRD example builds without a global nl2sql package")
    """)
    result = subprocess.run(
        [sys.executable, "-c", script, str(project), str(tmp_path)],
        cwd=project,
        env={
            **os.environ,
            "DATAAGENT_HOME": str(tmp_path / "home"),
            "BIRD_EVAL_BASE_URL": "https://model.invalid/v1",
            "BIRD_EVAL_API_KEY": "unused-test-key",
            "BIRD_SEMANTIC_BASE_URL": "https://semantic.invalid",
            "BIRD_SEMANTIC_DATABASE_NAME": "orders",
            "BIRD_SQLITE_PATH": str(tmp_path / "orders.sqlite"),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "BIRD example builds" in result.stdout


def test_copy_preserves_manifest_ignore_rules_and_updates_fixed_references(tmp_path):
    source, target = tmp_path / "data-qa", tmp_path / "data-qa-example"
    source.mkdir()
    target.mkdir()
    (source / ".plugin.yaml").write_text("id: data-qa\nparams: {database: original}\n")
    (source / ".gitignore").write_text("*.csv\n")
    (source / "tool.py").write_text('CONFIG = "data-qa"\nTOOL = "data-qa__query"\n')
    (source / "__pycache__").mkdir()
    (source / "__pycache__/tool.pyc").write_bytes(b"cached")
    manifest = "id: data-qa-example\nparams: {database: scenario}\n"
    ignored = "*\n!.plugin.yaml\n!.gitignore\n"
    (target / ".plugin.yaml").write_text(manifest)
    (target / ".gitignore").write_text(ignored)

    assert copy_plugin(source, target) == target
    assert (target / ".plugin.yaml").read_text() == manifest
    assert (target / ".gitignore").read_text() == ignored
    assert '"data-qa-example__query"' in (target / "tool.py").read_text()
    assert not (target / "__pycache__").exists()
    assert '"data-qa__query"' in (source / "tool.py").read_text()


def test_copy_rejects_reusing_the_bundled_plugin_id(tmp_path):
    source, target = tmp_path / "source", tmp_path / "data-qa"
    source.mkdir()
    target.mkdir()
    for root in (source, target):
        (root / ".plugin.yaml").write_text("id: data-qa\n")
    with pytest.raises(ValueError, match="own ID"):
        copy_plugin(source, target)


def test_copy_keeps_links_to_resources_when_id_and_directory_depth_change(tmp_path):
    source = tmp_path / "builtin/data-qa"
    target = tmp_path / "example/plugins/data-qa-example"
    source.mkdir(parents=True)
    target.mkdir(parents=True)
    (source / ".plugin.yaml").write_text("id: data-qa\n")
    (target / ".plugin.yaml").write_text("id: data-qa-example\n")
    external = tmp_path / "docs/data-qa.md"
    external.parent.mkdir()
    external.write_text("# Shared documentation\n")
    (source / "README.md").write_text(
        "data-qa__query\n"
        "[shared](../../docs/data-qa.md#usage)\n"
        "[local](.plugin.yaml)\n"
        "[remote](https://example.com/data-qa)\n"
    )
    (source / "skills").mkdir()
    (source / "skills/notes.md").write_text("More instructions\n")
    copy_plugin(source, target)
    copied = (target / "README.md").read_text()
    assert "data-qa-example__query" in copied
    assert "[shared](../../../docs/data-qa.md#usage)" in copied
    assert "[local](.plugin.yaml)" in copied
    assert "[remote](https://example.com/data-qa)" in copied
    assert (target / "skills/notes.md").read_text() == "More instructions\n"
