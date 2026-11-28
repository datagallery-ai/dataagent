"""Main configuration owns HITL runtime settings; plugins declare capabilities only."""

import json

import pytest

from dataagent import LaunchOptions, prepare_runtime
from dataagent.assembly.graph import load_extensions
from dataagent.bootstrap.config_files import ConfigurationLoadError
from dataagent.extensions.hitl import HITLMiddleware


def runtime(tmp_path, overrides, *, plugin_hitl=None):
    root = tmp_path / "example"
    root.mkdir()
    (root / "service.py").write_text(
        "class Service:\n"
        "    def __init__(self, config): self.config = config\n"
        "    async def answer(self, request, context): return {'answer': 'ok'}\n"
    )
    manifest = {"id": "example"}
    if plugin_hitl is not None:
        manifest["hitl"] = plugin_hitl
    (root / ".plugin.yaml").write_text(json.dumps(manifest))
    config = {
        "models": {
            "primary": {"name": "unused", "base_url": "http://localhost/v1", "api_key": "unused"}
        },
        "plugins": {"enabled": ["example"], "paths": [str(root)]},
    }
    if overrides is not None:
        config["hitl"] = overrides
    path = tmp_path / "config.yaml"
    path.write_text(json.dumps(config))
    return prepare_runtime(LaunchOptions(cwd=tmp_path, config=path))


@pytest.mark.parametrize(
    "overrides, expected_mode, expected_budget",
    [
        (None, "human", 4),
        ({}, "human", 4),
        ({"hitl_auto_resolve": True, "hitl_budget": 0}, "auto", 0),
        ({"hitl_auto_resolve": False}, "human", 4),
    ],
)
def test_main_settings_control_plugin_hitl(tmp_path, overrides, expected_mode, expected_budget):
    prepared = runtime(
        tmp_path,
        overrides,
        plugin_hitl={
            "answer_service": "service.py:Service",
        },
    )
    compiled = load_extensions(prepared)
    (middleware,) = [m for m in compiled["middleware"] if isinstance(m, HITLMiddleware)]
    assert middleware.answer_mode == expected_mode
    assert middleware.answer_budget == expected_budget
    assert [tool.name for tool in middleware.tools] == ["request_human_feedback"]
    if expected_mode == "auto":
        assert middleware.answer_service.config["hitl_budget"] == expected_budget


def test_main_auto_and_index_path_reach_declared_service(tmp_path, monkeypatch):
    monkeypatch.setenv("HITL_TEST_INDEX", "golden/tasks.json")
    prepared = runtime(
        tmp_path,
        {
            "enabled": True,
            "hitl_auto_resolve": True,
            "hitl_budget": 3,
            "hitl_task_index_path": "$env{HITL_TEST_INDEX}",
        },
        plugin_hitl={"answer_service": "service.py:Service"},
    )
    compiled = load_extensions(prepared)
    (middleware,) = [m for m in compiled["middleware"] if isinstance(m, HITLMiddleware)]
    assert middleware.answer_mode == "auto" and middleware.answer_budget == 3
    assert middleware.answer_service.config["hitl_task_index_path"] == str(
        tmp_path / "golden/tasks.json"
    )


def test_global_disable_does_not_load_plugin_hitl_resources(tmp_path):
    prepared = runtime(
        tmp_path,
        {"enabled": False},
        plugin_hitl={
            "answer_service": "missing.py:Service",
            "instructions": "missing.md",
        },
    )
    compiled = load_extensions(prepared)
    assert not any(isinstance(m, HITLMiddleware) for m in compiled["middleware"])


def test_main_enabled_does_not_declare_hitl_for_unrelated_plugins(tmp_path):
    prepared = runtime(tmp_path, {"enabled": True})
    assert not any(isinstance(m, HITLMiddleware) for m in load_extensions(prepared)["middleware"])


@pytest.mark.parametrize(
    "field,value",
    [
        ("enabled", True),
        ("hitl_auto_resolve", False),
        ("hitl_budget", 4),
        ("hitl_task_index_path", "tasks.json"),
    ],
)
def test_plugin_rejects_runtime_settings(tmp_path, field, value):
    with pytest.raises(ValueError, match=field):
        runtime(tmp_path, None, plugin_hitl={field: value})


def test_auto_requires_a_declared_service(tmp_path):
    prepared = runtime(tmp_path, {"hitl_auto_resolve": True}, plugin_hitl={})
    with pytest.raises(ValueError, match="auto HITL requires answer_service"):
        load_extensions(prepared)


@pytest.mark.parametrize(
    "overrides",
    [
        {"enabled": "false"},
        {"hitl_auto_resolve": 1},
        {"hitl_budget": -1},
        {"hitl_budget": True},
        {"hitl_task_index_path": 123},
        {"answer_service": "service.py:Service"},
        {"policies": []},
    ],
)
def test_main_hitl_rejects_invalid_values_and_declaration_fields(tmp_path, overrides):
    with pytest.raises(ConfigurationLoadError):
        runtime(tmp_path, overrides)
