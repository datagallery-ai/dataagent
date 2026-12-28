"""Exercise the multi-instance host through its public HTTP surface."""

import asyncio
import json
import shlex
import shutil
import sqlite3
import sys
from contextlib import asynccontextmanager, closing
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import yaml
from conftest import ScriptedModel, call
from langchain_core.messages import AIMessage

from dataagent.server.app import create_runtime_app

YAML_HEADERS = {"Content-Type": "application/yaml"}
MODELS = {
    "primary": {
        "name": "offline",
        "base_url": "http://unused",
        "api_key": "$env{TEST_MODEL_KEY}",
    }
}


@asynccontextmanager
async def host(home, *, replies=6, model=None, raise_app_exceptions=True):
    if model is None:
        model = ScriptedModel(responses=[AIMessage(content="ok") for _ in range(replies)])
    app = create_runtime_app(host_home=home, model=model)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=raise_app_exceptions),
            base_url="http://test",
        ) as client:
            yield client


def config(agent, **extra):
    return json.dumps(
        {
            "schema_version": 5,
            "agentId": agent,
            "dataagent": {"entry": "echo"},
            "plugins": {"enabled": ["echo"]},
            "models": MODELS,
            **extra,
        }
    )


async def register(client, agent, **extra):
    return await client.post(
        "/api/v1/agents",
        content=config(agent, **extra),
        headers=YAML_HEADERS,
    )


def automatic_yaml(plugin_id=None, **extra):
    document = {"schema_version": 5, "models": MODELS, **extra}
    if plugin_id is not None:
        document.setdefault("dataagent", {"entry": plugin_id})
        document.setdefault("plugins", {"enabled": [plugin_id]})
    return yaml.safe_dump(document)


async def create(client, plugin_id=None, **extra):
    return await client.post(
        "/api/v1/agents", content=automatic_yaml(plugin_id, **extra), headers=YAML_HEADERS
    )


async def create_native(client, **extra):
    response = await create(client, **extra)
    assert response.status_code == 201, response.text
    return response.json()["data"]["agentId"]


def archived_detail(live_detail):
    return {
        **{
            field: value
            for field, value in live_detail.items()
            if field not in {"model", "contextWindow", "contextUsage"}
        },
        "pendingInteractions": [],
        "notice": "实例已删除，会话仅供查看",
        "agentDeleted": True,
        "editableMessageId": None,
    }


def message(thread, text="hello", run=None):
    return {
        "threadId": thread,
        "runId": run or str(uuid4()),
        "tools": [],
        "context": [],
        "forwardedProps": {},
        "messages": [{"id": str(uuid4()), "role": "user", "content": text}],
    }


@pytest.fixture(autouse=True)
def model_credentials(monkeypatch):
    monkeypatch.setenv("TEST_MODEL_KEY", "secret-for-testing")


@pytest.fixture(autouse=True)
def echo_plugin(tmp_path):
    root = tmp_path / "home/plugins/echo"
    root.mkdir(parents=True)
    (root / ".plugin.yaml").write_text("id: echo\nsubagents: [echo.yaml]\n")
    (root / "echo.yaml").write_text(
        "kind: compiled\nname: echo\ndescription: Echo the last message.\n"
        "entrypoint: echo.py:build\n"
    )
    (root / "echo.py").write_text(
        "from langchain_core.messages import AIMessage\n"
        "from langgraph.graph import END, START, MessagesState, StateGraph\n\n"
        "def build(params, services):\n"
        "    def reply(state):\n"
        "        text = state['messages'][-1].content\n"
        "        return {'messages': [AIMessage(content='plugin echo: ' + text)]}\n"
        "    graph = StateGraph(MessagesState)\n"
        "    graph.add_node('reply', reply)\n"
        "    graph.add_edge(START, 'reply')\n"
        "    graph.add_edge('reply', END)\n"
        "    return graph.compile()\n"
    )


async def test_runtime_initializes_home_extension_directories(tmp_path):
    home = tmp_path / "fresh-home"
    directories = (home / "skills", home / "plugins")
    async with host(home):
        assert not (home / "config.yaml").exists()
        assert not (home / "hooks").exists()
        for directory in directories:
            assert directory.is_dir()
            (directory / "keep.txt").write_text("existing")

    async with host(home):
        for directory in directories:
            assert (directory / "keep.txt").read_text() == "existing"


async def test_empty_host_and_atomic_registration(tmp_path):
    root = tmp_path / "home/plugins/echo"
    (root / ".plugin.yaml").write_text("id: echo\nsubagents: [echo.yaml, standard.yaml]\n")
    (root / "standard.yaml").write_text(
        "kind: standard\nname: helper\ndescription: Standard assistant.\nsystem_prompt_file: helper.md\n"
    )
    (root / "helper.md").write_text("Assist the user.")
    async with host(tmp_path / "home") as client:
        assert (await client.get("/api/v1/runtime/ready")).json()["data"] == {"status": "ready"}
        assert (await client.head("/api/v1/runtime/ready")).status_code == 200
        assert (await client.get("/ready")).status_code == 422
        assert (await client.get("/ready", headers={"X-Agent-Id": "worker"})).status_code == 404
        assert (await client.get("/api/v1/agents")).json()["data"]["agents"] == []
        assert (await client.post("/api/v1/runs", json=message("new"))).status_code == 422
        assert (await register(client, "dataagent")).status_code == 409
        for declaration in (
            {},
            {"entry": "absent"},
            {"entry": "helper"},
            {"entry": "echo", "role": {"system_prompt": "Root", "tools": []}},
        ):
            rejected = await register(client, "worker", dataagent=declaration)
            assert rejected.status_code == 422, rejected.text
        invalid = await register(client, "worker", plugins={"enabled": ["missing-plugin"]})
        assert invalid.status_code == 422
        results = await asyncio.gather(register(client, "worker"), register(client, "worker"))
        assert sorted(r.status_code for r in results) == [200, 201]
        assert (
            await register(client, "worker", server={"run_timeout_seconds": 90})
        ).status_code == 409
        agents = (await client.get("/api/v1/agents")).json()["data"]["agents"]
        assert agents == [{"agentId": "worker", "pluginId": None, "revision": 1, "status": "ready"}]
        assert (await client.get("/api/v1/agents/worker")).json()["data"] == agents[0]
        assert "secret-for-testing" not in str(agents)


@pytest.fixture
def plugin_instance_home(tmp_path):
    home = tmp_path / "home"
    root = home / "plugins/report"
    for folder in ("prompts", "skills/write-report", "tools"):
        (root / folder).mkdir(parents=True)
    (root / ".plugin.yaml").write_text(
        "schema_version: 3\nid: report\nsystem_prompt_file: prompts/agent.md\n"
        "skills: [skills]\n"
        "tools:\n  validate: {entrypoint: tools/check.py:validate}\n"
    )
    (root / "prompts/agent.md").write_text("Write and validate a YAML report.")
    (root / "skills/write-report/SKILL.md").write_text(
        "---\nname: write-report\ndescription: Write a report.\n---\nInclude a title.\n"
    )
    (root / "tools/check.py").write_text(
        "from pathlib import Path\n"
        "import yaml\n\n"
        "def validate(yaml_path: str) -> dict:\n"
        '    """Check that the report has a title."""\n'
        '    return {"ok": "title" in yaml.safe_load(Path(yaml_path).read_text())}\n'
    )
    return home


async def test_runtime_builds_manifest_agents_with_only_the_owners_resources(tmp_path):
    from test_api import sse, terminal

    home = tmp_path / "home"
    dependency = home / "plugins/echo"
    (dependency / "echo.yaml").write_text(
        (dependency / "echo.yaml").read_text().replace("name: echo", "name: local-role")
    )
    (dependency / ".plugin.yaml").write_text(
        "id: echo\nsubagents: [echo.yaml]\nsystem_prompt_file: dep.md\n"
        "tools: {dep_tool: {entrypoint: nonexistent.py:tool}}\n"
    )
    (dependency / "dep.md").write_text("Dependency's role.")
    root = home / "plugins/local-role"
    root.mkdir(parents=True)
    (root / ".plugin.yaml").write_text(
        "id: local-role\nrequires: [echo]\nsystem_prompt_file: role.md\nparams: {language: English}\n"
        "tools: {private: {entrypoint: private.py:run, scope: subagents}}\n"
    )
    (root / "private.py").write_text(
        'def run() -> str:\n    """Child-only."""\n    return "private"\n'
    )
    (root / "role.md").write_text("You are the independent local-role agent.")
    model = ScriptedModel(responses=[AIMessage(content="finished"), AIMessage(content="refreshed")])
    async with host(home, model=model) as client:
        configuration = await client.post(
            "/api/v1/runtime/resolve-models",
            json={
                "yaml": yaml.safe_dump(
                    {
                        "dataagent": {"entry": "local-role"},
                        "models": MODELS,
                        "plugins": {"enabled": ["local-role"]},
                    }
                )
            },
        )
        assert configuration.status_code == 200, configuration.text
        assert configuration.json()["data"]["compiledEntry"] is None
        assert configuration.json()["data"]["modelSelectable"] is True
        r = await create(
            client,
            "local-role",
            plugins={"enabled": ["local-role"]},
        )
        assert r.status_code == 201, r.text
        agent_id = r.json()["data"]["agentId"]
        headers = {"X-Agent-Id": agent_id}
        assert (await client.get("/ready", headers=headers)).status_code == 200
        assert not model.requests
        run = await client.post(
            "/api/v1/runs",
            json={
                **message("local"),
                "modelAlias": "primary",
                "extensionSelection": {"skills": []},
            },
            headers=headers,
        )
        assert terminal(sse(run)) == ["RUN_FINISHED"], run.text
        prompt = str(model.requests[0][0].content)
        assert "independent local-role agent" in prompt
        assert "Dependency's role." not in prompt
        assert "You are DataAgent, an assistant for data tasks." not in prompt
        assert "local-role__private" not in model.tool_schemas[0]
        assert "echo__dep_tool" not in model.tool_schemas[0]
        (root / "role.md").write_text(
            "You are the updated local-role agent. Use ${params.language}."
        )
        resumed = await client.post("/api/v1/runs", json=message("local"), headers=headers)
        assert terminal(sse(resumed)) == ["RUN_FINISHED"], resumed.text
        updated = model.requests[-1][0].text
        assert "You are the updated local-role agent. Use English." in updated
        assert "may go outside the session output directory" not in updated


async def test_yaml_prefers_compiled_entry_in_a_plugin_with_a_role(tmp_path):
    home = tmp_path / "home"
    root = home / "plugins/echo"
    (root / ".plugin.yaml").write_text(
        "id: echo\nsubagents: [echo.yaml]\nsystem_prompt_file: role.md\n"
    )
    (root / "role.md").write_text("Fallback role with ${params.unconfigured}.")
    async with host(home, replies=0) as client:
        r = await create(client, "echo")
        assert r.status_code == 201, r.text
        headers = {"X-Agent-Id": r.json()["data"]["agentId"]}
        run = await client.post("/api/v1/runs", json=message("priority", "first"), headers=headers)
        assert '"RUN_FINISHED"' in run.text and "plugin echo: first" in run.text


