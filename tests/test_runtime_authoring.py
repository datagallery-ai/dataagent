"""Authoring is a read-only HTTP contract owned by Runtime."""

import base64
import json
import os

import httpx
import pytest

from dataagent.server.app import create_runtime_app


@pytest.mark.asyncio
async def test_authoring_validation_and_catalog(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTHORING_TEST_KEY", "not-a-real-secret")
    home = tmp_path / "home"
    app = create_runtime_app(host_home=home)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            catalog = (await client.get("/api/v1/runtime/resources")).json()["data"]
            assert catalog["contract_version"] == 1
            assert "nl2sql" in [p["id"] for p in catalog["plugins"]]
            assert "not-a-real-secret" not in str(catalog)
            before = sorted(str(p.relative_to(home)) for p in home.rglob("*"))
            text = """schema_version: 5
models:
  primary:
    provider: openai
    name: offline
    base_url: http://localhost:9999/v1
    api_key: $env{AUTHORING_TEST_KEY}
dataagent:
  model: primary
"""
            good = (await client.post("/api/v1/runtime/validate", json={"yaml": text})).json()[
                "data"
            ]
            assert good["valid"], good
            manifest = next(p for p in catalog["plugins"] if p["id"] == "nl2sql")["files"][
                ".plugin.yaml"
            ]
            selected = text + "plugins: {enabled: [nl2sql]}\n"
            equivalent = await client.post(
                "/api/v1/runtime/validate",
                json={"yaml": selected, "plugin_manifests": {"nl2sql": manifest + "\n# comment\n"}},
            )
            assert equivalent.json()["data"]["valid"] is True
            for bad in [
                text.replace("schema_version: 5", "schema_version: 4"),
                text + "\nplugins: {config: {}}",
                text + "\nunknown_field: true",
                text.replace("$env{AUTHORING_TEST_KEY}", "$env{MISSING_AUTHORING_KEY}"),
                "a: 1\na: 2",
                "plugins: []",
            ]:
                result = (await client.post("/api/v1/runtime/validate", json={"yaml": bad})).json()[
                    "data"
                ]
                assert result["valid"] is False
                assert "not-a-real-secret" not in str(result)
            changed = (
                await client.post(
                    "/api/v1/runtime/validate",
                    json={"yaml": selected, "plugin_manifests": {"nl2sql": "id: changed"}},
                )
            ).json()["data"]
            assert changed["valid"] is False
            assert (await client.get("/api/v1/agents")).json()["data"]["agents"] == []
            assert sorted(str(p.relative_to(home)) for p in home.rglob("*")) == before


@pytest.mark.asyncio
async def test_user_plugin_catalog_revision_and_invalid_catalog(tmp_path):
    home = tmp_path / "home"
    plugin = home / "plugins" / "authoring-example"
    plugin.mkdir(parents=True)
    manifest = plugin / ".plugin.yaml"
    manifest.write_text("schema_version: 3\nid: authoring-example\n", encoding="utf-8")
    (plugin / "README.md").write_text("User plugin documentation", encoding="utf-8")
    implementation = plugin / "tool.py"
    implementation.write_text(
        "raise RuntimeError('must not import plugin code')\n", encoding="utf-8"
    )
    app = create_runtime_app(host_home=home)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/api/v1/runtime/resources")
            assert response.status_code == 200
            first = response.json()["data"]
            user_plugin = next(p for p in first["plugins"] if p["id"] == "authoring-example")
            assert user_plugin["files"]["README.md"] == "User plugin documentation"
            assert "tool.py" not in user_plugin["files"]
            repeat = (await client.get("/api/v1/runtime/resources")).json()["data"]
            assert repeat["catalog_revision"] == first["catalog_revision"]
            implementation.write_text(
                "raise RuntimeError('changed implementation')\n", encoding="utf-8"
            )
            changed = (await client.get("/api/v1/runtime/resources")).json()["data"]
            assert changed["catalog_revision"] != first["catalog_revision"]
            manifest.write_text("id: mismatched-id\n", encoding="utf-8")
            invalid = await client.get("/api/v1/runtime/resources")
            assert invalid.status_code == 200
            assert invalid.json()["data"]["diagnostics"]
            assert "authoring-example" not in [p["id"] for p in invalid.json()["data"]["plugins"]]
            assert str(home) not in invalid.text


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{}, {"yaml": 42}, {"yaml": "", "unexpected": True}])
async def test_validation_rejects_malformed_request(tmp_path, body):
    app = create_runtime_app(host_home=tmp_path / "home")
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (await client.post("/api/v1/runtime/validate", json=body)).status_code == 422


