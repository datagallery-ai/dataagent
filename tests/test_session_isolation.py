"""Acceptance checks for native tools and per-session resource organization."""

import json
import shlex
import sys

import pytest
from conftest import ScriptedModel, call
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from dataagent.assembly.graph import build_graph
from dataagent.assembly.session_middleware import SessionFilesystemMiddleware
from dataagent.bootstrap import LaunchOptions, prepare_runtime
from dataagent.bootstrap.paths import ensure_session
from dataagent.core.backends import CompositeBackend, FilesystemBackend, LocalShellBackend
from dataagent.core.backends.protocol import PERMISSION_DENIED, WriteResult
from dataagent.core.graph import create_deep_agent
from dataagent.extensions.filesystem_backend import build_filesystem_backend


def runtime_for(tmp_path, *workspaces, user_id="default", session_id=None, extra=None):
    path = tmp_path / f"config-{user_id}.yaml"
    body = {
        "models": {
            "primary": {
                "name": "test-model",
                "base_url": "https://example.invalid/v1",
                "api_key": "test-secret",
            }
        },
    }
    if extra:
        body.update(extra)
    if workspaces:
        body.setdefault("dataagent", {})["input_workspaces"] = [
            {"name": f"workspace-{index}", "path": str(path)}
            for index, path in enumerate(workspaces)
        ]
    path.write_text(json.dumps(body))
    return prepare_runtime(
        LaunchOptions(
            cwd=tmp_path,
            user_id=user_id,
            session_id=session_id,
            config=path,
        )
    )


async def test_file_mutations_respect_routed_and_default_backend_paths(tmp_path):
    runtime = runtime_for(tmp_path)
    session = runtime.paths.for_session("routed")
    output = session.outputs
    mounted = tmp_path / "mounted"
    backend = CompositeBackend(
        default=build_filesystem_backend(runtime, session).default,
        routes={"/mount": FilesystemBackend(root_dir=mounted, virtual_mode=True)},
    )
    model = ScriptedModel(
        responses=[
            call("write_file", {"file_path": "mount/record.txt", "content": "local to the mount"}),
            call("write_file", {"file_path": "relative.txt", "content": "rejected"}),
            call("write_file", {"file_path": str(output / "output.txt"), "content": "absolute"}),
            call("delete", {"file_path": "mount/record.txt"}),
            AIMessage(content="done"),
        ]
    )
    graph = create_deep_agent(
        model=model, backend=backend, middleware=[SessionFilesystemMiddleware(backend=backend)]
    )
    result = await graph.ainvoke({"messages": [HumanMessage(content="Save and clean up.")]})
    replies = [item for item in result["messages"] if isinstance(item, ToolMessage)]
    assert [reply.status for reply in replies] == ["success", "error", "success", "success"]
    assert "requires an absolute path" in replies[1].text
    assert (output / "output.txt").read_text() == "absolute"
    assert not (mounted / "record.txt").exists()


def _cmd_quote(value: str) -> str:
    """Double-quote a path/command token for cmd.exe (shlex.quote uses single quotes)."""
    return '"' + str(value).replace('"', '""') + '"'