async def test_create_instances_from_one_plugin_and_run_in_each(plugin_instance_home):
    from test_api import sse, terminal

    home = plugin_instance_home
    package = home / "plugins/report"
    assert not (package / "agent.py").exists() and not (package / "subagents").exists()
    model = ScriptedModel(responses=[])
    async with host(home, model=model) as client:
        assert (await client.get("/api/v1/runtime/ready")).status_code == 200
        results = await asyncio.gather(*(create(client, "report") for _ in range(2)))
        assert [r.status_code for r in results] == [201, 201]
        first, second = [r.json()["data"] for r in results]
        ids = [first["agentId"], second["agentId"]]
        assert len(set(ids)) == 2 and "report" not in ids
        assert not model.requests
        for i, info in enumerate((first, second)):
            agent_id = info["agentId"]
            thread = f"report-{i}"
            headers = {"X-Agent-Id": agent_id}
            product = home / f"instances/{agent_id}/outputs/default/{thread}/report.yaml"
            draft = f"draft: Report {i}\n"
            skill = package / "skills/write-report/SKILL.md"
            validator = "report__validate"
            model.responses.extend(
                [
                    call("read_file", {"file_path": str(skill)}),
                    call("write_file", {"file_path": str(product), "content": draft}),
                    call(validator, {"yaml_path": str(product)}),
                    call(
                        "edit_file",
                        {
                            "file_path": str(product),
                            "old_string": "draft:",
                            "new_string": "title:",
                        },
                    ),
                    call(validator, {"yaml_path": str(product)}),
                    AIMessage(content="finished"),
                ]
            )
            assert info["pluginId"] == "report" and info["status"] == "ready"
            assert (await client.get(f"/api/v1/agents/{agent_id}")).json()["data"] == info
            assert (await register(client, agent_id)).status_code == 409
            run = await client.post("/api/v1/runs", json=message(thread), headers=headers)
            assert terminal(sse(run)) == ["RUN_FINISHED"], run.text
            valid = draft.replace("draft:", "title:")
            assert product.read_text() == valid
            url = f"/api/v1/sessions/{thread}/outputs/preview?path={product.name}"
            assert (await client.get(url, headers=headers)).json()["data"]["content"] == valid
            other = {"X-Agent-Id": ids[1 - i]}
            assert (await client.get(url, headers=other)).status_code == 404
            assert (home / f"instances/{agent_id}/runtime/checkpoints.sqlite").is_file()
            messages = model.requests[-1]
            checks = [
                json.loads(m.content) for m in messages if getattr(m, "name", None) == validator
            ]
            assert [check["ok"] for check in checks] == [False, True]
        first_prompt = str(model.requests[0][0].content)
        assert "Write and validate a YAML report." in first_prompt
        assert str(skill) in first_prompt
        assert "You are DataAgent, an assistant for data tasks." not in first_prompt
        assert (await client.get("/api/v1/agents")).json()["data"]["agents"] == sorted(
            (first, second), key=lambda instance: instance["agentId"]
        )


@pytest.mark.parametrize("invalid", ["file", "input-workspace", "private-home"])
async def test_registration_rejects_invalid_delivery_directory(
    plugin_instance_home, tmp_path, invalid
):
    home = plugin_instance_home
    plugin = home / "plugins" / "report"
    (plugin / "prompts/agent.md").write_text("Save the report to ${params.delivery_dir}.")
    manifest = plugin / ".plugin.yaml"
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    ordinary_file = tmp_path / "not-a-directory"
    ordinary_file.write_text("This is a file.")
    destination = {
        "file": ordinary_file,
        "input-workspace": input_dir / "delivery",
        "private-home": plugin / "delivery",
    }[invalid]
    declaration = yaml.safe_load(manifest.read_text())
    declaration["params"] = {"delivery_dir": str(destination)}
    manifest.write_text(yaml.safe_dump(declaration))

    async with host(home) as client:
        result = await create(
            client,
            "report",
            dataagent={
                "entry": "report",
                "input_workspaces": [{"name": "input", "path": str(input_dir)}],
            },
        )
        assert result.status_code == 422, result.text
        assert "delivery_dir" in result.json()["error"]["message"]
        assert (await client.get("/api/v1/agents")).json()["data"]["agents"] == []
        assert not list((home / "instances").glob("*"))


async def test_manifest_prompt_parameters_keep_instance_deliveries_separate(
    plugin_instance_home, monkeypatch
):
    from test_api import sse, terminal

    home = plugin_instance_home
    plugin = "report"
    package = home / "plugins" / plugin
    role = package / "prompts/agent.md"
    role.write_text(
        role.read_text() + "\nCopy the validated YAML to the configured destination.\n"
        "Delivery destination: ${params.delivery_dir}\n"
        "${params.label} / ${params.retries} / ${params.validate}\n"
        "Keep ${OTHER}, {literal}, ${params.nested.path} and $env{OTHER} as written.\n"
    )
    manifest = package / ".plugin.yaml"
    manifest.write_text(
        manifest.read_text() + "\nparams:\n"
        "  delivery_dir: default-delivery\n"
        "  label: 'Store ${params.literal}'\n"
        "  retries: 2.5\n"
        "  validate: true\n"
        "  unused_api_key: ignored-credential\n"
    )
    destinations = [home.parent / "delivery one", home.parent / "delivery two"]
    for destination in destinations:
        destination.mkdir()

    # Two immutable build packages may carry the same plugin ID with distinct params.
    build_root = home.parent / "build-root"
    monkeypatch.setenv("DG_RUNTIME_ROOT", str(build_root))
    paths = []
    for i, destination in enumerate(destinations):
        target = build_root / "builds" / f"build-{i}" / "plugins" / plugin
        shutil.copytree(package, target)
        copied = yaml.safe_load(manifest.read_text())
        copied["params"]["delivery_dir"] = str(destination)
        (target / ".plugin.yaml").write_text(yaml.safe_dump(copied))
        paths.append(f"$env{{DG_RUNTIME_ROOT}}/builds/build-{i}/plugins/{plugin}")
    shutil.rmtree(package)  # Each selected ID must resolve to exactly one package.
    model = ScriptedModel(responses=[])
    async with host(home, model=model) as client:
        instances = await asyncio.gather(
            *(
                create(client, plugin, plugins={"enabled": [plugin], "paths": [path]})
                for path in paths
            )
        )
        assert [instance.status_code for instance in instances] == [201, 201]
        assert not model.requests
        ids = [instance.json()["data"]["agentId"] for instance in instances]
        assert len(set(ids)) == 2
        for i, agent_id in enumerate(ids):
            headers = {"X-Agent-Id": agent_id}
            thread = f"delivery-{i}"
            instance_dir = home / "instances" / agent_id
            saved = yaml.safe_load((instance_dir / "config.yaml").read_text())
            assert saved["plugins"] == {"enabled": [plugin], "paths": [paths[i]]}
            model.responses.append(AIMessage(content="Ready to convert."))
            first_run = await client.post("/api/v1/runs", json=message(thread), headers=headers)
            assert terminal(sse(first_run)) == ["RUN_FINISHED"], first_run.text

            prompt = model.requests[-1][0].text
            line = next(
                line for line in prompt.splitlines() if line.startswith("Delivery destination: ")
            )
            destination = Path(line.removeprefix("Delivery destination: "))
            assert destination == destinations[i]
            assert str(destinations[1 - i]) not in prompt
            assert "Store ${params.literal} / 2.5 / true" in prompt
            assert "${OTHER}, {literal}, ${params.nested.path} and $env{OTHER}" in prompt
            assert "ignored-credential" not in prompt
            assert "may go outside the session output directory" in prompt

            original = instance_dir / f"outputs/default/{thread}/report.yaml"
            copy = destination / original.name
            command = (
                f'copy /Y "{original}" "{copy}"'
                if sys.platform == "win32"
                else shlex.join(["cp", str(original), str(copy)])
            )
            content = f"title: Report {i}\n"
            validator = f"{plugin}__validate"
            model.responses.extend(
                [
                    call("write_file", {"file_path": str(original), "content": content}),
                    call(validator, {"yaml_path": str(original)}),
                    call("execute", {"command": command}),
                    AIMessage(content="Delivered."),
                ]
            )
            run = await client.post("/api/v1/runs", json=message(thread), headers=headers)
            assert terminal(sse(run)) == ["RUN_FINISHED"], run.text
            checks = [
                json.loads(m.content)
                for m in model.requests[-1]
                if getattr(m, "name", None) == validator
            ]
            assert len(checks) == 1 and checks[0]["ok"]
            assert original.read_text() == copy.read_text() == content
            preview = f"/api/v1/sessions/{thread}/outputs/preview?path={original.name}"
            assert (await client.get(preview, headers=headers)).json()["data"]["content"] == content
            assert (
                await client.get(preview, headers={"X-Agent-Id": ids[1 - i]})
            ).status_code == 404

    assert (destinations[0] / "report.yaml").read_text() != (
        destinations[1] / "report.yaml"
    ).read_text()


@pytest.mark.parametrize(
    "key, params, error",
    [
        ("delivery_dir", {}, "Missing plugin prompt parameter"),
        ("delivery_dir", {"delivery_dir": None}, "must be a string, number or boolean"),
        (
            "delivery_dir",
            {"delivery_dir": ["private-value"]},
            "must be a string, number or boolean",
        ),
        (
            "delivery_dir",
            {"delivery_dir": {"a": "private-value"}},
            "must be a string, number or boolean",
        ),
        ("service_token", {"service_token": "private-value"}, "is sensitive"),
        ("delivery_dir", {"delivery_dir": "$env{TEST_MODEL_KEY}"}, "contains a credential"),
        (
            "delivery_dir",
            {"delivery_dir": "https://private-value@example.invalid/path"},
            "contains a credential",
        ),
    ],
)
async def test_manifest_prompt_parameters_are_validated_at_instance_creation(
    plugin_instance_home, key, params, error
):
    home = plugin_instance_home
    plugin = "report"
    role = home / "plugins" / plugin / "prompts/agent.md"
    role.write_text(f"Delivery destination: ${{params.{key}}}")
    manifest = home / "plugins" / plugin / ".plugin.yaml"
    spec = yaml.safe_load(manifest.read_text())
    spec.update(params=params, requires=["echo"])
    manifest.write_text(yaml.safe_dump(spec))
    other = home / "plugins/echo/.plugin.yaml"
    other_spec = yaml.safe_load(other.read_text())
    other_spec["params"] = {key: "different-plugin"}
    other.write_text(yaml.safe_dump(other_spec))
    async with host(home, replies=0) as client:
        response = await create(client, plugin)
        assert response.status_code == 422, response.text
        assert error in response.text
        assert "private-value" not in response.text and "secret-for-testing" not in response.text
        assert (await client.get("/api/v1/agents")).json()["data"] == {"agents": []}
        assert not list((home / "instances").glob("agent-*"))


async def test_plugin_creation_rejects_invalid_requests_without_publishing(plugin_instance_home):
    home = plugin_instance_home
    # An otherwise valid Home config cannot fill missing instance fields.
    saved = automatic_yaml("echo", server={"port": 8790})
    (home / "config.yaml").write_text(saved)
    async with host(home) as client:
        rejected = await client.post("/api/v1/agents", json={"pluginId": "report"})
        assert rejected.status_code == 415
        assert (await client.post("/api/v1/agents", content=automatic_yaml())).status_code == 415
        for payload in (
            "plugins: {enabled: [report]}",
            automatic_yaml("../escape"),
            automatic_yaml("unknown"),
            automatic_yaml("report", agentId=None),
            automatic_yaml("report", plugins={"enabled": []}),
            automatic_yaml(server={"host": "invalid host"}),
            automatic_yaml(server={"port": 0}),
        ):
            result = await client.post("/api/v1/agents", content=payload, headers=YAML_HEADERS)
            assert result.status_code == 422, result.text
        root = home / "plugins/report"
        (root / "tools/check.py").unlink()
        result = await create(client, "report")
        assert result.status_code == 422, result.text
        assert (await client.get("/api/v1/agents")).json()["data"] == {"agents": []}
        assert (home / "config.yaml").read_text() == saved