CONFIG = """models:
  primary: {name: test, base_url: 'http://localhost', api_key: test}
"""


@pytest.mark.asyncio
async def test_original_manifest_and_readme_roundtrip_preserves_types(tmp_path, monkeypatch):
    home = tmp_path / "home"
    root = home / "plugins" / "private-plugin"
    root.mkdir(parents=True)
    monkeypatch.setenv("PRIVATE_AUTHORING_VALUE", "expanded-secret-marker")
    raw = {
        "id": "private-plugin",
        "params": {
            "database": {
                "password": "literal-secret-marker",
                "nested": [{"token": "$env{PRIVATE_AUTHORING_VALUE}"}],
            }
        },
        "hitl": {"enabled": True, "hitl_budget": 4},
    }
    (root / ".plugin.yaml").write_text(json.dumps(raw))
    (root / "README.md").write_text("literal-secret-marker expanded-secret-marker")
    app = create_runtime_app(host_home=home)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/api/v1/runtime/resources")
            plugin = next(
                p for p in response.json()["data"]["plugins"] if p["id"] == "private-plugin"
            )
            manifest = plugin["files"][".plugin.yaml"]
            assert manifest == json.dumps(raw)
            assert plugin["files"]["README.md"] == "literal-secret-marker expanded-secret-marker"
            assert "$env{PRIVATE_AUTHORING_VALUE}" in manifest
            assert "expanded-secret-marker" not in manifest
            for text, valid in [
                (manifest, True),
                ("# comment\n" + json.dumps(dict(reversed(list(raw.items())))), True),
                (manifest.replace("true", "1"), False),
                (manifest.replace("true", "1.0"), False),
                (manifest.replace('"hitl_budget": 4', '"hitl_budget": true'), False),
                (manifest.replace('"hitl_budget": 4', '"hitl_budget": 4.0'), False),
                (json.dumps(raw), True),
            ]:
                result = await client.post(
                    "/api/v1/runtime/validate",
                    json={
                        "yaml": CONFIG + "plugins: {enabled: [private-plugin]}\n",
                        "plugin_manifests": {"private-plugin": text},
                    },
                )
                assert result.json()["data"]["valid"] is valid
                assert "literal-secret-marker" not in result.text
                assert "expanded-secret-marker" not in result.text


@pytest.mark.asyncio
async def test_nl2sql_validation_ignores_unselected_workspace_manifest(tmp_path):
    home = tmp_path / "home"
    root = home / "plugins" / "know-edge-retrieval"
    root.mkdir(parents=True)
    (root / ".plugin.yaml").write_text(
        "id: know-edge-retrieval\nparams: {timeout_seconds: 60}\n", encoding="utf-8"
    )
    selected = CONFIG + "plugins: {enabled: [nl2sql]}\n"
    app = create_runtime_app(host_home=home)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            catalog = (await client.get("/api/v1/runtime/resources")).json()["data"]
            manifests = {p["id"]: p["files"][".plugin.yaml"] for p in catalog["plugins"]}
            manifests["know-edge-retrieval"] = (
                "id: know-edge-retrieval\nparams: {timeout_seconds: 30}\n"
            )
            # A workspace's catalog can also contain a removed or unreadable declaration.
            manifests["removed-plugin"] = "["
            response = await client.post(
                "/api/v1/runtime/validate", json={"yaml": selected, "plugin_manifests": manifests}
            )
            result = response.json()["data"]
            assert result["valid"], result
            assert result["plugins"] == ["nl2sql"]
            assert result["catalog_revision"] == catalog["catalog_revision"]


