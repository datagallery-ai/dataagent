"""Tests for the runtime extension catalog, session-scoped selections, and validation diagnostics."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import pytest
from conftest import ScriptedModel
from langchain_core.messages import AIMessage

from dataagent.bootstrap import LaunchOptions, prepare_runtime
from dataagent.bootstrap.startup import refresh_extensions
from dataagent.extensions.skills import skill_document
from dataagent.server import agents as server_agents
from dataagent.server import envelopes
from dataagent.server.agents import _apply_extension_selection
from dataagent.server.app import create_app
from dataagent.server.envelopes import error
from dataagent.server.product import is_conversation_path


def _write_skill(root, name: str, text: str = "User skill evidence."):
    path = root / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: {name}\ndescription: Test Skill {name}\n---\n{text}\n")
    return path


def test_skill_document_returns_metadata_and_markdown(tmp_path):
    path = _write_skill(tmp_path, "sample", "Detailed instructions.")
    document = skill_document(path, root=tmp_path)
    assert document["metadata"]["name"] == "sample"
    assert document["metadata"]["description"] == "Test Skill sample"
    assert document["content"].endswith("Detailed instructions.\n")


def test_skill_document_rejects_invalid_frontmatter(tmp_path):
    path = tmp_path / "broken" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text("# No frontmatter\n")
    try:
        skill_document(path, root=tmp_path)
    except ValueError as exc:
        assert "Invalid Skill metadata" in str(exc)
    else:
        raise AssertionError("Expected ValueError for missing frontmatter")


def test_apply_extension_selection_scopes_plugins_and_skills(runtime, tmp_path):
    home = runtime.paths.home
    skills_root = home / "skills"
    _write_skill(skills_root, "alpha", "Alpha evidence.")
    _write_skill(skills_root, "beta", "Beta evidence.")
    refreshed = refresh_extensions(runtime)
    assert refreshed.extensions.skill_sources

    selected = _apply_extension_selection(
        refreshed, {"plugins": [], "skills": ["alpha"]}, "revision"
    )
    assert selected is not refreshed
    assert selected.settings.plugins.enabled == ()
    assert selected.selected_plugins() == []
    assert refreshed.settings.plugins.enabled == ("common",)
    assert len(selected.extensions.skill_sources) == 1
    assert Path(selected.extensions.skill_sources[0][0]).name == "alpha"
    assert "beta" not in str(selected.extensions.skill_sources)


def test_apply_extension_selection_matches_frontmatter_name(tmp_path, common_plugin):
    home = tmp_path / "home"
    skills_root = home / "skills"
    directory = _write_skill(skills_root, "folder-name", "Alpha evidence.")
    text = directory.read_text().replace("name: folder-name", "name: alpha-name")
    directory.write_text(text)
    _write_skill(skills_root, "beta", "Beta evidence.")
    (home / "config.yaml").write_text(
        json.dumps(
            {
                "models": {
                    "primary": {
                        "name": "test-model",
                        "base_url": "https://example.invalid/v1",
                        "api_key": "test-secret",
                    }
                },
                "plugins": {"enabled": ["common"]},
            }
        )
    )
    runtime = prepare_runtime(LaunchOptions(cwd=tmp_path))
    selected = _apply_extension_selection(runtime, {"skills": ["alpha-name"]}, "revision")
    assert [Path(path).name for path, _ in selected.extensions.skill_sources] == ["folder-name"]


def test_apply_extension_selection_ignores_unreadable_source(runtime):
    skills_root = runtime.paths.home / "skills"
    _write_skill(skills_root, "alpha", "Alpha evidence.")
    refreshed = refresh_extensions(runtime)
    shutil.rmtree(skills_root)
    selected = _apply_extension_selection(refreshed, {"skills": ["alpha"]}, "revision")
    assert selected.extensions.skill_sources == ()


def test_apply_extension_selection_noop_returns_same_runtime(runtime):
    assert _apply_extension_selection(runtime, {}, "revision") is runtime


def test_apply_extension_selection_discovers_nested_namespace_skills(runtime):
    skills_root = runtime.paths.home / "skills"
    namespace = skills_root / "dg-x-54b1f935337547-bc1c6520699"
    _write_skill(namespace, "alpha", "Alpha evidence.")
    _write_skill(namespace, "beta", "Beta evidence.")
    _write_skill(skills_root, "gamma", "Gamma evidence.")
    refreshed = refresh_extensions(runtime)
    assert {path for path, _ in refreshed.extensions.skill_sources} == {
        str(skills_root.resolve()),
        str(namespace.resolve()),
    }

    selected = _apply_extension_selection(refreshed, {"skills": ["alpha"]}, "revision")
    assert [Path(path).name for path, _ in selected.extensions.skill_sources] == ["alpha"]
    assert refreshed.extensions.skill_sources

    empty = _apply_extension_selection(refreshed, {"skills": []}, "revision")
    assert empty.extensions.skill_sources == ()


def test_apply_extension_selection_single_skill_source(runtime):
    skills_root = runtime.paths.home / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    (skills_root / "SKILL.md").write_text(
        "---\nname: solo\ndescription: Solo Skill\n---\nSolo evidence.\n"
    )
    refreshed = refresh_extensions(runtime)
    assert refreshed.extensions.skill_sources == ((str(skills_root.resolve()), "User"),)
    selected = _apply_extension_selection(refreshed, {"skills": ["solo"]}, "revision")
    assert selected.extensions.skill_sources == ((str(skills_root.resolve()), "User"),)
    empty = _apply_extension_selection(refreshed, {"skills": []}, "revision")
    assert empty.extensions.skill_sources == ()


def test_error_envelope_includes_diagnostics():
    response = error(
        "BAD_REQUEST",
        "body: invalid",
        422,
        [{"path": "body.threadId", "message": "Invalid"}],
    )
    assert response.status_code == 422
    body = json.loads(response.body)
    assert body["error"]["diagnostics"] == [{"path": "body.threadId", "message": "Invalid"}]


def test_extension_routes_are_conversation_ready():
    for path in (
        "/api/v1/extensions/revision",
        "/api/v1/extensions/plugins",
        "/api/v1/extensions/plugins/demo/tools/echo/invoke",
        "/api/v1/skills",
        "/api/v1/skills/sample",
    ):
        assert is_conversation_path(path) is True


def _gui(text: str, thread: str, selection: dict | None = None) -> dict:
    payload = {
        "threadId": thread,
        "runId": str(uuid4()),
        "messages": [{"id": str(uuid4()), "role": "user", "content": text}],
        "tools": [],
        "context": [],
        "state": {},
        "forwardedProps": {},
    }
    if selection is not None:
        payload["extensionSelection"] = selection
    return payload


async def test_extension_catalog_routes_list_plugins_and_skills(tmp_path, common_plugin):
    _write_skill(tmp_path / "home/skills", "personal")
    home_config = tmp_path / "home/config.yaml"
    home_config.write_text(
        json.dumps(
            {
                "models": {
                    "primary": {
                        "name": "test-model",
                        "base_url": "https://example.invalid/v1",
                        "api_key": "test-secret",
                    }
                },
                "plugins": {"enabled": ["common"]},
            }
        )
    )
    runtime = prepare_runtime(LaunchOptions(cwd=tmp_path))
    assert runtime.extensions.skill_sources
    application = create_app(runtime, model=ScriptedModel(responses=[AIMessage(content="ok")]))
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8787", timeout=30
        ) as http:
            plugins = await http.get("/api/v1/extensions/plugins")
            assert plugins.status_code == 200
            assert any(item["id"] == "common" for item in plugins.json()["data"]["plugins"])
            revision = await http.get("/api/v1/extensions/revision")
            assert revision.status_code == 200
            assert "common" in revision.json()["data"]["plugins"]
            skills = await http.get("/api/v1/skills")
            assert skills.status_code == 200
            names = {item["name"] for item in skills.json()["data"]["skills"]}
            assert "personal" in names
            document = await http.get("/api/v1/skills/personal")
            assert document.status_code == 200
            assert "Test Skill personal" in document.json()["data"]["content"]
            missing = await http.get("/api/v1/skills/not-installed")
            assert missing.status_code == 404
            assert missing.json()["error"]["code"] == "RESOURCE_NOT_FOUND"


@pytest.mark.parametrize("name", ["alpha", "3d-report", "2026"])
async def test_nested_namespace_skills_are_listed_and_selectable(tmp_path, common_plugin, name):
    namespace = tmp_path / "home/skills/dg-x-54b1f935337547-bc1c6520699"
    _write_skill(namespace, name)
    _write_skill(namespace, "beta")
    (tmp_path / "home/config.yaml").write_text(
        json.dumps(
            {
                "models": {
                    "primary": {
                        "name": "test-model",
                        "base_url": "https://example.invalid/v1",
                        "api_key": "test-secret",
                    }
                },
                "plugins": {"enabled": ["common"]},
            }
        )
    )
    runtime = prepare_runtime(LaunchOptions(cwd=tmp_path))
    assert str(namespace.resolve()) in {path for path, _ in runtime.extensions.skill_sources}
    model = ScriptedModel(responses=[AIMessage(content="ok")])
    application = create_app(runtime, model=model)
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8787", timeout=30
        ) as http:
            skills = await http.get("/api/v1/skills")
            assert skills.status_code == 200
            names = {item["name"] for item in skills.json()["data"]["skills"]}
            assert {name, "beta"} <= names
            document = await http.get(f"/api/v1/skills/{name}")
            assert document.status_code == 200
            assert document.json()["data"]["name"] == name

            selected = await http.post(
                "/api/v1/runs",
                json=_gui("Use selected", "nested-thread", {"plugins": [], "skills": [name]}),
            )
            assert selected.status_code == 200, selected.text
            prompt = "\n".join(str(m.content) for m in model.requests[0])
            assert f"Test Skill {name}" in prompt
            assert "description: Test Skill beta" not in prompt


async def test_extension_selection_applies_to_run_and_restores_baseline(tmp_path, common_plugin):
    _write_skill(tmp_path / "home/skills", "alpha")
    _write_skill(tmp_path / "home/skills", "beta")
    (tmp_path / "home/config.yaml").write_text(
        json.dumps(
            {
                "models": {
                    "primary": {
                        "name": "test-model",
                        "base_url": "https://example.invalid/v1",
                        "api_key": "test-secret",
                    }
                },
                "plugins": {"enabled": ["common"]},
            }
        )
    )
    runtime = prepare_runtime(LaunchOptions(cwd=tmp_path))
    model = ScriptedModel(responses=[AIMessage(content="ok"), AIMessage(content="ok")])
    application = create_app(runtime, model=model)
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8787", timeout=30
        ) as http:
            scoped = await http.post(
                "/api/v1/runs",
                json=_gui("Use alpha", "scoped-thread", {"plugins": [], "skills": ["alpha"]}),
            )
            assert scoped.status_code == 200, scoped.text
            first_prompt = "\n".join(str(m.content) for m in model.requests[0])
            assert "Test Skill alpha" in first_prompt
            assert "description: Test Skill beta" not in first_prompt

            baseline = await http.post("/api/v1/runs", json=_gui("Use all", "baseline-thread"))
            assert baseline.status_code == 200, baseline.text
            assert runtime.settings.plugins.enabled == ("common",)
            assert application.state.agents.runtime.settings.plugins.enabled == ("common",)

            health = await http.get("/healthz")
            assert health.status_code == 200
            assert health.json()["data"]["conversation"]["ready"] is True
            catalog = await http.get("/api/v1/extensions/plugins")
            assert any(item["id"] == "common" for item in catalog.json()["data"]["plugins"])


async def test_empty_skill_selection_excludes_all_skills(tmp_path, common_plugin):
    _write_skill(tmp_path / "home/skills", "alpha")
    _write_skill(tmp_path / "home/skills", "beta")
    (tmp_path / "home/config.yaml").write_text(
        json.dumps(
            {
                "models": {
                    "primary": {
                        "name": "test-model",
                        "base_url": "https://example.invalid/v1",
                        "api_key": "test-secret",
                    }
                },
                "plugins": {"enabled": ["common"]},
            }
        )
    )
    runtime = prepare_runtime(LaunchOptions(cwd=tmp_path))
    model = ScriptedModel(responses=[AIMessage(content="ok")])
    application = create_app(runtime, model=model)
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8787", timeout=30
        ) as http:
            response = await http.post(
                "/api/v1/runs",
                json=_gui(
                    "No skills",
                    "empty-skills-thread",
                    {"plugins": ["common"], "skills": []},
                ),
            )
            assert response.status_code == 200, response.text
            prompt = "\n".join(str(m.content) for m in model.requests[0])
            assert "Test Skill alpha" not in prompt
            assert "Test Skill beta" not in prompt


async def test_extension_selection_cache_key_isolates_same_thread(tmp_path, common_plugin):
    _write_skill(tmp_path / "home/skills", "alpha")
    _write_skill(tmp_path / "home/skills", "beta")
    (tmp_path / "home/config.yaml").write_text(
        json.dumps(
            {
                "models": {
                    "primary": {
                        "name": "test-model",
                        "base_url": "https://example.invalid/v1",
                        "api_key": "test-secret",
                    }
                },
                "plugins": {"enabled": ["common"]},
            }
        )
    )
    runtime = prepare_runtime(LaunchOptions(cwd=tmp_path))
    model = ScriptedModel(responses=[AIMessage(content="ok"), AIMessage(content="ok")])
    application = create_app(runtime, model=model)
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8787", timeout=30
        ) as http:
            first = await http.post(
                "/api/v1/runs",
                json=_gui("Use alpha", "same-thread", {"plugins": [], "skills": ["alpha"]}),
            )
            assert first.status_code == 200, first.text
            second = await http.post(
                "/api/v1/runs",
                json=_gui("Use beta", "same-thread", {"plugins": [], "skills": ["beta"]}),
            )
            assert second.status_code == 200, second.text
            second_prompt = "\n".join(str(m.content) for m in model.requests[1])
            assert "Test Skill beta" in second_prompt
            assert "description: Test Skill alpha" not in second_prompt
            assert application.state.agents.runtime.settings.plugins.enabled == ("common",)


async def test_invalid_extension_selection_returns_validation_envelope(tmp_path, common_plugin):
    (tmp_path / "home/config.yaml").write_text(
        json.dumps(
            {
                "models": {
                    "primary": {
                        "name": "test-model",
                        "base_url": "https://example.invalid/v1",
                        "api_key": "test-secret",
                    }
                },
                "plugins": {"enabled": ["common"]},
            }
        )
    )
    runtime = prepare_runtime(LaunchOptions(cwd=tmp_path))
    application = create_app(runtime, model=ScriptedModel(responses=[AIMessage(content="ok")]))
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8787", timeout=30
        ) as http:
            bad = await http.post(
                "/api/v1/runs",
                json=_gui("Invalid", "invalid-thread", {"plugins": ["../evil"]}),
            )
            assert bad.status_code == 422
            body = bad.json()
            assert body["success"] is False
            assert body["error"]["code"] == "BAD_REQUEST"
            assert body["error"]["diagnostics"]
            for selection in (
                {"plugins": ["3d-report"]},
                {"skills": ["../bad"]},
                {"skills": ["3--report"]},
                {"skills": ["3" * 65]},
            ):
                invalid = await http.post(
                    "/api/v1/runs", json=_gui("Invalid", "invalid-thread", selection)
                )
                assert invalid.status_code == 422


def test_status_code_map_contains_422_without_shifted_key():
    assert envelopes._STATUS_CODES[422] == "BAD_REQUEST"
    assert 446 not in envelopes._STATUS_CODES


async def test_extension_catalog_loads_configured_mcp_before_first_run(runtime):
    (runtime.paths.home / ".mcp.yaml").write_text(
        json.dumps(
            {"mcpServers": {"remote": {"type": "http", "url": "https://example.invalid/mcp"}}}
        )
    )
    refreshed = refresh_extensions(runtime)
    assert refreshed.extensions.mcp_servers
    application = create_app(refreshed, model=ScriptedModel(responses=[]))
    discover = AsyncMock(return_value=[])
    with patch.object(server_agents, "load_mcp_tools", discover):
        async with application.router.lifespan_context(application):
            transport = httpx.ASGITransport(app=application)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1:8787", timeout=30
            ) as http:
                plugins = await http.get("/api/v1/extensions/plugins")
                assert plugins.status_code == 200, plugins.text
                assert any(item["id"] == "common" for item in plugins.json()["data"]["plugins"])
                skills = await http.get("/api/v1/skills")
                assert skills.status_code == 200, skills.text
                assert skills.json()["data"]["revision"] == plugins.json()["data"]["revision"]


async def test_first_session_plugin_exclusion_does_not_hide_catalog_tools(runtime):
    model = ScriptedModel(responses=[AIMessage(content="ok")])
    application = create_app(runtime, model=model)
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8787", timeout=30
        ) as http:
            selected = await http.post(
                "/api/v1/runs",
                json=_gui("No plugins", "disabled-plugins-thread", {"plugins": []}),
            )
            assert selected.status_code == 200, selected.text
            assert not any(name.startswith("common__") for name in model.tool_schemas[-1])
            catalog = await http.get("/api/v1/extensions/plugins")
            assert catalog.status_code == 200, catalog.text
            common = next(
                item for item in catalog.json()["data"]["plugins"] if item["id"] == "common"
            )
            tools = {item["name"]: item for item in common["tools"]}
            assert tools["common__summarize_numbers"]["invocable"] is True
            invoked = await http.post(
                "/api/v1/extensions/plugins/common/tools/summarize_numbers/invoke",
                json={"arguments": {"numbers": [1, 2, 3]}},
            )
            assert invoked.status_code == 200, invoked.text
            result = invoked.json()["data"]["result"]
            assert result["count"] == 3
            assert result["sum"] == 6


async def test_installed_skill_refreshes_after_initial_empty_catalog(runtime):
    model = ScriptedModel(responses=[AIMessage(content="ok")])
    application = create_app(runtime, model=model)
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8787", timeout=30
        ) as http:
            before = await http.get("/api/v1/skills")
            assert before.status_code == 200, before.text
            assert before.json()["data"]["skills"] == []
            _write_skill(runtime.paths.home / "skills", "installed")
            run = await http.post("/api/v1/runs", json=_gui("hello", "install-thread"))
            assert run.status_code == 200, run.text
            after = await http.get("/api/v1/skills")
            assert after.status_code == 200, after.text
            data = after.json()["data"]
            assert data["revision"] != before.json()["data"]["revision"]
            assert [item["name"] for item in data["skills"]] == ["installed"]
            document = await http.get("/api/v1/skills/installed")
            assert document.status_code == 200, document.text
            assert "Test Skill installed" in document.json()["data"]["content"]


async def test_nested_child_skill_is_not_listed_or_selected(tmp_path, runtime):
    skills_root = tmp_path / "home/skills"
    _write_skill(skills_root, "alpha", "Alpha evidence.")
    nested = skills_root / "alpha/child/SKILL.md"
    nested.parent.mkdir(parents=True)
    nested.write_text("---\nname: beta\ndescription: Hidden child beta\n---\nBeta evidence.\n")
    refreshed = refresh_extensions(runtime)
    assert str(skills_root.resolve()) in {path for path, _ in refreshed.extensions.skill_sources}
    model = ScriptedModel(responses=[AIMessage(content="ok")])
    application = create_app(refreshed, model=model)
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8787", timeout=30
        ) as http:
            catalog = await http.get("/api/v1/skills")
            assert catalog.status_code == 200, catalog.text
            names = {item["name"] for item in catalog.json()["data"]["skills"]}
            assert names == {"alpha"}
            missing = await http.get("/api/v1/skills/beta")
            assert missing.status_code == 404
            run = await http.post(
                "/api/v1/runs",
                json=_gui(
                    "Use alpha",
                    "leaf-thread",
                    {"plugins": [], "skills": ["alpha"]},
                ),
            )
            assert run.status_code == 200, run.text
            prompt = "\n".join(str(message.content) for message in model.requests[0])
            assert "Test Skill alpha" in prompt
            assert "Hidden child beta" not in prompt
            assert "name: beta" not in prompt


async def test_invoke_rejects_plugin_tools_that_need_session_runtime(tmp_path, common_plugin):
    plugin = tmp_path / "home/plugins/runtime-tool"
    plugin.mkdir(parents=True)
    (plugin / "tools.py").write_text(
        "from langchain.tools import ToolRuntime\n"
        "from langchain_core.tools import tool\n"
        "\n"
        "from dataagent import AgentContext\n"
        "\n"
        "@tool\n"
        "def needs_runtime(runtime: ToolRuntime[AgentContext], value: str) -> str:\n"
        '    """Read session context for the value."""\n'
        "    return value\n",
        encoding="utf-8",
    )
    (plugin / ".plugin.yaml").write_text(
        json.dumps(
            {
                "id": "runtime-tool",
                "tools": {"needs_runtime": {"entrypoint": "tools.py:needs_runtime"}},
            }
        )
    )
    (tmp_path / "home/config.yaml").write_text(
        json.dumps(
            {
                "models": {
                    "primary": {
                        "name": "test-model",
                        "base_url": "https://example.invalid/v1",
                        "api_key": "test-secret",
                    }
                },
                "plugins": {"enabled": ["runtime-tool"]},
            }
        )
    )
    runtime = prepare_runtime(LaunchOptions(cwd=tmp_path))
    application = create_app(runtime, model=ScriptedModel(responses=[]))
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8787", timeout=30
        ) as http:
            catalog = await http.get("/api/v1/extensions/plugins")
            assert catalog.status_code == 200, catalog.text
            listed = next(
                item for item in catalog.json()["data"]["plugins"] if item["id"] == "runtime-tool"
            )
            assert listed["tools"] == [
                {
                    "name": "runtime-tool__needs_runtime",
                    "description": "Read session context for the value.",
                    "invocable": False,
                }
            ]
            invoked = await http.post(
                "/api/v1/extensions/plugins/runtime-tool/tools/needs_runtime/invoke",
                json={"arguments": {"value": "x"}},
            )
            assert invoked.status_code == 422, invoked.text
            body = invoked.json()
            assert body["error"]["code"] == "TOOL_REQUIRES_RUNTIME"
            assert "Field required" not in body["error"]["message"]


async def test_builtin_ask_metrics_tools_are_marked_and_rejected_for_invoke(tmp_path, monkeypatch):
    monkeypatch.setenv("ASK_METRICS_DATABASE_PATH", str(tmp_path / "metrics.sqlite"))
    home = tmp_path / "home"
    home.mkdir(parents=True)
    (home / "config.yaml").write_text(
        json.dumps(
            {
                "models": {
                    "primary": {
                        "name": "test-model",
                        "base_url": "https://example.invalid/v1",
                        "api_key": "test-secret",
                    }
                },
                "plugins": {"enabled": ["ask-metrics"]},
            }
        )
    )
    runtime = prepare_runtime(LaunchOptions(cwd=tmp_path))
    application = create_app(runtime, model=ScriptedModel(responses=[]))
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8787", timeout=30
        ) as http:
            catalog = await http.get("/api/v1/extensions/plugins")
            assert catalog.status_code == 200, catalog.text
            plugin = next(
                item for item in catalog.json()["data"]["plugins"] if item["id"] == "ask-metrics"
            )
            tools = {item["name"]: item for item in plugin["tools"]}
            assert "ask-metrics__understand_metrics" in tools
            assert all(item["invocable"] is False for item in tools.values())
            invoked = await http.post(
                "/api/v1/extensions/plugins/ask-metrics/tools/understand_metrics/invoke",
                json={"arguments": {"question": "What is revenue?"}},
            )
            assert invoked.status_code == 422, invoked.text
            body = invoked.json()
            assert body["error"]["code"] == "TOOL_REQUIRES_RUNTIME"
            assert "Field required" not in body["error"]["message"]