@pytest.mark.parametrize(
    "problem",
    [
        "no-entry",
        "standard",
        "duplicate",
        "broken-entry",
        "dependency-only",
        "missing-role",
        "empty-role",
        "escaped-role",
        "missing-skill",
        "missing-export",
    ],
)
async def test_yaml_rejects_invalid_plugin_entries(plugin_instance_home, problem):
    home = plugin_instance_home
    root = home / "plugins/report"
    manifest = root / ".plugin.yaml"
    compiled = "kind: compiled\nname: report\ndescription: Test\nentrypoint: agent.py:build\n"
    if problem in {"no-entry", "dependency-only"}:
        manifest.write_text("id: report\n")
        if problem == "dependency-only":
            dependency = home / "plugins/echo"
            (dependency / "echo.yaml").write_text(compiled)
            (dependency / ".plugin.yaml").write_text(
                "id: echo\nsubagents: [echo.yaml]\nsystem_prompt_file: dep.md\n"
            )
            (dependency / "dep.md").write_text("A dependency cannot supply the role.")
            manifest.write_text("id: report\nrequires: [echo]\n")
    elif problem in {"standard", "duplicate", "broken-entry"}:
        original = manifest.read_text()
        manifest.write_text(original + "subagents: [entry.yaml]\n")
        if problem == "standard":
            (root / "entry.yaml").write_text(
                "kind: standard\nname: report\ndescription: Test\n"
                "system_prompt_file: prompts/agent.md\n"
            )
        else:
            (root / "entry.yaml").write_text(compiled)
            if problem == "duplicate":
                manifest.write_text(original + "subagents: [entry.yaml, duplicate.yaml]\n")
                (root / "duplicate.yaml").write_text(compiled)
    elif problem == "missing-role":
        (root / "prompts/agent.md").unlink()
    elif problem == "empty-role":
        (root / "prompts/agent.md").write_text("  \n")
    elif problem == "escaped-role":
        (home / "outside.md").write_text("Outside the plugin.")
        manifest.write_text(manifest.read_text().replace("prompts/agent.md", "../../outside.md"))
    elif problem == "missing-skill":
        (root / "skills/write-report/SKILL.md").unlink()
    else:
        manifest.write_text(manifest.read_text().replace("check.py:validate", "check.py:absent"))
    async with host(home) as client:
        response = await create(client, "report")
        assert response.status_code == 422, response.text
        assert (await client.get("/api/v1/agents")).json()["data"] == {"agents": []}


async def test_compiled_factory_failure_occurs_on_first_run(tmp_path):
    home = tmp_path / "home"
    (home / "plugins/echo/echo.py").write_text(
        "def build(params, services):\n    raise FileNotFoundError('missing factory resource')\n"
    )
    async with host(home, raise_app_exceptions=False) as client:
        reply = await create(client, "echo")
        second = await create(client, "echo")
        assert reply.status_code == second.status_code == 201
        agent_id = reply.json()["data"]["agentId"]
        result = await client.post(
            "/api/v1/runs", json=message("broken"), headers={"X-Agent-Id": agent_id}
        )
        assert result.status_code == 500, result.text
        other = {"X-Agent-Id": second.json()["data"]["agentId"]}
        assert (await client.get("/api/v1/sessions/broken", headers=other)).status_code == 404
        assert (
            await client.post("/api/v1/runs", json=message("broken"), headers=other)
        ).status_code == 409


async def test_plugin_id_column_added_to_existing_registry(plugin_instance_home):
    home = plugin_instance_home
    path = home / "runtime/multi-agent/sessions.sqlite"
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE agent_instances (agent_id TEXT PRIMARY KEY, digest TEXT)")
        db.execute("INSERT INTO agent_instances VALUES ('previous', 'digest')")

    async with host(home) as client:
        data = (await client.get("/api/v1/agents/previous")).json()["data"]
        assert data == {
            "agentId": "previous",
            "pluginId": None,
            "revision": 1,
            "status": "unloaded",
        }


async def test_durable_thread_routing_outputs_and_reload(tmp_path):
    home = tmp_path / "home"
    worker = {"X-Agent-Id": "worker"}
    async with host(home) as client:
        native_id = await create_native(client)
        native = {"X-Agent-Id": native_id}
        assert (await register(client, "worker")).status_code == 201
        for agent, thread in (("worker", "owned"), (native_id, "native-chat")):
            headers = {"X-Agent-Id": agent}
            detail_url = f"/api/v1/sessions/{thread}"
            response = await client.post(
                "/api/v1/runs", json=message(thread, f"by {agent}"), headers=headers
            )
            assert '"RUN_FINISHED"' in response.text, response.text
            assert (await client.get(detail_url)).status_code == 422
            detail = (await client.get(detail_url, headers=headers)).json()["data"]
            assert detail["agentId"] == agent
            if agent == "worker":
                assert "plugin echo: by worker" in str(detail["messages"])
            traces = (
                home / "instances" / agent / "runtime/users/default/sessions" / thread / "traces"
            )
            assert list(traces.glob("*.json"))
            outputs = home / "instances" / agent / "outputs/default" / thread
            (outputs / "report.txt").write_text(agent)
            preview = await client.get(
                f"{detail_url}/outputs/preview?path=report.txt", headers=headers
            )
            assert preview.json()["data"]["content"] == agent
        assert (
            await client.post("/api/v1/runs", json=message("owned"), headers=native)
        ).status_code == 409
        for suffix in ("", "/outputs", "/outputs/preview?path=report.txt"):
            assert (
                await client.get(f"/api/v1/sessions/owned{suffix}", headers=native)
            ).status_code == 404
        sessions = (await client.get("/api/v1/sessions", headers=native)).json()["data"]["sessions"]
        assert [session["threadId"] for session in sessions] == ["native-chat"]
        assert (await client.post("/api/v1/runs", json=message("owned"))).status_code == 422
        resumed = await client.post(
            "/api/v1/runs", json=message("owned", "second message"), headers=worker
        )
        assert '"RUN_FINISHED"' in resumed.text
        filtered = await client.get("/api/v1/sessions", headers=worker)
        assert [x["threadId"] for x in filtered.json()["data"]["sessions"]] == ["owned"]
    async with host(home) as client:
        assert (await client.get("/api/v1/runtime/ready")).status_code == 200
        info = await client.get("/api/v1/agents/worker")
        assert info.json()["data"]["status"] == "unloaded"
        for method in ("GET", "HEAD"):
            assert (await client.request(method, "/ready", headers=worker)).status_code == 503
        conversation = (await client.get("/healthz", headers=worker)).json()["data"]["conversation"]
        assert conversation["ready"] is False and conversation["instanceId"]
        assert (await client.get("/api/v1/sessions", headers=worker)).json()["data"]["sessions"][0][
            "threadId"
        ] == "owned"
        for suffix in ("", "/outputs", "/outputs/preview?path=report.txt"):
            assert (
                await client.get(f"/api/v1/sessions/owned{suffix}", headers=worker)
            ).status_code == 409
        assert (
            await client.post("/api/v1/runs", json=message("owned"), headers=worker)
        ).status_code == 409
        assert (await register(client, "worker")).status_code == 200
        detail = (await client.get("/api/v1/sessions/owned", headers=worker)).json()["data"]
        assert detail["agentId"] == "worker" and "second message" in str(detail["messages"])
        assert (await client.get("/api/v1/sessions/native-chat", headers=native)).status_code == 409
        restored = await create(client, agentId=native_id)
        assert restored.status_code == 200, restored.text
        assert restored.json()["data"]["agentId"] == native_id
        resumed = await client.post(
            "/api/v1/runs", json=message("native-chat", "continue"), headers=native
        )
        assert '"RUN_FINISHED"' in resumed.text, resumed.text
        url = "/api/v1/sessions/native-chat"
        detail = (await client.get(url, headers=native)).json()["data"]
        assert detail["agentId"] == native_id
        assert f"by {native_id}" in str(detail["messages"]) and "continue" in str(
            detail["messages"]
        )
        preview = await client.get(f"{url}/outputs/preview?path=report.txt", headers=native)
        assert preview.json()["data"]["content"] == native_id


@pytest.mark.parametrize("plugin", ["report", "echo"])
@pytest.mark.parametrize("legacy", [False, True])
async def test_replay_automatic_plugin_preserves_entry_and_identity(
    plugin_instance_home, plugin, legacy
):
    home = plugin_instance_home
    async with host(home) as client:
        created = await create(client, plugin)
        assert created.status_code == 201, created.text
        info = created.json()["data"]
    agent = info["agentId"]
    path = home / "instances" / agent / "config.yaml"
    original = path.read_text()
    database = home / "runtime/multi-agent/sessions.sqlite"
    if legacy:
        with closing(sqlite3.connect(database)) as db, db:
            db.execute(
                "UPDATE agent_instances SET digest=NULL, entry_kind=NULL WHERE agent_id=?",
                (agent,),
            )

    async with host(home) as client:
        changed = await create(client, plugin, agentId=agent, server={"run_timeout_seconds": 90})
        assert changed.status_code == 409
        assert (await client.get(f"/api/v1/agents/{agent}")).json()["data"]["status"] == "unloaded"
        replay = f"# Restore the assigned ID\nagentId: {agent}\n{original}"
        responses = await asyncio.gather(
            *(client.post("/api/v1/agents", content=replay, headers=YAML_HEADERS) for _ in range(2))
        )
        for response in responses:
            assert response.status_code == 200, response.text
            assert response.json()["data"] == info
        assert (await client.get("/api/v1/agents")).json()["data"]["agents"] == [info]
        run = await client.post(
            "/api/v1/runs", json=message("restored"), headers={"X-Agent-Id": agent}
        )
        assert '"RUN_FINISHED"' in run.text, run.text
        assert path.read_text() == original
        changed = await create(client, plugin, agentId=agent, server={"run_timeout_seconds": 90})
        assert changed.status_code == 409

    with closing(sqlite3.connect(database)) as db:
        kind = db.execute(
            "SELECT entry_kind FROM agent_instances WHERE agent_id=?", (agent,)
        ).fetchone()
        assert kind == (("manifest" if plugin == "report" else "compiled"),)

    async with host(home, replies=0) as client:
        loaded = await client.post(f"/api/v1/agents/{agent}/load")
        assert loaded.status_code == 200, loaded.text
        assert loaded.json()["data"] == info
        assert (await client.delete(f"/api/v1/agents/{agent}")).status_code == 204
        assert (await create(client, plugin, agentId=agent)).status_code == 409