@pytest.mark.asyncio
async def test_validation_still_checks_transitive_plugin_manifests(tmp_path):
    home = tmp_path / "home"
    manifests = {
        "root-plugin": "id: root-plugin\nrequires: [intermediate-plugin]\n",
        "intermediate-plugin": "id: intermediate-plugin\nrequires: [shared-plugin]\n",
        "shared-plugin": "id: shared-plugin\nparams: {timeout_seconds: 60}\n",
    }
    for name, text in manifests.items():
        root = home / "plugins" / name
        root.mkdir(parents=True)
        (root / ".plugin.yaml").write_text(text, encoding="utf-8")
    selected = CONFIG + "plugins: {enabled: [root-plugin]}\n"
    app = create_runtime_app(host_home=home)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            matching = await client.post(
                "/api/v1/runtime/validate", json={"yaml": selected, "plugin_manifests": manifests}
            )
            result = matching.json()["data"]
            assert result["valid"], result
            assert set(result["plugins"]) == set(manifests)
            manifests["shared-plugin"] = "id: shared-plugin\nparams: {timeout_seconds: 30}\n"
            mismatch = await client.post(
                "/api/v1/runtime/validate", json={"yaml": selected, "plugin_manifests": manifests}
            )
            assert mismatch.json()["data"]["valid"] is False


@pytest.mark.asyncio
async def test_unselected_broken_plugin_does_not_block_validation(tmp_path):
    from test_multi_agent_api import host

    home = tmp_path / "home"
    root = home / "plugins" / "broken"
    root.mkdir(parents=True)
    (root / ".plugin.yaml").write_text("id: broken\nrequires: [missing-dependency]\n")
    async with host(home) as client:
        for enabled, valid in [(False, True), (True, False)]:
            text = CONFIG + ("plugins: {enabled: [broken]}\n" if enabled else "")
            response = await client.post("/api/v1/runtime/validate", json={"yaml": text})
            assert response.json()["data"]["valid"] is valid
            registered = await client.post(
                "/api/v1/agents", content=text, headers={"content-type": "application/yaml"}
            )
            assert registered.status_code == (201 if valid else 422)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["missing-entry", "standard-entry", "missing-prompt", "valid-entry"]
)
async def test_preflight_matches_registration_static_checks(tmp_path, case, monkeypatch):
    from test_multi_agent_api import host

    home = tmp_path / "home"
    root = home / "plugins" / "worker"
    root.mkdir(parents=True)
    (root / ".plugin.yaml").write_text(
        "id: worker\nsubagents: [worker.yaml]\n"
        + ("system_prompt_file: missing.md\n" if case == "missing-prompt" else "")
    )
    if case == "standard-entry":
        child = "name: worker\ndescription: Test\nsystem_prompt_file: prompt.md\n"
        (root / "prompt.md").write_text("Test")
    else:
        child = "kind: compiled\nname: worker\ndescription: Test\nentrypoint: worker.py:build\n"
    (root / "worker.yaml").write_text(child)
    # Registration defers factories; preflight must not even import the module.
    (root / "worker.py").write_text(
        "def build(params, services):\n    raise RuntimeError('must not run')\n"
    )
    entry = "missing" if case == "missing-entry" else "worker"
    text = (
        CONFIG
        + f"agentId: example\nplugins: {{enabled: [worker]}}\ndataagent: {{entry: {entry}}}\n"
    )
    async with host(home) as client:
        before = {p.relative_to(home) for p in home.rglob("*")}
        from dataagent.extensions.loading import PythonLoader

        with monkeypatch.context() as patch:
            patch.setattr(
                PythonLoader,
                "load",
                lambda *a, **kw: pytest.fail("preflight imported plugin Python"),
            )
            result = await client.post("/api/v1/runtime/validate", json={"yaml": text})
        valid = case == "valid-entry"
        assert result.json()["data"]["valid"] is valid, result.text
        assert {p.relative_to(home) for p in home.rglob("*")} == before
        assert (await client.get("/api/v1/agents")).json()["data"]["agents"] == []
        registered = await client.post(
            "/api/v1/agents", content=text, headers={"content-type": "application/yaml"}
        )
        assert registered.status_code == (201 if valid else 422), registered.text