def _system_text(content) -> str:
    """Flatten system message content whether it is a string or text blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                parts.append(str(block.get("text", "")))
            else:
                parts.append(str(block))
        return "\n".join(parts)
    return str(content)


def test_home_is_working_root_without_synthetic_input_workspaces(tmp_path):
    default = runtime_for(tmp_path)
    alice = runtime_for(tmp_path, user_id="alice")
    assert default.paths.home == alice.paths.home == tmp_path / "home"
    assert default.paths.workspaces == alice.paths.workspaces == ()
    assert not (tmp_path / "home/workspaces").exists()
    opened, inputs = default.paths.open_session("empty-inputs", create=True)
    assert inputs == ()
    assert runtime_for(tmp_path, session_id="empty-inputs").paths.workspaces == ()
    assert opened.outputs == default.paths.home / "outputs/default/empty-inputs"


def test_explicit_workspace_does_not_create_profile_default(tmp_path):
    source = tmp_path / "input"
    source.mkdir()
    runtime = runtime_for(tmp_path, source, user_id="alice")
    assert runtime.paths.workspaces[0].path == source
    assert not (runtime.paths.home / "workspaces/alice").exists()


def test_resume_keeps_legacy_default_without_creating_new_one(tmp_path):
    legacy = tmp_path / "home/workspace"
    legacy.mkdir(parents=True)
    original = runtime_for(tmp_path, legacy)
    original.paths.open_session("existing", create=True)
    resumed = runtime_for(tmp_path, session_id="existing")
    assert resumed.paths.open_session("existing", create=False)[1][0].path == legacy
    assert not (resumed.paths.home / "workspaces/default").exists()


def tool_text(result, name):
    return "\n".join(
        str(message.content)
        for message in result["messages"]
        if isinstance(message, ToolMessage) and message.name == name
    )


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_write_file_requires_an_absolute_host_path(tmp_path, monkeypatch, asynchronous):
    runtime = runtime_for(tmp_path)
    session = runtime.paths.for_session("absolute-write")
    backend = build_filesystem_backend(runtime, session)
    attempted = []

    def record_write(path, _content):
        attempted.append(path)
        return WriteResult(path=path)

    monkeypatch.setattr(backend.default, "write", record_write)
    monkeypatch.setattr(
        "dataagent.assembly.graph.build_filesystem_backend", lambda *_a, **_kw: backend
    )
    model = ScriptedModel(
        responses=[
            call("write_file", {"file_path": "report.txt", "content": "report"}),
            AIMessage(content="done"),
        ]
    )
    graph = build_graph(runtime, model=model, session=session)
    state = {"messages": [HumanMessage(content="Save a report")]}
    result = await graph.ainvoke(state) if asynchronous else graph.invoke(state)

    (reply,) = [item for item in result["messages"] if isinstance(item, ToolMessage)]
    assert reply.status == "error"
    assert "absolute path" in reply.text
    assert session.outputs.as_posix() in reply.text
    assert attempted == []


async def test_file_mutations_use_the_bound_output_directory(tmp_path):
    runtime = runtime_for(tmp_path)
    session = runtime.paths.for_session("bound-write")
    adjacent = session.outputs.with_name("bound-write-neighbor")
    adjacent.mkdir(parents=True)
    previous = adjacent / "existing.txt"
    previous.write_text("original", encoding="utf-8")
    model = ScriptedModel(
        responses=[
            call("write_file", {"file_path": str(adjacent / "new.txt"), "content": "wrong output"}),
            call(
                "edit_file",
                {"file_path": str(previous), "old_string": "original", "new_string": "changed"},
            ),
            call("delete", {"file_path": str(previous)}),
            call("delete", {"file_path": str(session.outputs)}),
            call(
                "write_file",
                {"file_path": str(session.outputs / "nested/report.txt"), "content": "report"},
            ),
            call(
                "edit_file",
                {
                    "file_path": str(session.outputs / "nested/report.txt"),
                    "old_string": "report",
                    "new_string": "revised",
                },
            ),
            AIMessage(content="done"),
        ]
    )
    graph = build_graph(runtime, model=model, session=session)
    result = await graph.ainvoke({"messages": [HumanMessage(content="Save a report")]})

    replies = [item for item in result["messages"] if isinstance(item, ToolMessage)]
    assert [reply.status for reply in replies] == ["error"] * 4 + ["success"] * 2
    assert all("session output directory" in reply.text for reply in replies[:4])
    assert previous.read_text(encoding="utf-8") == "original"
    assert not (adjacent / "new.txt").exists()
    assert (session.outputs / "nested/report.txt").read_text(encoding="utf-8") == "revised"


async def test_file_writes_check_the_resolved_destination(tmp_path):
    external = tmp_path / "other-output"
    external.mkdir()
    runtime = runtime_for(tmp_path)
    session, _ = runtime.paths.open_session("linked-output", create=True)
    linked = session.outputs / "linked"
    try:
        linked.symlink_to(external, target_is_directory=True)
    except OSError as exc:
        if sys.platform != "win32":
            raise
        pytest.skip(f"Creating directory symlinks is unavailable: {exc}")
    model = ScriptedModel(
        responses=[
            call("write_file", {"file_path": str(linked / "report.txt"), "content": "report"}),
            AIMessage(content="done"),
        ]
    )
    graph = build_graph(runtime, model=model, session=session)
    result = await graph.ainvoke({"messages": [HumanMessage(content="Save a report")]})

    (reply,) = [item for item in result["messages"] if isinstance(item, ToolMessage)]
    assert reply.status == "error"
    assert "session output directory" in reply.text
    assert not (external / "report.txt").exists()


@pytest.mark.parametrize("declares_delivery", [False, True])
async def test_manifest_delivery_scope_uses_the_role_parameter(
    tmp_path, monkeypatch, declares_delivery
):
    from test_multi_agent_api import create, host, message

    monkeypatch.setenv("TEST_MODEL_KEY", "test-key")
    home = tmp_path / "home"
    package = home / "plugins" / "report"
    package.mkdir(parents=True)
    delivery = tmp_path / "delivery" / "report.txt"
    reference = tmp_path / "reference" / "report.txt"
    reference.parent.mkdir()
    (package / ".plugin.yaml").write_text(
        json.dumps(
            {
                "id": "report",
                "system_prompt_file": "role.md",
                "params": {
                    "delivery_dir": str(delivery.parent),
                    "reference_dir": str(reference.parent),
                },
            }
        ),
        encoding="utf-8",
    )
    role = "Read reports from ${params.reference_dir}."
    if declares_delivery:
        role += " Save the finished report to ${params.delivery_dir}."
    (package / "role.md").write_text(role, encoding="utf-8")

    model = ScriptedModel(
        responses=[
            call("write_file", {"file_path": str(delivery), "content": "finished"}),
            call("write_file", {"file_path": str(reference), "content": "reference"}),
            call(
                "edit_file",
                {"file_path": str(delivery), "old_string": "finished", "new_string": "changed"},
            ),
            call("delete", {"file_path": str(delivery)}),
            AIMessage(content="done"),
        ]
    )
    async with host(home, model=model) as client:
        response = await create(client, "report")
        assert response.status_code == 201, response.text
        agent_id = response.json()["data"]["agentId"]
        run = await client.post(
            "/api/v1/runs",
            json=message("report", "Deliver the report"),
            headers={"X-Agent-Id": agent_id},
        )
        assert '"RUN_FINISHED"' in run.text, run.text

    replies = [item for item in model.requests[-1] if isinstance(item, ToolMessage)]
    first_status = "success" if declares_delivery else "error"
    assert [item.status for item in replies] == [first_status, "error", "error", "error"]
    assert not reference.exists()
    if declares_delivery:
        assert delivery.read_text(encoding="utf-8") == "finished"
    else:
        assert not delivery.exists()


async def test_native_file_tools_and_shell_can_read_inputs(tmp_path):
    left, right = tmp_path / "left", tmp_path / "right"
    left.mkdir()
    right.mkdir()
    (left / "orders.csv").write_text("orders")
    (right / "customers.csv").write_text("customers")
    runtime = runtime_for(tmp_path, left, right)
    model = ScriptedModel(
        responses=[
            call("read_file", {"file_path": str(left / "orders.csv")}),
            call("read_file", {"file_path": str(right / "customers.csv")}),
            call(
                "edit_file",
                {
                    "file_path": str(left / "orders.csv"),
                    "old_string": "orders",
                    "new_string": "changed",
                },
            ),
            call("execute", {"command": f"cat {shlex.quote(str(right / 'customers.csv'))}"}),
            AIMessage(content="done"),
        ]
    )
    result = await build_graph(
        runtime, model=model, session=runtime.paths.for_session("sess-a")
    ).ainvoke(
        {
            "messages": [HumanMessage(content="read both inputs")],
        }
    )
    text = tool_text(result, "read_file")
    assert "orders" in text and "customers" in text
    assert all(
        message.status == "success"
        for message in result["messages"]
        if isinstance(message, ToolMessage) and message.name == "read_file"
    )
    assert "customers" in tool_text(result, "execute")
    assert (left / "orders.csv").read_text() == "orders"
    edit = next(message for message in result["messages"] if message.name == "edit_file")
    assert edit.status == "error"


async def test_session_outputs_have_separate_cwd_not_access_isolation(tmp_path):
    source = tmp_path / "input"
    source.mkdir()
    (source / "orders.csv").write_text("orders")
    runtime = runtime_for(tmp_path, source)
    first = runtime.paths.for_session("sess-a")
    second = runtime.paths.for_session("sess-b")
    model = ScriptedModel(
        responses=[
            call(
                "write_file", {"file_path": str(first.outputs / "result.csv"), "content": "from-a"}
            ),
            call("execute", {"command": "printf extra >> result.csv"}),
            AIMessage(content="wrote"),
        ]
    )
    await build_graph(runtime, model=model, session=first).ainvoke(
        {
            "messages": [HumanMessage(content="write")],
        }
    )
    assert (first.outputs / "result.csv").read_text() == "from-aextra"
    other = ScriptedModel(
        responses=[
            call("read_file", {"file_path": str(second.outputs / "result.csv")}),
            call("read_file", {"file_path": str(first.outputs / "result.csv")}),
            call("execute", {"command": "ls"}),
            call("execute", {"command": f"cat {first.outputs / 'result.csv'}"}),
            AIMessage(content="checked"),
        ]
    )
    result = await build_graph(runtime, model=other, session=second).ainvoke(
        {
            "messages": [HumanMessage(content="look")],
        }
    )
    assert "from-a" in tool_text(result, "read_file")
    assert "from-a" in tool_text(result, "execute")
    assert not (second.outputs / "result.csv").exists()


@pytest.mark.parametrize("child", [False, True])
async def test_file_tools_and_shell_share_real_paths(tmp_path, child, common_plugin):
    root = tmp_path / "中文 space {data}[1]"
    root.mkdir()
    runtime = runtime_for(tmp_path, root, extra={"plugins": {"enabled": ["common"]}})
    session = runtime.paths.for_session("same-path")
    output = session.outputs / "自我介绍 [1].md"
    if sys.platform == "win32":
        # cmd.exe: count/append via Python so paths with spaces stay valid.
        py = _cmd_quote(sys.executable)
        out = str(output)
        command = (
            f"{py} -c \"print(len(open(r'{out}', encoding='utf-8').read()))\" "
            f"&& {py} -c \"open(r'{out}', 'a', encoding='utf-8').write('shell')\""
        )
    else:
        command = f"wc -m {shlex.quote(str(output))} && printf shell >> {shlex.quote(str(output))}"
    responses = [
        call("write_file", {"file_path": str(output), "content": "hello"}),
        call("execute", {"command": command}),
        call("read_file", {"file_path": str(output)}),
        AIMessage(content="verified"),
    ]
    if child:
        responses = [
            call(
                "task",
                {"subagent_type": "general-purpose", "description": "Write and verify a file"},
            ),
            *responses,
            AIMessage(content="done"),
        ]
    model = ScriptedModel(responses=responses)
    await build_graph(runtime, model=model, session=session).ainvoke(
        {
            "messages": [HumanMessage(content="Write and verify a file")],
        }
    )
    assert output.read_text() == "helloshell"
    messages = [
        message
        for request in model.requests
        for message in request
        if isinstance(message, ToolMessage)
    ]
    assert any(
        message.name == "read_file" and "helloshell" in str(message.content) for message in messages
    )
    assert any(message.name == "execute" and "5" in str(message.content) for message in messages)
    assert all(
        message.artifact["exit_code"] == 0 for message in messages if message.name == "execute"
    )
    for request in model.requests:
        prompt = "\n".join(
            _system_text(message.content) for message in request if message.type == "system"
        )
        assert str(session.outputs) in prompt
        assert str(root) in prompt
        assert "/workspace/<n>" not in prompt and "under /output" not in prompt
        if sys.platform == "win32":
            assert "cmd.exe" in prompt


def test_backend_keeps_native_reads_and_scopes_file_mutations(tmp_path):
    source = tmp_path / "input"
    source.mkdir()
    (source / "input.txt").write_text("input-evidence")
    runtime = runtime_for(tmp_path, source)
    session = runtime.paths.for_session("one")
    backend = build_filesystem_backend(runtime, session)
    other = runtime.paths.for_session("two")
    ensure_session(runtime.paths.home, other)
    evidence = other.outputs / "evidence.txt"
    evidence.write_text("other-session-evidence")
    assert isinstance(backend.default, LocalShellBackend)
    assert backend.routes == {}
    assert backend.default.virtual_mode is False
    assert backend.default.cwd == session.outputs
    # Regression: listing the session parent no longer raises Read access denied.
    assert backend.ls(str(session.root)).error is None
    assert backend.write("relative.txt", "relative-evidence").error is None
    assert (session.outputs / "relative.txt").read_text() == "relative-evidence"
    assert any(
        item["path"] == str(session.outputs / "relative.txt")
        for item in backend.glob("*.txt").matches
    )
    assert backend.read(str(evidence)).error is None
    assert backend.read(str(tmp_path / "config-default.yaml")).error is None
    assert backend.edit(str(source / "input.txt"), "input", "changed").error
    assert backend.delete(str(source / "input.txt")).error
    assert (source / "input.txt").read_text() == "input-evidence"
    external = source / "uploaded.txt"
    assert backend.upload_files([(str(external), b"uploaded")])[0].error == PERMISSION_DENIED
    assert not external.exists()

    uploaded = str(session.outputs / "uploaded.txt")
    assert backend.upload_files([(uploaded, b"uploaded")])[0].error is None
    assert backend.download_files([uploaded])[0].content == b"uploaded"
    assert any(item["path"] == uploaded for item in backend.ls(str(session.outputs)).entries)
    assert any(item["path"] == uploaded for item in backend.glob("*.txt").matches)
    assert backend.grep("uploaded", str(session.outputs)).matches
    assert backend.delete(uploaded).error is None
    assert not (session.outputs / "uploaded.txt").exists()


def test_profiles_do_not_share_session_directories(tmp_path):
    source = tmp_path / "input"
    source.mkdir()
    first = runtime_for(tmp_path, source, user_id="alpha")
    opened, workspaces = first.paths.open_session("sess-a", create=True)
    (opened.outputs / "result.csv").write_text("alpha")
    second = runtime_for(tmp_path, source, user_id="beta")
    assert second.paths.for_session("sess-a").root != opened.root
    assert not second.paths.for_session("sess-a").outputs.exists()
    assert workspaces == first.paths.workspaces


def test_resume_keeps_the_saved_workspace_binding(tmp_path):
    source, other = tmp_path / "input", tmp_path / "other"
    source.mkdir()
    other.mkdir()
    runtime = runtime_for(tmp_path, source)
    runtime.paths.open_session("sess-a", create=True)
    resumed = runtime_for(tmp_path, other, session_id="sess-a")
    assert resumed.paths.open_session("sess-a", create=False)[1] == runtime.paths.workspaces
    assert resumed.paths.open_session("new-session", create=True)[1][0].path == other
    with pytest.raises(ValueError, match="does not belong to user"):
        runtime_for(tmp_path, source, session_id="missing")
    with pytest.raises(ValueError, match="does not belong to user"):
        runtime_for(tmp_path, source, user_id="beta", session_id="sess-a")


def test_native_shell_can_cd_to_absolute_output_and_share_file_paths(tmp_path, monkeypatch):
    source = tmp_path / "中文 input space"
    source.mkdir()
    (source / "input.txt").write_text("input-evidence")
    monkeypatch.setenv("DATAAGENT_SHELL_TEST", "inherited")
    runtime = runtime_for(tmp_path, source)
    session = runtime.paths.for_session("native-shell")
    backend = build_filesystem_backend(runtime, session)
    assert type(backend.default).execute is LocalShellBackend.execute
    if sys.platform == "win32":
        cwd_probe = "cd"
        assert str(session.outputs) in backend.execute(cwd_probe).output
    else:
        assert backend.execute("pwd").output.strip() == str(session.outputs)
    assert backend.write(str(session.outputs / "result.txt"), "file-evidence").error is None
    if sys.platform == "win32":
        py = _cmd_quote(sys.executable)
        input_file = str(source / "input.txt")
        result = backend.execute(
            f"cd /d {_cmd_quote(str(session.outputs))} && "
            f"{py} -c \"print(open(r'{input_file}', encoding='utf-8').read(), end='')\" && "
            f"{py} -c \"print(open('result.txt', encoding='utf-8').read(), end='')\" && "
            f"{py} -c \"import os; open('result.txt','a',encoding='utf-8').write(os.environ['DATAAGENT_SHELL_TEST'])\"",
        )
    else:
        result = backend.execute(
            f"cd {shlex.quote(str(session.outputs))} && "
            f"cat {shlex.quote(str(source / 'input.txt'))} && "
            'cat result.txt && printf "%s" "$DATAAGENT_SHELL_TEST" >> result.txt',
        )
    assert result.exit_code == 0
    assert "input-evidence" in result.output and "file-evidence" in result.output
    assert "file-evidenceinherited" in str(backend.read(str(session.outputs / "result.txt")))
    assert backend.ls(str(session.root)).error is None


def test_native_shell_preserves_error_timeout_and_truncation_results(tmp_path):
    runtime = runtime_for(
        tmp_path,
        extra={
            "server": {"run_timeout_seconds": 60},
        },
    )
    session = runtime.paths.for_session("shell-results")
    backend = build_filesystem_backend(runtime, session)
    if sys.platform == "win32":
        result = backend.execute("echo problem 1>&2 & exit /b 7")
    else:
        result = backend.execute("printf problem >&2; exit 7")
    assert result.exit_code == 7
    assert "[stderr] problem" in result.output
    assert not result.truncated
    assert backend.execute("").exit_code == 1
    python = _cmd_quote(sys.executable) if sys.platform == "win32" else shlex.quote(sys.executable)
    result = backend.execute(f'{python} -c "import time; time.sleep(0.2)"', timeout=0.01)
    assert result.exit_code == 124 and "timed out" in result.output
    assert backend.default._default_timeout == 120
    result = backend.execute(f'{python} -c "print(chr(120) * 100001)"')
    assert result.exit_code == 0 and result.truncated