@pytest.mark.parametrize(("literal", "verify"), [('"true"', True), ("$env{TEST_VERIFY}", False)])
@pytest.mark.parametrize("restore", ["load", "replay"])
async def test_restore_legacy_tls_retains_session_and_tls_policy(
    tmp_path, monkeypatch, literal, verify, restore
):
    from test_api import sse, terminal

    from dataagent.bootstrap.instance_config import parse_instance_config
    from dataagent.semantic_client import SemanticServiceClient

    home = tmp_path / "home"
    value = "true" if verify else "false"
    monkeypatch.setenv("TEST_VERIFY", value)
    config = automatic_yaml(
        semantic={"base_url": "https://semantic.invalid", "tls": {"verify_server": verify}}
    )
    legacy = config.replace(f"verify_server: {value}", f"verify_server: {literal}")
    observed = []
    from_settings = SemanticServiceClient.from_settings

    def record_tls(settings):
        observed.append(settings.tls.verify_server)
        return from_settings(settings)

    monkeypatch.setattr(SemanticServiceClient, "from_settings", staticmethod(record_tls))
    async with host(home) as client:
        rejected = await client.post("/api/v1/agents", content=legacy, headers=YAML_HEADERS)
        assert rejected.status_code == 422, rejected.text
        created = await client.post("/api/v1/agents", content=config, headers=YAML_HEADERS)
        assert created.status_code == 201, created.text
        agent = created.json()["data"]["agentId"]
        headers = {"X-Agent-Id": agent}
        first = await client.post(
            "/api/v1/runs", json=message("tls", "before upgrade"), headers=headers
        )
        assert terminal(sse(first)) == ["RUN_FINISHED"]

    # Reproduce the original YAML and digest a pre-upgrade registration persisted.
    original = home / "instances" / agent / "config.yaml"
    original.write_text(legacy, encoding="utf-8")
    database = home / "runtime/multi-agent/sessions.sqlite"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            "UPDATE agent_instances SET digest=? WHERE agent_id=?",
            (
                parse_instance_config(legacy).digest,
                agent,
            ),
        )

    async with host(home) as client:
        changed = await client.post(
            "/api/v1/agents", content=f"agentId: {agent}\n{config}", headers=YAML_HEADERS
        )
        assert changed.status_code == 409
        if restore == "load":
            response = await client.post(f"/api/v1/agents/{agent}/load")
        else:
            response = await client.post(
                "/api/v1/agents", content=f"agentId: {agent}\n{legacy}", headers=YAML_HEADERS
            )
        assert response.status_code == 200, response.text
        assert response.json()["data"]["agentId"] == agent
        second = await client.post(
            "/api/v1/runs", json=message("tls", "after upgrade"), headers=headers
        )
        assert terminal(sse(second)) == ["RUN_FINISHED"]
        detail = await client.get("/api/v1/sessions/tls", headers=headers)
        history = str(detail.json()["data"]["messages"])
        assert "before upgrade" in history and "after upgrade" in history
    assert observed == [verify, verify]
    assert original.read_text() == legacy


@pytest.mark.parametrize("original_kind", ["compiled", "manifest"])
async def test_restore_rejects_plugin_entry_kind_changes(tmp_path, original_kind):
    from test_api import sse, terminal

    home = tmp_path / "home"
    plugin = home / "plugins" / "echo"
    manifest = plugin / ".plugin.yaml"
    (plugin / "role.md").write_text("Respond to the user.")
    compiled = manifest.read_text()
    prompt = "schema_version: 3\nid: echo\nsystem_prompt_file: role.md\n"
    original, changed = (compiled, prompt) if original_kind == "compiled" else (prompt, compiled)
    manifest.write_text(original)
    async with host(home) as client:
        created = await create(client, "echo")
        assert created.status_code == 201, created.text
        agent = created.json()["data"]["agentId"]
        headers = {"X-Agent-Id": agent}
        first = await client.post("/api/v1/runs", json=message("entry", "initial"), headers=headers)
        assert terminal(sse(first)) == ["RUN_FINISHED"]

    manifest.write_text(changed)
    async with host(home) as client:
        responses = [
            await client.post(f"/api/v1/agents/{agent}/load"),
            await create(client, "echo", agentId=agent),
        ]
        for response in responses:
            assert response.status_code == 409, response.text
            assert "entry" in response.json()["error"]["message"]
        assert (await client.get(f"/api/v1/agents/{agent}")).json()["data"]["status"] == "unloaded"

    manifest.write_text(original)
    async with host(home) as client:
        assert (await client.post(f"/api/v1/agents/{agent}/load")).status_code == 200
        resumed = await client.post(
            "/api/v1/runs", json=message("entry", "continue"), headers=headers
        )
        assert terminal(sse(resumed)) == ["RUN_FINISHED"]


async def test_replay_automatic_instance_requires_intact_saved_config(tmp_path):
    home = tmp_path / "home"
    async with host(home) as client:
        agent = await create_native(client)
    path = home / "instances" / agent / "config.yaml"
    original = path.rename(tmp_path / "original.yaml")
    async with host(home, replies=0) as client:
        for problem in ("missing", "malformed", "symlink"):
            if problem == "malformed":
                path.write_text("private-value: [")
            elif problem == "symlink":
                path.unlink()
                path.symlink_to(original)
            result = await create(client, agentId=agent)
            assert result.status_code == 500, result.text
            assert str(home) not in result.text and "private-value" not in result.text
            assert (await client.get(f"/api/v1/agents/{agent}")).json()["data"][
                "status"
            ] == "unloaded"
        path.unlink()
        path.write_text(automatic_yaml(server={"run_timeout_seconds": 90}))
        assert (await create(client, agentId=agent)).status_code == 409
        assert (
            await create(client, agentId=agent, server={"run_timeout_seconds": 90})
        ).status_code == 409
        original.replace(path)
        assert (await create(client, agentId=agent)).status_code == 200


async def test_modes_keep_independent_sessions_checkpoints_and_files(runtime, common_plugin):
    from conftest import call
    from test_api import client_for, sse
    from test_api_hitl import enable_hitl, pending_event

    home = runtime.paths.home
    old = runtime.paths.for_session("old")
    header = {"X-Agent-Id": "some-other-agent"}
    enable_hitl(common_plugin)
    from dataagent.bootstrap.startup import refresh_extensions

    runtime = refresh_extensions(runtime)
    model = ScriptedModel(responses=[call("request_human_feedback", {"question": "Continue?"})])
    async with client_for(runtime, model) as (client, _app):
        paths = (await client.get("/openapi.json")).json()["paths"]
        assert "/api/v1/agents" not in paths
        assert all(
            param["name"].lower() != "x-agent-id"
            for methods in paths.values()
            for endpoint in methods.values()
            for param in endpoint.get("parameters", [])
        )
        paused = await client.post("/api/v1/runs", json=message("old"), headers=header)
        interrupt = pending_event(sse(paused))[0]["interruptId"]
        (old.outputs / "prior.txt").write_text("original artifact")
        detail = (await client.get("/api/v1/sessions/old", headers=header)).json()["data"]
        assert "agentId" not in detail
        rows = (await client.get("/api/v1/sessions", headers=header)).json()["data"]["sessions"]
        assert [row["threadId"] for row in rows] == ["old"] and "agentId" not in rows[0]

    legacy_db = home / "runtime/sessions.sqlite"
    with closing(sqlite3.connect(legacy_db)) as db:
        assert "agent_id" not in {row[1] for row in db.execute("PRAGMA table_info(sessions)")}
        assert "agent_instances" not in {
            row[0] for row in db.execute("SELECT name FROM sqlite_master")
        }
    assert (home / "runtime/checkpoints.sqlite").is_file()
    assert list(old.traces.glob("*.json"))

    def ordinary_files():
        roots = [home / "runtime", home / "outputs"]
        return {
            path: path.read_bytes()
            for root in roots
            for path in root.rglob("*")
            if path.is_file() and not path.is_relative_to(home / "runtime/multi-agent")
        }

    before = ordinary_files()
    native_model = ScriptedModel(
        profile={"max_input_tokens": 64000},
        responses=[
            AIMessage(
                content="Runtime answer",
                usage_metadata={"input_tokens": 317, "output_tokens": 1, "total_tokens": 318},
            )
        ],
    )
    async with host(home, model=native_model) as client:
        native_id = await create_native(client, plugins={"enabled": ["common"]})
        native = {"X-Agent-Id": native_id}
        ready = (await client.get("/ready", headers=native)).json()["data"]["conversation"]
        assert ready["contextWindow"] == {
            "maxInputTokens": 64000,
            "summaryThreshold": 54400,
            "limitSource": "profile",
        }
        assert (await client.get("/api/v1/sessions/old", headers=native)).status_code == 404
        sessions = (await client.get("/api/v1/sessions", headers=native)).json()["data"]["sessions"]
        assert sessions == []
        response = await client.post(
            "/api/v1/runs", json=message("old", "multi-only"), headers=native
        )
        assert '"RUN_FINISHED"' in response.text
        usage = [event["value"] for event in sse(response) if event.get("name") == "context_usage"]
        assert usage[-1]["source"] == "reported" and usage[-1]["inputTokens"] == 317
        assert (
            await client.get("/api/v1/sessions/old/outputs/preview?path=prior.txt", headers=native)
        ).status_code == 404
        multi_detail = (await client.get("/api/v1/sessions/old", headers=native)).json()["data"]
        assert multi_detail["agentId"] == native_id
        assert multi_detail["contextWindow"] == ready["contextWindow"]
        assert multi_detail["contextUsage"] == usage[-1]
        assert "multi-only" in str(multi_detail["messages"]) and "Continue?" not in str(
            multi_detail
        )
        assert (home / "runtime/multi-agent/sessions.sqlite").is_file()
        traces = home / "instances" / native_id / "runtime/users/default/sessions/old/traces"
        assert list(traces.glob("*.json"))
    assert ordinary_files() == before

    async with client_for(runtime, ScriptedModel(responses=[AIMessage(content="resumed")])) as (
        client,
        _app,
    ):
        detail = (await client.get("/api/v1/sessions/old")).json()["data"]
        assert detail["pendingInteractions"][0]["interruptId"] == interrupt
        assert "multi-only" not in str(detail)
        resume = {**message("old"), "messages": [], "answers": {interrupt: "yes"}}
        answer = await client.post("/api/v1/runs", json=resume, headers=header)
        assert '"RUN_FINISHED"' in answer.text
        detail = (await client.get("/api/v1/sessions/old")).json()["data"]
        assert detail["pendingInteractions"] == [] and "resumed" in str(detail["messages"])
        preview = await client.get(
            "/api/v1/sessions/old/outputs/preview?path=prior.txt", headers=header
        )
        assert preview.json()["data"]["content"] == "original artifact"


async def test_competing_first_turn_and_selective_cancel(tmp_path, monkeypatch):
    from ag_ui_langgraph import LangGraphAgent

    from dataagent.server import app as serve_app

    stopped = []
    monkeypatch.setattr(serve_app, "stop_run_commands", lambda *key: stopped.append(key))

    entered = asyncio.Event()
    original_run = LangGraphAgent.run

    async def hold_worker(agent, body):
        if body.run_id == "slow":
            entered.set()
            await asyncio.Event().wait()
        async for item in original_run(agent, body):
            yield item

    monkeypatch.setattr(LangGraphAgent, "run", hold_worker)
    worker = {"X-Agent-Id": "worker"}
    async with host(tmp_path / "home") as client:
        native = {"X-Agent-Id": await create_native(client)}
        assert (await register(client, "worker")).status_code == 201
        task = asyncio.create_task(
            client.post("/api/v1/runs", json=message("race", run="slow"), headers=worker)
        )
        try:
            await asyncio.wait_for(entered.wait(), 10)
            assert (
                await client.post("/api/v1/runs", json=message("race"), headers=native)
            ).status_code == 409
            for headers in ({}, {"X-Agent-Id": ""}, {"X-Agent-Id": "UPPER"}):
                assert (
                    await client.post("/api/v1/runs/slow/cancel", headers=headers)
                ).status_code == 422
            for headers in (native, {"X-Agent-Id": "unknown"}):
                assert (
                    await client.post("/api/v1/runs/slow/cancel", headers=headers)
                ).status_code == 404
            assert (await register(client, "another")).status_code == 201
            assert not task.done()
            assert (
                await client.post(
                    "/api/v1/runs", json=message("parallel", run="slow"), headers=native
                )
            ).status_code == 409
            assert (
                '"RUN_FINISHED"'
                in (
                    await client.post("/api/v1/runs", json=message("parallel"), headers=native)
                ).text
            )
            assert not task.done()
            assert stopped == []
            assert (
                await client.post("/api/v1/runs/slow/cancel", headers=worker)
            ).status_code == 204
            assert stopped == [("slow", "race")]
            assert "CANCELLED" in (await asyncio.wait_for(task, 5)).text
            assert (
                await client.post("/api/v1/runs/slow/cancel", headers=worker)
            ).status_code == 404
            assert (
                '"RUN_FINISHED"'
                in (
                    await client.post(
                        "/api/v1/runs", json=message("race", "after cancellation"), headers=worker
                    )
                ).text
            )
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