@pytest.mark.asyncio
async def test_plugin_upload_validation_is_read_only(tmp_path):
    files = {
        ".plugin.yaml": "id: upload-demo\nsystem_prompt_file: prompts/main.md\nsubagents: [subagents/helper.yaml]\ntools:\n  echo:\n    entrypoint: tools/echo.py:echo\n",
        "prompts/main.md": "Main prompt",
        "prompts/helper.md": "Helper prompt",
        "subagents/helper.yaml": "name: helper\ndescription: Helper\nsystem_prompt_file: prompts/helper.md\n",
        "tools/echo.py": "raise RuntimeError('must never execute during validation')\n",
        "assets/picture.png": None,
    }
    app = create_runtime_app(host_home=tmp_path)
    async with app.router.lifespan_context(app):
        before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:

            async def validate(package):
                response = await client.post(
                    "/api/v1/runtime/validate-plugin", json={"files": package}
                )
                assert response.status_code == 200, response.text
                return response.json()["data"]

            valid = await validate(files)
            assert valid["valid"], valid
            assert valid["preview"] == {"id": "upload-demo", "tools": 1, "skills": 0}
            stateful = {
                **files,
                ".plugin.yaml": files[".plugin.yaml"]
                + "state:\n  schema: state.py:AnalysisState\n",
                "state.py": "raise RuntimeError('must never import state during validation')\n",
            }
            assert (await validate(stateful))["valid"]
            del stateful["state.py"]
            missing = await validate(stateful)
            assert not missing["valid"]
            assert missing["diagnostics"][0]["message"] == "缺少Plugin State 文件: state.py"
            for bad in (
                {key: value for key, value in files.items() if key != "prompts/helper.md"},
                {**files, ".plugin.yaml": "id: upload-demo\nunknown: true\n"},
                {**files, "tools/echo.py": "def broken(:"},
                {**files, "../escape.py": ""},
                {**files, "nested/.plugin.yaml": "id: other"},
                {**files, ".plugin.yaml": "id: duplicate\nid: duplicate"},
            ):
                result = await validate(bad)
                assert result["valid"] is False, result
        assert sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*")) == before