async def test_retry_uses_persisted_owner_after_first_graph_build_fails(tmp_path, monkeypatch):
    from dataagent.server import agents

    build = agents.create_agent
    async with host(tmp_path / "home") as client:
        assert (await register(client, "worker")).status_code == 201

        assert (await register(client, "other")).status_code == 201

        def fail_once(*args, **kwargs):
            monkeypatch.setattr(agents, "create_agent", build)
            raise ValueError("Temporary graph preparation failure")

        monkeypatch.setattr(agents, "create_agent", fail_once)
        first = await client.post(
            "/api/v1/runs", json=message("retry"), headers={"X-Agent-Id": "worker"}
        )
        assert first.status_code == 409
        assert (await client.post("/api/v1/runs", json=message("retry"))).status_code == 422
        assert (
            await client.post(
                "/api/v1/runs", json=message("retry"), headers={"X-Agent-Id": "other"}
            )
        ).status_code == 409
        worker = {"X-Agent-Id": "worker"}
        retry = await client.post("/api/v1/runs", json=message("retry"), headers=worker)
        assert '"RUN_FINISHED"' in retry.text, retry.text
        assert (await client.get("/api/v1/sessions/retry", headers=worker)).json()["data"][
            "agentId"
        ] == "worker"


@pytest.mark.parametrize("loaded", ["empty", "third-party", "native"])
async def test_runtime_has_no_inbound_a2a(tmp_path, loaded, monkeypatch):
    from test_a2a_server import message as a2a_message

    monkeypatch.setenv("DATAAGENT_A2A_AUTH_TOKEN", "a2a-test")
    async with host(tmp_path / "home") as client:
        if loaded == "third-party":
            assert (await create(client, "echo")).status_code == 201
        elif loaded == "native":
            await create_native(client)
        assert (await client.get("/.well-known/agent-card.json")).status_code == 404
        for authorization in ({}, {"Authorization": "Bearer a2a-test"}):
            rejected = await client.post(
                "/a2a/jsonrpc",
                json=a2a_message("hello", "runtime"),
                headers={"A2A-Version": "1.0", **authorization},
            )
            assert rejected.status_code == 404


ADDRESSED_OPERATIONS = [
    ("GET", "/healthz", "/healthz"),
    ("HEAD", "/healthz", "/healthz"),
    ("GET", "/ready", "/ready"),
    ("HEAD", "/ready", "/ready"),
    ("GET", "/api/v1/me", "/api/v1/me"),
    ("GET", "/api/v1/capabilities", "/api/v1/capabilities"),
    ("POST", "/api/v1/runs", "/api/v1/runs"),
    ("POST", "/api/v1/runs/active-run/cancel", "/api/v1/runs/{run_id}/cancel"),
    ("GET", "/api/v1/sessions", "/api/v1/sessions"),
    ("GET", "/api/v1/sessions/chat", "/api/v1/sessions/{thread_id}"),
    ("GET", "/api/v1/sessions/chat/outputs", "/api/v1/sessions/{thread_id}/outputs"),
    (
        "GET",
        "/api/v1/sessions/chat/outputs/preview?path=report.txt",
        "/api/v1/sessions/{thread_id}/outputs/preview",
    ),
]
HOST_OPERATIONS = [
    ("GET", "/api/v1/runtime/ready", "/api/v1/runtime/ready"),
    ("HEAD", "/api/v1/runtime/ready", "/api/v1/runtime/ready"),
    ("GET", "/api/v1/agents", "/api/v1/agents"),
    ("GET", "/api/v1/agents/worker", "/api/v1/agents/{agent_id}"),
    ("POST", "/api/v1/agents", "/api/v1/agents"),
    ("DELETE", "/api/v1/agents/worker", "/api/v1/agents/{agent_id}"),
]


@pytest.mark.parametrize("value", [None, "", "UPPER", "worker,other", "a" * 65])
async def test_runtime_addressing_contract(tmp_path, monkeypatch, value):
    from ag_ui_langgraph import LangGraphAgent
    from test_api import sse, terminal

    entered = asyncio.Event()
    original = LangGraphAgent.run

    async def await_cancel(agent, body):
        if body.run_id == "active-run":
            entered.set()
            await asyncio.Event().wait()
        async for item in original(agent, body):
            yield item

    monkeypatch.setattr(LangGraphAgent, "run", await_cancel)
    header = {} if value is None else {"X-Agent-Id": value}
    home = tmp_path / "home"
    async with host(home) as client:
        native_id = await create_native(client)
        native = {"X-Agent-Id": native_id}
        assert (await register(client, "worker")).status_code == 201
        first = await client.post("/api/v1/runs", headers=native, json=message("chat"))
        assert terminal(sse(first)) == ["RUN_FINISHED"]
        artifact = home / "instances" / native_id / "outputs/default/chat/report.txt"
        artifact.write_text("existing artifact")
        active = asyncio.create_task(
            client.post("/api/v1/runs", headers=native, json=message("active", run="active-run"))
        )
        try:
            await asyncio.wait_for(entered.wait(), 10)
            schema = (await client.get("/openapi.json")).json()["paths"]
            for method, path, template in ADDRESSED_OPERATIONS:
                body = {"json": message("chat")} if path == "/api/v1/runs" else {}
                response = await client.request(method, path, headers=header, **body)
                assert response.status_code == 422, (method, path, response.text)
                (parameter,) = [
                    param
                    for param in schema[template][method.lower()]["parameters"]
                    if param["name"] == "X-Agent-Id"
                ]
                assert parameter["required"] and parameter["in"] == "header"
                if method == "HEAD":
                    assert response.content == b""
                else:
                    assert "header.X-Agent-Id" in response.json()["error"]["message"]
            for method, path, template in HOST_OPERATIONS:
                content = config("worker") if method == "POST" else None
                response = await client.request(method, path, headers=header, content=content)
                assert response.status_code == (204 if method == "DELETE" else 200), (
                    method,
                    path,
                    response.text,
                )
                assert not any(
                    param["name"].lower() == "x-agent-id"
                    for param in schema[template][method.lower()].get("parameters", [])
                )
            assert (
                await client.post("/api/v1/runs/active-run/cancel", headers=native)
            ).status_code == 204
            assert terminal(sse(await asyncio.wait_for(active, 5))) == ["RUN_ERROR"]
        finally:
            if not active.done():
                active.cancel()
                await asyncio.gather(active, return_exceptions=True)


async def test_direct_apps_cannot_share_the_runtime_home(runtime):
    from dataagent.server.a2a import create_a2a_server
    from dataagent.server.app import create_app

    home = runtime.paths.home
    async with host(home):
        for app in (
            create_app(runtime),
            create_a2a_server(runtime, host="127.0.0.1", port=8790),
            create_runtime_app(host_home=home),
        ):
            with pytest.raises(RuntimeError, match="is occupied"):
                async with app.router.lifespan_context(app):
                    pytest.fail("A second app started in an occupied Home")


async def test_runtime_readiness_follows_lifespan_and_instance_selection(tmp_path):
    app = create_runtime_app(host_home=tmp_path / "home", user_id="alice", instance_id="test-host")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:

        async def probe_host(status):
            for method in ("GET", "HEAD"):
                response = await client.request(method, "/api/v1/runtime/ready")
                assert response.status_code == status

        await probe_host(503)
        async with app.router.lifespan_context(app):
            await probe_host(200)
            worker = {"X-Agent-Id": "worker"}
            health = (await client.get("/healthz", headers=worker)).json()["data"]
            assert health == {
                "status": "ok",
                "conversation": {"ready": False, "instanceId": "test-host"},
            }
            assert (await client.head("/healthz", headers=worker)).status_code == 200
            for method in ("GET", "HEAD"):
                assert (await client.request(method, "/ready", headers=worker)).status_code == 404
            assert (await client.get("/api/v1/sessions", headers=worker)).status_code == 404
            assert (
                await client.post("/api/v1/runs", headers=worker, json=message("unknown"))
            ).status_code == 404
            assert (await client.get("/api/v1/agents/worker")).status_code == 404
            assert (await client.get("/api/v1/me", headers=worker)).json()["data"]["user"][
                "id"
            ] == "alice"
            assert (await client.get("/api/v1/capabilities", headers=worker)).status_code == 200
            registration = await client.post(
                "/api/v1/agents",
                content=config("worker"),
                headers={"X-Agent-Id": "unrelated"},
            )
            assert (
                registration.status_code == 201
                and registration.json()["data"]["agentId"] == "worker"
            )
            for method in ("GET", "HEAD"):
                assert (await client.request(method, "/ready", headers=worker)).status_code == 200
            health = (await client.get("/healthz", headers=worker)).json()["data"]["conversation"]
            assert health["ready"] and health["instanceId"] == "test-host"
            assert not app.state.instances.active["worker"].agents.cache
        await probe_host(503)


@pytest.mark.parametrize("configured_token", [None, "old-deployment-value"])
async def test_create_instance_without_authorization(tmp_path, monkeypatch, configured_token):
    if configured_token is None:
        monkeypatch.delenv("DATAAGENT_ADMIN_TOKEN", raising=False)
    else:
        monkeypatch.setenv("DATAAGENT_ADMIN_TOKEN", configured_token)
    async with host(tmp_path / "home") as client:
        assert (await client.get("/api/v1/agents")).json()["data"] == {"agents": []}
        assert (await client.get("/api/v1/agents/worker")).status_code == 404
        assert (await register(client, "worker")).status_code == 201
        assert (await client.get("/api/v1/agents/worker")).json()["data"]["status"] == "ready"


async def test_runtime_human_resume_checks_owner(common_plugin):
    from conftest import call
    from test_api import sse, terminal
    from test_api_hitl import enable_hitl, pending_event

    enable_hitl(common_plugin)
    model = ScriptedModel(
        responses=[
            call("request_human_feedback", {"question": "Continue?"}),
            AIMessage(content="resumed"),
        ]
    )
    async with host(common_plugin.parents[1], model=model) as client:
        assert (await register(client, "worker")).status_code == 201
        owner = {"X-Agent-Id": await create_native(client, plugins={"enabled": ["common"]})}
        worker = {"X-Agent-Id": "worker"}
        paused = await client.post("/api/v1/runs", json=message("waiting"), headers=owner)
        interrupt = pending_event(sse(paused))[0]["interruptId"]
        resume = {**message("waiting"), "messages": [], "answers": {interrupt: "yes"}}
        assert (await client.post("/api/v1/runs", json=resume)).status_code == 422
        assert (await client.post("/api/v1/runs", json=resume, headers=worker)).status_code == 409
        parallel = await client.post("/api/v1/runs", json=message("other"), headers=worker)
        assert terminal(sse(parallel)) == ["RUN_FINISHED"]
        answered = await client.post("/api/v1/runs", json=resume, headers=owner)
        assert terminal(sse(answered)) == ["RUN_FINISHED"]
        assert (await client.post("/api/v1/runs", json=resume, headers=owner)).status_code == 409
        detail = (await client.get("/api/v1/sessions/waiting", headers=owner)).json()["data"]
        assert detail["pendingInteractions"] == [] and "resumed" in str(detail["messages"])