@pytest.mark.asyncio
async def test_plugin_upload_validation_resolves_state_schema_file(tmp_path):
    files = {
        ".plugin.yaml": "id: state-demo\nstate:\n  schema: state.py:KnowledgeState\n",
        "state.py": (
            "from typing_extensions import TypedDict\n"
            "class KnowledgeState(TypedDict, total=False):\n"
            "    documents: dict\n"
        ),
    }
    app = create_runtime_app(host_home=tmp_path)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:

            async def validate(package):
                response = await client.post(
                    "/api/v1/runtime/validate-plugin", json={"files": package}
                )
                assert response.status_code == 200, response.text
                return response.json()["data"]

            valid = await validate(files)
            assert valid["valid"], valid
            assert valid["preview"] == {"id": "state-demo", "tools": 0, "skills": 0}
            missing = await validate(
                {key: value for key, value in files.items() if key != "state.py"}
            )
            assert missing["valid"] is False
            assert "缺少Plugin State 文件" in missing["diagnostics"][0]["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prompt,params,valid",
    [
        (None, {}, False),
        ("  \n \n", {}, False),
        ("Use ${params.language}.", {}, False),
        ("Use ${params.language}.", {"language": "zh"}, True),
        ("You are a helpful assistant.", {}, True),
    ],
)
async def test_manifest_prompt_preflight_matches_registration(
    tmp_path, monkeypatch, prompt, params, valid
):
    from test_multi_agent_api import host

    from dataagent.extensions.loading import PythonLoader

    home = tmp_path / "home"
    root = home / "plugins" / "demo"
    root.mkdir(parents=True)
    (root / ".plugin.yaml").write_text(
        json.dumps({"id": "demo", "system_prompt_file": "role.md", "params": params})
    )
    if prompt is not None:
        (root / "role.md").write_text(prompt)
    text = CONFIG + "plugins: {enabled: [demo]}\ndataagent: {entry: demo}\n"
    async with host(home) as client:

        def snapshot():
            return {
                str(p.relative_to(home)): p.read_bytes() if p.is_file() else None
                for p in home.rglob("*")
            }

        before = snapshot()
        with monkeypatch.context() as patch:

            def forbidden(*args, **kwargs):
                pytest.fail("preflight loaded plugin Python or constructed a model")

            patch.setattr(PythonLoader, "load", forbidden)
            patch.setattr("dataagent.assembly.context.build_model", forbidden)
            response = await client.post("/api/v1/runtime/validate", json={"yaml": text})
        assert response.status_code == 200
        assert response.json()["data"]["valid"] is valid, response.text
        assert snapshot() == before
        assert (await client.get("/api/v1/agents")).json()["data"]["agents"] == []
        registered = await client.post(
            "/api/v1/agents", content=text, headers={"content-type": "application/yaml"}
        )
        assert registered.status_code == (201 if valid else 422), registered.text


async def test_v5_prevalidation_registration_and_conversation(tmp_path):
    from conftest import ScriptedModel
    from langchain_core.messages import AIMessage
    from test_multi_agent_api import message

    model = ScriptedModel(responses=[AIMessage(content="v5 ready")])
    app = create_runtime_app(host_home=tmp_path / "home", model=model)
    text = """schema_version: 5
models:
  primary: {name: offline, base_url: 'http://unused', api_key: unused}
"""
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            validated = await client.post("/api/v1/runtime/validate", json={"yaml": text})
            assert validated.json()["data"]["valid"] is True
            created = await client.post(
                "/api/v1/agents", content=text, headers={"Content-Type": "application/yaml"}
            )
            assert created.status_code == 201, created.text
            agent_id = created.json()["data"]["agentId"]
            result = await client.post(
                "/api/v1/runs", json=message("joint-v5"), headers={"X-Agent-Id": agent_id}
            )
            assert '"RUN_FINISHED"' in result.text, result.text
            assert "v5 ready" in result.text
            old = text.replace("schema_version: 5", "schema_version: 4")
            rejected = await client.post("/api/v1/runtime/validate", json={"yaml": old})
            assert rejected.json()["data"]["valid"] is False
            rejected = await client.post(
                "/api/v1/agents", content=old, headers={"Content-Type": "application/yaml"}
            )
            assert rejected.status_code == 422
            assert "schema_version 4 is no longer supported" in rejected.text