@pytest.mark.parametrize("problem", ["missing-entrypoint", "invalid-python", "duplicate-name"])
async def test_runtime_rejects_invalid_compiled_dependency(tmp_path, problem):
    root = tmp_path / "home/plugins/echo"
    factory = root / "echo.py"
    if problem == "missing-entrypoint":
        factory.unlink()
    elif problem == "invalid-python":
        factory.write_text("def broken")
    else:
        (root / "other.yaml").write_text((root / "echo.yaml").read_text())
        (root / ".plugin.yaml").write_text("id: echo\nsubagents: [echo.yaml, other.yaml]\n")
    async with host(tmp_path / "home") as client:
        response = await register(client, "worker")
        assert response.status_code == 422, response.text
        assert (await client.get("/api/v1/agents")).json()["data"]["agents"] == []


async def test_runtime_rejects_duplicate_agent_headers(tmp_path):
    async with host(tmp_path / "home") as client:
        response = await client.get(
            "/api/v1/capabilities", headers=[("X-Agent-Id", "worker"), ("X-Agent-Id", "other")]
        )
        assert response.status_code == 422


@pytest.mark.parametrize(
    "plugin_id,external",
    [(None, False), ("report", True)],
    ids=["native-default-output", "plugin-external-output"],
)
async def test_deleted_instances_preserve_yaml_sessions_and_outputs(
    plugin_instance_home, monkeypatch, plugin_id, external
):
    from test_api import sse, terminal

    from dataagent.server.agents import SessionAgents

    home = plugin_instance_home
    raw = "# 用户提交的原文\r\n" + automatic_yaml(
        plugin_id,
        dataagent={
            **({"entry": plugin_id} if plugin_id else {}),
            **({"output_root": "../exported"} if external else {}),
        },
    ).replace("\n", "\r\n")
    raw = raw.encode()
    model = ScriptedModel(responses=[])
    async with host(home, model=model) as client:
        registrations = [
            await client.post("/api/v1/agents", content=raw, headers=YAML_HEADERS) for _ in range(2)
        ]
        assert [response.status_code for response in registrations] == [201, 201]
        first, second = [response.json()["data"] for response in registrations]
        a, b = first["agentId"], second["agentId"]
        assert a != b and first["pluginId"] == second["pluginId"] == plugin_id
        assert not model.requests
        for index, agent_id in enumerate((a, b)):
            instance = home / "instances" / agent_id
            config_file = instance / "config.yaml"
            assert config_file.read_bytes() == raw
            assert "secret-for-testing" not in config_file.read_text()
            assert config_file.stat().st_mode & 0o777 == 0o600
            thread = f"run-{index}"
            outputs = (
                home.parent / "exported" / agent_id / "default" / thread
                if external
                else instance / "outputs/default" / thread
            )
            artifact = outputs / "report.yaml"
            model.responses.extend(
                [
                    call("write_file", {"file_path": str(artifact), "content": f"name: {thread}"}),
                    AIMessage(content=f"Saved {thread}"),
                ]
            )
            headers = {"X-Agent-Id": agent_id}
            response = await client.post("/api/v1/runs", json=message(thread), headers=headers)
            assert terminal(sse(response)) == ["RUN_FINISHED"], response.text
            assert artifact.read_text() == f"name: {thread}"
            for private in ("conversation_history", "large_tool_results"):
                hidden = outputs / "artifacts" / private / "internal.txt"
                hidden.parent.mkdir(exist_ok=True)
                hidden.write_text("internal")
            if index == 0:
                first_outputs = outputs
        if not plugin_id:
            assert "You are DataAgent" in str(model.requests[0][0].content)
        a_header, b_header = {"X-Agent-Id": a}, {"X-Agent-Id": b}
        detail_path = "/api/v1/sessions/run-0"
        before = (await client.get(detail_path, headers=a_header)).json()["data"]
        previews = f"{detail_path}/outputs/preview"
        registry = home / "runtime/multi-agent/sessions.sqlite"

        def snapshot():
            paths = (
                path
                for root in (home / "instances" / a, first_outputs)
                for path in root.rglob("*")
                if path.is_file()
            )
            with closing(sqlite3.connect(registry)) as db:
                records = {
                    table: db.execute(f"SELECT * FROM {table}").fetchall()
                    for table in ("sessions", "submitted_runs", "session_bindings")
                }
            return {path: sha256(path.read_bytes()).hexdigest() for path in paths}, records

        saved = snapshot()
        requests = len(model.requests)
        assert (await client.delete(f"/api/v1/agents/{a}")).status_code == 204

        async def forbidden(*args, **kwargs):
            pytest.fail("A deleted instance tried to open a graph")

        with monkeypatch.context() as archived:
            archived.setattr(SessionAgents, "get", forbidden)
            assert (await client.get("/api/v1/agents")).json()["data"]["agents"] == [second]
            for method, path in (
                ("GET", f"/api/v1/agents/{a}"),
                ("GET", "/ready"),
                ("HEAD", "/ready"),
                ("DELETE", f"/api/v1/agents/{a}"),
            ):
                assert (await client.request(method, path, headers=a_header)).status_code == 404
            assert (await client.get("/healthz", headers=a_header)).json()["data"]["conversation"][
                "ready"
            ] is False
            assert (await client.get("/api/v1/me", headers=a_header)).status_code == 200
            assert (await client.get("/api/v1/capabilities", headers=a_header)).status_code == 200
            assert (
                await client.post("/api/v1/runs", json=message("run-0"), headers=a_header)
            ).status_code == 404
            assert (
                await client.post("/api/v1/runs", json=message("run-0"), headers=b_header)
            ).status_code == 409
            assert (await register(client, a)).status_code == 409
            sessions = (await client.get("/api/v1/sessions", headers=a_header)).json()["data"]
            assert [session["threadId"] for session in sessions["sessions"]] == ["run-0"]
            detail = (await client.get(detail_path, headers=a_header)).json()["data"]
            assert detail == archived_detail(before)
            outputs = (await client.get(f"{detail_path}/outputs", headers=a_header)).json()["data"]
            assert [file["path"] for file in outputs["files"]] == ["report.yaml"]
            preview = await client.get(previews, params={"path": "report.yaml"}, headers=a_header)
            assert preview.json()["data"]["content"] == "name: run-0"
            for private in (
                "../../config.yaml",
                "config.yaml",
                "artifacts/conversation_history/internal.txt",
                "artifacts/large_tool_results/internal.txt",
            ):
                response = await client.get(previews, params={"path": private}, headers=a_header)
                assert response.status_code == (400 if private.startswith("../") else 404)
            for path in (detail_path, f"{detail_path}/outputs", f"{previews}?path=report.yaml"):
                assert (await client.get(path, headers=b_header)).status_code == 404
        assert len(model.requests) == requests
        assert snapshot() == saved
        model.responses.append(AIMessage(content="Instance B can continue."))
        continued = await client.post("/api/v1/runs", json=message("run-1"), headers=b_header)
        assert terminal(sse(continued)) == ["RUN_FINISHED"], continued.text
        assert (await client.delete(f"/api/v1/agents/{b}")).status_code == 204
        assert (await client.get("/api/v1/agents")).json()["data"]["agents"] == []
        assert (await client.head("/api/v1/runtime/ready")).status_code == 200
    async with host(home, replies=0) as restarted:
        assert (await restarted.get("/api/v1/agents")).json()["data"]["agents"] == []
        detail = (await restarted.get(detail_path, headers=a_header)).json()["data"]
        assert detail["messages"] == before["messages"]


async def test_native_extension_keeps_default_role(plugin_instance_home):
    from test_api import sse, terminal

    role = plugin_instance_home / "plugins/report/prompts/agent.md"
    role.write_text("Extension role with ${params.unconfigured}.")
    model = ScriptedModel(responses=[AIMessage(content="native with extension")])
    async with host(plugin_instance_home, model=model) as client:
        created = await create(
            client,
            dataagent={"entry": None},
            server={"host": "localhost", "port": 8790, "run_timeout_seconds": 120},
            plugins={"enabled": ["report"]},
        )
        assert created.status_code == 201, created.text
        data = created.json()["data"]
        assert data["pluginId"] is None
        headers = {"X-Agent-Id": data["agentId"]}
        conversation = (await client.get("/ready", headers=headers)).json()["data"]["conversation"]
        assert conversation["entry"] is None and conversation["timeoutSeconds"] == 120
        assert not model.requests
        turn = await client.post("/api/v1/runs", json=message("extension"), headers=headers)
        assert terminal(sse(turn)) == ["RUN_FINISHED"], turn.text
        prompt = model.requests[0][0].text
        assert "You are DataAgent" in prompt
        assert "Extension role with ${params.unconfigured}." in prompt


async def test_native_instance_rejects_invalid_enabled_extension(tmp_path):
    home = tmp_path / "home"
    root = home / "plugins/echo"
    (root / ".plugin.yaml").write_text("id: echo\nsystem_prompt_file: missing.md\n")
    async with host(home) as client:
        response = await create(client, plugins={"enabled": ["echo"]})
        assert response.status_code == 422
        assert (await client.get("/api/v1/agents")).json()["data"]["agents"] == []


async def test_deletion_waits_for_run_cleanup(tmp_path, monkeypatch):
    from ag_ui_langgraph import LangGraphAgent
    from test_api import sse, terminal

    from dataagent.server.sessions import SessionTurn

    started, settling, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = SessionTurn.release

    async def blocking_stream(*args):
        started.set()
        await asyncio.Event().wait()
        yield  # pragma: no cover

    async def blocked_cleanup(turn):
        settling.set()
        await release.wait()
        await original(turn)

    monkeypatch.setattr(LangGraphAgent, "run", blocking_stream)
    monkeypatch.setattr(SessionTurn, "release", blocked_cleanup)
    async with host(tmp_path / "home", replies=0) as client:
        assert (await register(client, "worker")).status_code == 201
        headers = {"X-Agent-Id": "worker"}
        path = "/api/v1/agents/worker"
        run = asyncio.create_task(
            client.post("/api/v1/runs", json=message("session", run="run-id"), headers=headers)
        )
        try:
            await asyncio.wait_for(started.wait(), 5)
            assert (await client.delete(path)).status_code == 409
            assert (
                await client.post("/api/v1/runs/run-id/cancel", headers=headers)
            ).status_code == 204
            await asyncio.wait_for(settling.wait(), 5)
            assert (await client.delete(path)).status_code == 409
        finally:
            release.set()
            response = await asyncio.wait_for(run, 5)
        assert terminal(sse(response)) == ["RUN_ERROR"]
        assert (await client.delete(path)).status_code == 204
        assert (
            await client.post("/api/v1/runs", json=message("session"), headers=headers)
        ).status_code == 404


async def test_deletion_keeps_runtime_resources_until_accepted_reader_finishes(
    tmp_path, monkeypatch
):
    from dataagent.server.agents import SessionAgents

    original = SessionAgents.get
    reading, finish, marked = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def block_reader(agents, thread_id, *, create, refresh=False):
        if not create:
            reading.set()
            await finish.wait()
        return await original(agents, thread_id, create=create, refresh=refresh)

    home = tmp_path / "home"
    app = create_runtime_app(host_home=home)
    monkeypatch.setattr(SessionAgents, "get", block_reader)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        await register(client, "worker")
        headers = {"X-Agent-Id": "worker"}
        assert (
            '"RUN_FINISHED"'
            in (await client.post("/api/v1/runs", json=message("session"), headers=headers)).text
        )
        instances = app.state.instances
        checkpoint_connection = instances.active["worker"].agents.checkpointer.conn
        mark_deleted = instances._mark_deleted

        async def observe_marker(agent_id):
            await mark_deleted(agent_id)
            marked.set()

        monkeypatch.setattr(instances, "_mark_deleted", observe_marker)
        url = "/api/v1/sessions/session"
        reader = asyncio.create_task(client.get(url, headers=headers))
        delete = None
        try:
            await asyncio.wait_for(reading.wait(), 5)
            delete = asyncio.create_task(client.delete("/api/v1/agents/worker"))
            await asyncio.wait_for(marked.wait(), 5)
            assert not delete.done()
            async with checkpoint_connection.execute("SELECT 1") as cursor:
                assert await cursor.fetchone() == (1,)
            assert (await client.get("/ready", headers=headers)).status_code == 404
        finally:
            finish.set()
            assert (await asyncio.wait_for(reader, 5)).status_code == 200
            if delete is not None:
                assert (await asyncio.wait_for(delete, 5)).status_code == 204
        with pytest.raises(ValueError, match="no active connection"):
            await checkpoint_connection.execute("SELECT 1")
        assert (await client.get(url, headers=headers)).status_code == 200


async def test_archived_instance_keeps_human_answers_outside_messages(common_plugin, monkeypatch):
    from test_api import sse, terminal
    from test_api_hitl import enable_hitl, history_event, pending_event

    params = {"question": "Check secret-for-testing?", "options": ["Allow secret-for-testing"]}
    enable_hitl(common_plugin, policies=[{"id": "review", "at": "before_model", "params": params}])
    model = ScriptedModel(responses=[AIMessage(content="done")])
    async with host(common_plugin.parents[1], model=model) as client:
        agent_id = await create_native(client, plugins={"enabled": ["common"]})
        headers = {"X-Agent-Id": agent_id}
        first = await client.post("/api/v1/runs", json=message("review"), headers=headers)
        interrupt = pending_event(sse(first))[0]["interruptId"]
        answer = {
            **message("review"),
            "messages": [],
            "answers": {interrupt: "private-reply secret-for-testing"},
        }
        response = await client.post("/api/v1/runs", json=answer, headers=headers)
        events = sse(response)
        assert terminal(events) == ["RUN_FINISHED"]
        detail = "/api/v1/sessions/review"
        before = (await client.get(detail, headers=headers)).json()["data"]
        assert before["status"] == "completed"
        assert "private-reply" not in json.dumps(before["messages"])
        assert before["hitlHistory"] == history_event(events)
        (record,) = before["hitlHistory"]
        assert record["question"] == "Check [REDACTED]?"
        assert record["options"] == ["Allow [REDACTED]"]
        assert record["answer"] == "private-reply [REDACTED]"
        assert (await client.delete(f"/api/v1/agents/{agent_id}")).status_code == 204
        restored = (await client.get(detail, headers=headers)).json()["data"]
        assert restored == archived_detail(before)

    monkeypatch.setenv("TEST_MODEL_KEY", "rotated-key")
    async with host(common_plugin.parents[1], model=model) as client:
        reopened = (await client.get(detail, headers=headers)).json()["data"]
        assert reopened["hitlHistory"] == before["hitlHistory"]


async def test_delete_preserves_waiting_checkpoint_without_resumability(common_plugin):
    from test_api import sse
    from test_api_hitl import enable_hitl, pending_event

    enable_hitl(common_plugin)
    model = ScriptedModel(responses=[call("request_human_feedback", {"question": "Continue?"})])
    home = common_plugin.parents[1]
    async with host(home, model=model) as client:
        agent_id = (await create(client, plugins={"enabled": ["common"]})).json()["data"]["agentId"]
        headers = {"X-Agent-Id": agent_id}
        first = await client.post("/api/v1/runs", json=message("waiting"), headers=headers)
        interrupt = pending_event(sse(first))[0]["interruptId"]
        detail = "/api/v1/sessions/waiting"
        before = (await client.get(detail, headers=headers)).json()["data"]
        assert before["status"] == "waiting_for_input"
        assert before["pendingInteractions"]
        assert (await client.delete(f"/api/v1/agents/{agent_id}")).status_code == 204
        restored = (await client.get(detail, headers=headers)).json()["data"]
        assert restored == archived_detail(before)
        answer = {**message("waiting"), "messages": [], "answers": {interrupt: "yes"}}
        assert (await client.post("/api/v1/runs", json=answer, headers=headers)).status_code == 404
        assert len(model.requests) == 1


@pytest.mark.parametrize("failure", ["config", "registry"])
async def test_atomic_instance_creation_and_named_retry(tmp_path, monkeypatch, caplog, failure):
    from dataagent.server import instances

    home = tmp_path / "home"
    path = home / "runtime/multi-agent/sessions.sqlite"
    async with host(home, replies=0) as client:
        initial = config("named")
        # Named registration accepts omitted Content-Type and preserves the first bytes.
        assert (await client.post("/api/v1/agents", content=initial)).status_code == 201
        named = home / "instances/named/config.yaml"
        retry = await client.post("/api/v1/agents", content="# different formatting\n" + initial)
        assert retry.status_code == 200
        assert (
            await register(client, "named", server={"run_timeout_seconds": 90})
        ).status_code == 409
        assert named.read_bytes() == initial.encode()

        def fail_write(*args):
            raise OSError("secret-for-testing")

        with monkeypatch.context() as injected:
            if failure == "config":
                injected.setattr(instances.os, "replace", fail_write)
            else:
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute(
                        "CREATE TRIGGER reject_insert BEFORE INSERT ON agent_instances "
                        "BEGIN SELECT RAISE(ABORT, 'secret-for-testing'); END"
                    )
            invalid = await create(client, "echo")
            assert invalid.status_code == 500
            assert "secret-for-testing" not in invalid.text
        assert "secret-for-testing" not in caplog.text
        assert sorted(item.name for item in (home / "instances").iterdir()) == ["named"]
        assert len((await client.get("/api/v1/agents")).json()["data"]["agents"]) == 1
        assert named.read_bytes() == initial.encode()
    async with host(home, replies=0) as restarted:
        assert (await restarted.get("/api/v1/agents/named")).json()["data"]["status"] == "unloaded"
        assert (await restarted.get("/ready", headers={"X-Agent-Id": "named"})).status_code == 503
        assert (await restarted.delete("/api/v1/agents/named")).status_code == 204
        assert named.read_bytes() == initial.encode()


async def test_failed_delete_keeps_instance_ready(tmp_path):
    from test_api import sse, terminal

    home = tmp_path / "home"
    path = home / "runtime/multi-agent/sessions.sqlite"
    async with host(home, replies=0) as client:
        assert (await register(client, "worker")).status_code == 201
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                "CREATE TRIGGER reject_delete BEFORE UPDATE OF deleted_at ON agent_instances "
                "BEGIN SELECT RAISE(ABORT, 'denied'); END"
            )
        assert (await client.delete("/api/v1/agents/worker")).status_code == 500
        headers = {"X-Agent-Id": "worker"}
        assert (await client.get("/ready", headers=headers)).status_code == 200
        run = await client.post("/api/v1/runs", json=message("thread"), headers=headers)
        assert terminal(sse(run)) == ["RUN_FINISHED"], run.text


@pytest.mark.parametrize("kind", ["native", "plugin", "named"])
async def test_explicit_load_preserves_instance_and_history_after_restart(tmp_path, kind):
    home = tmp_path / "home"
    async with host(home) as client:
        if kind == "named":
            created = await register(client, "worker")
        else:
            created = await create(client, "echo" if kind == "plugin" else None)
        agent = created.json()["data"]["agentId"]
        headers = {"X-Agent-Id": agent}
        response = await client.post("/api/v1/runs", json=message("retained"), headers=headers)
        assert '"RUN_FINISHED"' in response.text
        detail = (await client.get("/api/v1/sessions/retained", headers=headers)).json()["data"]
    # Loading must never invoke the model or replay the previous question.
    async with host(home, replies=0) as client:
        assert (await client.get(f"/api/v1/agents/{agent}")).json()["data"]["status"] == "unloaded"
        responses = await asyncio.gather(
            *[client.post(f"/api/v1/agents/{agent}/load") for _ in range(2)]
        )
        for response in responses:
            assert response.status_code == 200, response.text
            assert response.json()["data"]["agentId"] == agent
            assert response.json()["data"]["status"] == "ready"
        restored = (await client.get("/api/v1/sessions/retained", headers=headers)).json()["data"]
        assert restored["messages"] == detail["messages"]
        assert len((await client.get("/api/v1/agents")).json()["data"]["agents"]) == 1
        assert (await client.delete(f"/api/v1/agents/{agent}")).status_code == 204
        assert (await client.post(f"/api/v1/agents/{agent}/load")).status_code == 404


async def test_load_rejects_missing_or_changed_saved_identity(tmp_path):
    home = tmp_path / "home"
    async with host(home) as client:
        await register(client, "worker")
    path = home / "instances/worker/config.yaml"
    original = path.read_text()
    async with host(home, replies=0) as client:
        path.unlink()
        assert (await client.post("/api/v1/agents/worker/load")).status_code == 409
        path.write_text(config("another"))
        assert (await client.post("/api/v1/agents/worker/load")).status_code == 409
        path.write_text(original)
        assert (await client.post("/api/v1/agents/worker/load")).status_code == 200
        assert (await client.post("/api/v1/agents/missing/load")).status_code == 404


async def test_parallel_background_sessions_and_bindings_do_not_lock_database(tmp_path):
    from test_api import sse, terminal

    async with host(tmp_path / "home") as client:
        assert (await register(client, "parallel")).status_code == 201
        headers = {"X-Agent-Id": "parallel"}
        bodies = [{**message(f"parallel-{i}"), "background": True} for i in range(12)]

        async def run(body):
            response = await client.post("/api/v1/runs", json=body, headers=headers)
            assert response.status_code == 200, response.text
            assert terminal(sse(response)) == ["RUN_FINISHED"]
            detail = await client.get("/api/v1/runs/" + body["runId"], headers=headers)
            assert detail.json()["data"]["status"] == "completed"
            saved = await client.get("/api/v1/sessions/" + body["threadId"], headers=headers)
            assert saved.json()["data"]["messages"][-1]["content"] == "plugin echo: hello"

        await asyncio.wait_for(asyncio.gather(*(run(body) for body in bodies)), 30)