@pytest.mark.asyncio
async def test_plugin_identity_must_be_literal_before_environment_expansion(tmp_path):
    from test_multi_agent_api import create, host

    home = tmp_path / "home"
    root = home / "plugins/private-id"
    root.mkdir(parents=True)
    (home / ".env").write_text("DEMO_PLUGIN_ID=private-id\nTEST_MODEL_KEY=offline\n")
    raw = "id: $env{DEMO_PLUGIN_ID}\n"
    (root / ".plugin.yaml").write_text(raw)
    async with host(home) as client:
        for name in ("$env{DEMO_PLUGIN_ID}", "prefix-$env{DEMO_PLUGIN_ID}", "$env{UNSET_ID}"):
            response = await client.post(
                "/api/v1/runtime/validate-plugin", json={"files": {".plugin.yaml": f"id: {name}\n"}}
            )
            data = response.json()["data"]
            assert not data["valid"] and "preview" not in data
            assert "ID" in data["diagnostics"][0]["message"]
            assert "private-id" not in response.text
        catalog = (await client.get("/api/v1/runtime/resources")).json()["data"]
        assert "private-id" not in {p["id"] for p in catalog["plugins"]}
        assert (await create(client, plugins={"enabled": ["private-id"]})).status_code == 422
        fixed = "id: private-id\nparams: {label: '$env{DEMO_PLUGIN_ID}'}\n"
        (root / ".plugin.yaml").write_text(fixed)
        upload = await client.post(
            "/api/v1/runtime/validate-plugin", json={"files": {".plugin.yaml": fixed}}
        )
        assert upload.json()["data"]["preview"]["id"] == "private-id"
        assert (await create(client, plugins={"enabled": ["private-id"]})).status_code == 201


@pytest.mark.asyncio
async def test_structural_variables_keep_raw_workspace_declarations(tmp_path):
    from test_multi_agent_api import create, host

    home = tmp_path / "home"
    root = home / "plugins/envdemo"
    root.mkdir(parents=True)
    dep = root.parent / "dep"
    dep.mkdir()
    (dep / ".plugin.yaml").write_text("id: dep\n")
    raw = 'id: envdemo\nrequires: ["$env{DEMO_REQUIRES}"]\n'
    (root / ".plugin.yaml").write_text(raw)
    (home / ".env").write_text("DEMO_REQUIRES=dep\nTEST_MODEL_KEY=offline\n")
    async with host(home) as client:
        assert (await create(client, plugins={"enabled": ["envdemo"]})).status_code == 201
        catalog = (await client.get("/api/v1/runtime/resources")).json()["data"]
        assert (
            next(p for p in catalog["plugins"] if p["id"] == "envdemo")["files"][".plugin.yaml"]
            == raw
        )
        r = await client.post(
            "/api/v1/runtime/validate-plugin", json={"files": {".plugin.yaml": raw}}
        )
        assert r.json()["data"]["valid"]
        for manifests in ({}, {"envdemo": raw}):
            r = await client.post(
                "/api/v1/runtime/validate",
                json={
                    "yaml": CONFIG + "plugins: {enabled: [envdemo]}\n",
                    "plugin_manifests": manifests,
                },
            )
            assert r.json()["data"]["valid"]


@pytest.mark.asyncio
@pytest.mark.skipif(not hasattr(os, "fwalk"), reason="Descriptor-bound plugin browsing")
async def test_plugin_tree_and_file_reads_are_scoped_and_do_not_import(tmp_path):
    home = tmp_path / "home"
    root = home / "plugins" / "demo-files"
    (root / "nested").mkdir(parents=True)
    (root / ".plugin.yaml").write_text("id: demo-files\n", encoding="utf-8")
    (root / "nested" / "tool.py").write_text("raise AssertionError('must not import')\n")
    (root / "nested" / "image.bin").write_bytes(b"\x00\xff")
    (root / ".example").write_text("visible")
    (root / "__pycache__").mkdir()
    (root / "__pycache__" / "tool.pyc").write_bytes(b"cache")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private").write_text("do not follow links")
    (root / "linked-file").symlink_to(outside / "private")
    (root / "linked-directory").symlink_to(outside, target_is_directory=True)
    app = create_runtime_app(host_home=home)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            base = "/api/v1/runtime"
            tree = (await client.get(base + "/plugin-tree")).json()["data"]["plugins"]
            assert any(
                item["source"] == "builtin" and "prompts/routing.md" in item["paths"]
                for item in tree
                if item["id"] == "nl2sql"
            )
            plugin = next(item for item in tree if item["id"] == "demo-files")
            assert plugin == {
                "id": "demo-files",
                "source": "home",
                "paths": [".example", ".plugin.yaml", "nested/image.bin", "nested/tool.py"],
            }
            metadata = await client.get(
                base + "/plugin-tree", params={"plugin_id": plugin["id"], "include_files": False}
            )
            assert metadata.json()["data"]["plugins"] == [{"source": "home", "id": "demo-files"}]
            for path, status in (
                ("nested/tool.py", 200),
                ("nested/image.bin", 200),
                ("../outside/private", 400),
                ("linked-file", 404),
                ("linked-directory/private", 404),
                ("__pycache__/tool.pyc", 400),
            ):
                response = await client.get(
                    base + "/plugin-file", params={"plugin_id": plugin["id"], "path": path}
                )
                assert response.status_code == status
                if path == "nested/image.bin":
                    entry = response.json()["data"]
                    assert entry["encoding"] == "base64"
                    assert base64.b64decode(entry["content"]) == b"\x00\xff"
                if path == "nested/tool.py":
                    assert "must not import" in response.json()["data"]["content"]