async def test_instance_sandbox_requires_deployment_permission(tmp_path, monkeypatch):
    monkeypatch.delenv("DATAAGENT_SANDBOX_ENABLED", raising=False)
    async with host(tmp_path) as client:
        plain = await create_native(client)
        rejected = await create(client, dataagent={"sandbox": {"enabled": True}})
        assert rejected.status_code == 422, rejected.text
        assert "DATAAGENT_SANDBOX_ENABLED=true" in rejected.text
        assert (await client.get("/ready", headers={"X-Agent-Id": plain})).status_code == 200


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("bwrap"), reason="needs Bubblewrap")
async def test_instance_sandboxes_keep_entry_policy_and_private_files(
    plugin_instance_home, monkeypatch
):
    home = plugin_instance_home
    monkeypatch.setenv("DATAAGENT_SANDBOX_ENABLED", "true")
    shared = home.parent / "shared"
    shared.mkdir()
    (shared / "source").write_text("input")
    config = {
        "sandbox": {"enabled": True},
        "input_workspaces": [{"name": "shared", "path": str(shared)}],
    }
    model = ScriptedModel(responses=[])
    async with host(home, model=model) as client:
        plain = await create_native(client, dataagent={"sandbox": {"enabled": False}})
        model.responses.extend(
            [
                call("execute", {"command": 'test -n "$TEST_MODEL_KEY" && echo ok > plain.txt'}),
                AIMessage(content="ok"),
            ]
        )
        run = await client.post(
            "/api/v1/runs", json=message("plain"), headers={"X-Agent-Id": plain}
        )
        assert '"RUN_FINISHED"' in run.text, run.text
        plain_home = home / "instances" / plain
        assert (plain_home / "outputs/default/plain/plain.txt").read_text() == "ok\n"
        assert not (plain_home / "runtime/users/default/sessions/plain/sandbox").exists()

        first = await create_native(client, dataagent=config)
        response = await create(client, "report", dataagent={**config, "entry": "report"})
        assert response.status_code == 201, response.text
        second = response.json()["data"]["agentId"]
        first_home = home / "instances" / first
        skill = home / "plugins/report/skills/write-report/SKILL.md"
        for agent, thread, checks in (
            (first, "native", 'test -z "$TEST_MODEL_KEY"'),
            (
                second,
                "manifest",
                f'test -z "$TEST_MODEL_KEY" && test -r {shlex.quote(str(skill))} '
                f"&& test ! -e {shlex.quote(str(first_home))}",
            ),
        ):
            root = home / "instances" / agent
            command = (
                f"{checks} && test ! -e {shlex.quote(str(root / 'config.yaml'))} "
                f"&& cat {shlex.quote(str(shared / 'source'))} > report.txt"
            )
            model.responses.extend([call("execute", {"command": command}), AIMessage(content="ok")])
            run = await client.post(
                "/api/v1/runs", json=message(thread), headers={"X-Agent-Id": agent}
            )
            assert '"RUN_FINISHED"' in run.text, run.text
            assert (root / f"outputs/default/{thread}/report.txt").read_text() == "input"
            assert (root / f"runtime/users/default/sessions/{thread}/sandbox/venv").is_dir()
        assert not (home / "runtime/users").exists()

        rejected = await create(
            client,
            dataagent={
                **config,
                "input_workspaces": [{"name": "sibling", "path": str(first_home)}],
            },
        )
        assert rejected.status_code == 422, rejected.text
        assert str(first_home) not in rejected.text
        assert (await client.get("/ready", headers={"X-Agent-Id": first})).status_code == 200


async def test_session_can_select_installed_plugins_outside_build_defaults(tmp_path):
    home = tmp_path / "home"
    (home / ".env").write_text("BETA_DEP=helper\nBETA_VALUE=from-env\n")
    model = ScriptedModel(responses=[AIMessage(content="ok") for _ in range(6)])

    def install(name, extra=""):
        root = home / "plugins" / name
        root.mkdir(parents=True)
        (root / "check.py").write_text('def check() -> str:\n    """Check."""\n    return "ok"\n')
        (root / ".plugin.yaml").write_text(
            f"id: {name}\n" + "tools: {check: {entrypoint: 'check.py:check'}}\n" + extra
        )
        return root

    install("alpha")
    install("broken", "params: {unused: '$env{NEVER_SET_FOR_UNUSED_PLUGIN}'}\n")
    async with host(home, model=model) as client:
        agent = await create_native(client, plugins={"enabled": ["alpha"]})
        headers = {"X-Agent-Id": agent}
        beta = install(
            "beta", "requires: ['$env{BETA_DEP}']\nparams: {value: '$env{BETA_VALUE}'}\n"
        )
        install("helper")
        for index, (choice, expected) in enumerate(
            [
                (["beta"], {"helper", "beta"}),
                (["alpha", "beta"], {"alpha", "helper", "beta"}),
                ([], set()),
                (None, {"alpha"}),
            ]
        ):
            body = message(f"selection-{index}")
            if choice is not None:
                body["extensionSelection"] = {"plugins": choice}
            run = await client.post("/api/v1/runs", headers=headers, json=body)
            assert '"RUN_FINISHED"' in run.text, run.text
            assert {name for name in model.tool_schemas[-1] if name.endswith("__check")} == {
                f"{name}__check" for name in expected
            }
        # A later edit to an optional plugin must invalidate the session graph only.
        (beta / ".plugin.yaml").write_text("id: beta\n")
        run = await client.post(
            "/api/v1/runs",
            headers=headers,
            json={**message("selection-0"), "extensionSelection": {"plugins": ["beta"]}},
        )
        assert '"RUN_FINISHED"' in run.text, run.text
        assert not any(name.endswith("__check") for name in model.tool_schemas[-1])


async def test_manifest_owner_survives_session_selection(plugin_instance_home):
    root = plugin_instance_home / "plugins/report"
    with (root / ".plugin.yaml").open("a") as stream:
        stream.write("params: {language: English}\n")
    (root / "prompts/agent.md").write_text("Use $" + "{params.language}.")
    model = ScriptedModel(responses=[AIMessage(content="done") for _ in range(3)])
    async with host(plugin_instance_home, model=model) as client:
        r = await create(client, "report", plugins={"enabled": ["report", "echo"]})
        assert r.status_code == 201
        for i, selection in enumerate([[], ["echo"], ["report"]]):
            run = await client.post(
                "/api/v1/runs",
                json={**message(f"owner-{i}"), "extensionSelection": {"plugins": selection}},
                headers={"X-Agent-Id": r.json()["data"]["agentId"]},
            )
            assert '"RUN_FINISHED"' in run.text, run.text
            assert "Use English." in model.requests[-1][0].text


async def test_catalog_before_and_after_tool_change(tmp_path):
    home = tmp_path / "home"
    root = home / "plugins/dyn"
    root.mkdir()
    manifest = root / ".plugin.yaml"
    manifest.write_text("id: dyn\n")
    async with host(home) as client:
        agent = await create_native(client, plugins={"enabled": ["dyn"]})
        headers = {"X-Agent-Id": agent}

        async def catalog():
            r = await client.get("/api/v1/extensions/plugins", headers=headers)
            assert r.status_code == 200, r.text
            return r.json()["data"]

        before = await catalog()
        (root / "check.py").write_text(
            'def check() -> str:\n    """Check status."""\n    return "ok"\n'
        )
        manifest.write_text("id: dyn\ntools: {check: {entrypoint: 'check.py:check'}}\n")
        updated = await catalog()
        assert updated["revision"] != before["revision"]
        assert updated["plugins"][0]["tools"][0]["name"] == "dyn__check"
        run = await client.post("/api/v1/runs", headers=headers, json=message("reload-dyn"))
        assert '"RUN_FINISHED"' in run.text
        assert await catalog() == updated
        manifest.write_text("id: dyn\n")
        (root / "check.py").unlink()
        removed = await catalog()
        assert removed["revision"] != updated["revision"]
        assert removed["plugins"][0]["tools"] == []


async def test_v4_registration_and_restoration_are_rejected(plugin_instance_home):
    home = plugin_instance_home
    async with host(home) as client:
        created = await create(client, "report")
        agent = created.json()["data"]["agentId"]
        for source in (
            automatic_yaml(schema_version=4),
            automatic_yaml(plugins={"config": {}}),
        ):
            assert (
                await client.post("/api/v1/agents", content=source, headers=YAML_HEADERS)
            ).status_code == 422
            assert (
                await client.post("/api/v1/runtime/resolve-models", json={"yaml": source})
            ).status_code == 422
    # Recreate the on-disk format and canonical identity written by v4.
    path = home / "instances" / agent / "config.yaml"
    original = automatic_yaml(
        "report",
        schema_version=4,
        plugins={"enabled": ["report"], "config": {"report": {"language": "English"}}},
    )
    canonical = json.dumps(yaml.safe_load(original), sort_keys=True, separators=(",", ":"))
    digest = sha256(canonical.encode()).hexdigest()
    with closing(sqlite3.connect(home / "runtime/multi-agent/sessions.sqlite")) as db:
        db.execute("UPDATE agent_instances SET digest=? WHERE agent_id=?", (digest, agent))
        db.commit()
    path.write_text(original)
    async with host(home) as client:
        response = await client.post(f"/api/v1/agents/{agent}/load")
        assert response.status_code == 422
        assert "schema_version 4" in response.text
    assert path.read_text() == original
    assert not path.with_name("registration.v5.json").exists()
    with closing(sqlite3.connect(home / "runtime/multi-agent/sessions.sqlite")) as db:
        assert db.execute(
            "SELECT digest FROM agent_instances WHERE agent_id=?", (agent,)
        ).fetchone() == (digest,)


async def test_registered_bundle_binds_manifest_parameters_only(plugin_instance_home):
    home = plugin_instance_home
    root = home / "plugins/report"
    (root / "prompts/agent.md").write_text("Speak $" + "{params.language}.")
    declaration = (root / ".plugin.yaml").read_text()
    payload = {
        "yaml": automatic_yaml("report"),
        "instance_manifests": {"report": declaration + "params: {language: English}\n"},
    }
    media = {"Content-Type": "application/vnd.datagallery.agent-bundle+json"}
    async with host(home) as client:
        for invalid in (
            {**payload, "yaml": automatic_yaml("report", schema_version=4)},
            {**payload, "instance_manifests": {"unused": "id: unused"}},
        ):
            assert (
                await client.post("/api/v1/agents", headers=media, json=invalid)
            ).status_code == 422
        for invalid in ("params: {run_hooks: {before_run: []}}", "requires: [echo]"):
            bad = {**payload, "instance_manifests": {"report": declaration + invalid}}
            assert (await client.post("/api/v1/agents", headers=media, json=bad)).status_code == 422
        r = await client.post("/api/v1/agents", headers=media, json=payload)
        assert r.status_code == 201, r.text
        agent = r.json()["data"]["agentId"]
        headers = {"X-Agent-Id": agent}
        run = await client.post("/api/v1/runs", headers=headers, json=message("retained", "first"))
        assert '"RUN_FINISHED"' in run.text
    url = f"/api/v1/agents/{agent}/load"
    for i in (1, 2):
        model = ScriptedModel(responses=[AIMessage(content="done")])
        async with host(home, model=model) as client:
            assert (await client.post(url)).status_code == 200
            run = await client.post(
                "/api/v1/runs", headers=headers, json=message("retained", f"again-{i}")
            )
            assert '"RUN_FINISHED"' in run.text
            assert "Speak English." in model.requests[0][0].text
            assert any(m.text == "first" for m in model.requests[0])
    package = home / "instances" / agent / "registration.v5.json"
    package.write_text(package.read_text().replace("English", "changed"))
    async with host(home) as client:
        assert (await client.post(url)).status_code == 409
    assert (root / ".plugin.yaml").read_text() == declaration


async def test_registration_bundle_cannot_replay_a_plain_yaml_instance(plugin_instance_home):
    home = plugin_instance_home
    async with host(home) as client:
        created = await create(client, "report")
        assert created.status_code == 201, created.text
        agent = created.json()["data"]["agentId"]

    instance = home / "instances" / agent
    replay = f"agentId: {agent}\n{(instance / 'config.yaml').read_text()}"
    declaration = (home / "plugins/report/.plugin.yaml").read_text()
    payload = {
        "yaml": replay,
        "instance_manifests": {"report": declaration + "params: {language: English}\n"},
    }
    async with host(home) as client:
        response = await client.post(
            "/api/v1/agents",
            headers={"Content-Type": "application/vnd.datagallery.agent-bundle+json"},
            json=payload,
        )
        assert response.status_code == 409
        assert (await client.get(f"/api/v1/agents/{agent}")).json()["data"]["status"] == "unloaded"
        restored = await client.post("/api/v1/agents", content=replay, headers=YAML_HEADERS)
        assert restored.status_code == 200, restored.text
    assert not (instance / "registration.v5.json").exists()