@pytest.mark.asyncio
@pytest.mark.skipif(not hasattr(os, "fwalk"), reason="POSIX byte filenames")
async def test_plugin_tree_skips_non_utf8_paths_without_losing_valid_siblings(tmp_path):
    home = tmp_path / "home"
    root = home / "plugins" / "byte-paths"
    root.mkdir(parents=True)
    (root / ".plugin.yaml").write_text("id: byte-paths\n", encoding="utf-8")
    (root / "正常.md").write_text("visible", encoding="utf-8")
    directory = os.fsencode(root) + b"/dir-\xff"
    os.mkdir(directory)
    for filename in (os.fsencode(root) + b"/bad-\xff.txt", directory + b"/nested.txt"):
        with open(filename, "wb") as handle:
            handle.write(b"content")

    app = create_runtime_app(host_home=home)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test/api/v1/runtime/"
        ) as client:
            response = await client.get("plugin-tree")
            assert response.status_code == 200, response.text
            plugins = {item["id"]: item for item in response.json()["data"]["plugins"]}
            assert "nl2sql" in plugins
            assert plugins["byte-paths"]["paths"] == [".plugin.yaml", "正常.md"]
            file = await client.get(
                "plugin-file", params={"plugin_id": "byte-paths", "path": "正常.md"}
            )
            assert file.json()["data"]["content"] == "visible"
            resources = (await client.get("resources")).json()["data"]
            assert "byte-paths" in {item["id"] for item in resources["plugins"]}


@pytest.mark.asyncio
async def test_validation_compares_explicit_roots_and_dependencies_instead_of_home(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    monkeypatch.setenv("DG_RUNTIME_ROOT", str(tmp_path))
    manifests = {
        "echo": "id: echo\nrequires: [echo-dep]\nparams: {version: 1}\n",
        "echo-dep": "id: echo-dep\nparams: {version: 1}\n",
    }
    for name, text in manifests.items():
        for parent, version in ((tmp_path / "builds/release", 1), (home, 2)):
            root = parent / "plugins" / name
            root.mkdir(parents=True)
            (root / ".plugin.yaml").write_text(text.replace("1", str(version)), encoding="utf-8")
    selected = CONFIG + (
        "plugins:\n  enabled: [echo]\n  paths:\n"
        "    - '$env{DG_RUNTIME_ROOT}/builds/release/plugins/echo'\n"
        "    - '$env{DG_RUNTIME_ROOT}/builds/release/plugins/echo-dep'\n"
    )
    app = create_runtime_app(host_home=home)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:

            async def validate(supplied):
                response = await client.post(
                    "/api/v1/runtime/validate",
                    json={"yaml": selected, "plugin_manifests": supplied},
                )
                return response.json()["data"]

            result = await validate(manifests)
            assert result["valid"], result
            assert set(result["plugins"]) == set(manifests)
            for name, text in manifests.items():
                for value in ("2", "true", "1.0"):
                    wrong = await validate({**manifests, name: text.replace("1", value)})
                    assert wrong["valid"] is False
