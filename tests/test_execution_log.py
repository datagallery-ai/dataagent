"""Agent DEBUG events use the same native runs as the SDK and server."""

import json
import logging
from dataclasses import replace
from uuid import uuid4

import pytest
from conftest import ScriptedModel, call
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.runnables import RunnableConfig, RunnableLambda
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver

from dataagent.bootstrap.runtime import PluginEntry
from dataagent.diagnostics.logging import JsonFormatter, TextFormatter
from dataagent.extensions import select_plugins
from dataagent.extensions.run_hooks import RunHook
from dataagent.extensions.tracing import LocalLangChainTracer
from dataagent.lowlevel import build_graph


def events(caplog, event):
    return [
        record.execution_event
        for record in caplog.records
        if record.name == "dataagent.execution" and record.execution_event["event"] == event
    ]


async def test_debug_execution_links_task_skill_tools_and_hooks(runtime, caplog):
    caplog.set_level(logging.DEBUG, logger="dataagent.execution")
    skill = runtime.paths.home / "plugins/common/skills/number-summary/SKILL.md"
    model = ScriptedModel(
        responses=[
            call(
                "task", {"subagent_type": "general-purpose", "description": "compute"}, "delegate"
            ),
            call("read_file", {"file_path": str(skill)}, "skill-read"),
            call("common__summarize_numbers", {"numbers": [1, 2]}, "numbers"),
            AIMessage(content="mean 1.5"),
            AIMessage(content="answer test-secret"),
        ]
    )
    graph = build_graph(runtime, model=model)
    result = await graph.ainvoke(
        {"messages": [("user", "question test-secret")]},
        config={"configurable": {"thread_id": "test-thread"}},
    )
    assert result["messages"][-1].content == "answer test-secret"
    inputs = events(caplog, "model.input")
    outputs = events(caplog, "model.output")
    assert len({item["model_call_id"] for item in inputs}) == 5
    assert [item["model_call_id"] for item in inputs] == [item["model_call_id"] for item in outputs]
    assert inputs[0]["threadId"] == "test-thread"
    assert "question [REDACTED]" in inputs[0]["message"]
    assert "answer [REDACTED]" in outputs[-1]["message"]
    assert "test-secret" not in caplog.text
    (child,) = events(caplog, "subagent.input")
    (reply,) = events(caplog, "subagent.output")
    assert child["subagent_call_id"] == reply["subagent_call_id"]
    assert child["task_call_id"] == inputs[1]["task_call_id"] == "delegate"
    assert "mean 1.5" in reply["message"]
    root_load, child_load = events(caplog, "skill.load")
    assert root_load["threadId"] == "test-thread"
    assert child_load["task_call_id"] == "delegate"
    assert "number-summary" in child_load["message"]
    (read,) = events(caplog, "skill.read")
    assert read["skill"] == "number-summary" and read["status"] == "success"
    assert read["tool_call_id"] == "skill-read"
    assert read["resource_type"] == "instruction"
    assert "[skill resource: number-summary/SKILL.md," in inputs[2]["message"]
    assert "# Number summary" not in caplog.text
    tool_input = next(e for e in events(caplog, "tool.input") if e["tool_call_id"] == "numbers")
    assert '"numbers":[1,2]' in tool_input["message"]
    output = next(e for e in events(caplog, "tool.output") if e["tool_call_id"] == "numbers")
    assert '"role":"tool"' in output["message"] and "mean" in output["message"]
    assert int(output["duration_ms"]) >= 0
    assert any(
        e["hook"] == "before_tool" and e.get("tool_call_id") == "numbers"
        for e in events(caplog, "hook.start")
    )
    assert len(events(caplog, "hook.start")) == len(events(caplog, "hook.end"))


async def test_debug_model_inside_tool_and_failure(tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="dataagent.execution")
    model = ScriptedModel(responses=[AIMessage(content="nested reply")])
    nested = RunnableLambda(lambda value: value) | model.bind(temperature=0.3)

    @tool
    async def lookup(text: str, config: RunnableConfig) -> str:
        """Invoke a model behind an intermediate chain."""
        return (await nested.ainvoke(text, config=config)).text

    tracer = LocalLangChainTracer(tmp_path)
    config = {"callbacks": [tracer]}
    assert await lookup.ainvoke({"text": "nested input"}, config) == "nested reply"
    with pytest.raises(RuntimeError, match="ran out"):
        await lookup.ainvoke({"text": "try again"}, config)
    first, second = events(caplog, "model.input")
    assert first["tool_call_id"] == events(caplog, "tool.input")[0]["tool_call_id"]
    assert '"temperature":0.3' in first["message"]
    assert "nested reply" in events(caplog, "model.output")[0]["message"]
    assert events(caplog, "model.error")[0]["model_call_id"] == second["model_call_id"]
    assert events(caplog, "tool.error")[0]["tool_call_id"] == second["tool_call_id"]


@pytest.mark.parametrize("event", ["tool.error", "tool.output"])
async def test_tool_logs_redact_credentials_escaped_by_langchain(tmp_path, caplog, event):
    caplog.set_level(logging.DEBUG, logger="dataagent.execution")
    secret = "private-prefix\\private-suffix'\"\n尾部"

    @tool
    def echo(label: str) -> dict:
        """Return a dictionary or raise with the supplied label."""
        if event == "tool.error":
            raise ValueError(f"failed for {label}")
        return {"label": label}

    tracer = LocalLangChainTracer(tmp_path, secrets=(secret,))
    request = call("echo", {"label": secret}).tool_calls[0]
    config = {"callbacks": [tracer]}
    if event == "tool.error":
        with pytest.raises(ValueError) as exc:
            await echo.ainvoke(request, config)
        assert str(exc.value) == f"failed for {secret}"
    else:
        result = await echo.ainvoke(request, config)
        assert json.loads(result.content) == {"label": secret}

    for phase in ("tool.input", event):
        (entry,) = events(caplog, phase)
        assert "[REDACTED]" in entry["message"]
        assert "private-prefix" not in entry["message"]
        assert "private-suffix" not in entry["message"]
    assert "private-prefix" not in caplog.text


async def test_execution_preview_bounds_media_secrets_and_multibyte_text(runtime, caplog):
    caplog.set_level(logging.DEBUG, logger="dataagent.execution")
    model = ScriptedModel(responses=[AIMessage(content="done")])
    content = [
        {"type": "text", "text": "hello\ntest-secret"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,PRIVATE"}},
        {"type": "chart", "series": [{"data": ["PRIVATE"]}]},
        {"type": "text", "text": "🌐" * 2000},
        {"type": "text", "text": "中文" * 1200},
        {"type": "text", "text": "例" * 1200},
    ]
    await build_graph(runtime, model=model).ainvoke({"messages": [HumanMessage(content=content)]})
    (record,) = [
        r for r in caplog.records if getattr(r, "execution_event", {}).get("event") == "model.input"
    ]
    captured = JsonFormatter().format(record)
    assert json.loads(captured)["event"] == "model.input"
    for line in (captured, TextFormatter().format(record), record.getMessage()):
        assert len(line.encode()) + 1 <= 4096
        assert len(line.splitlines()) == 1
        assert "[truncated]" in line and "[REDACTED]" in line
        assert "[chart]" in line and "[image_url]" in line
        assert "PRIVATE" not in line and "test-secret" not in line


async def test_run_hook_debug_is_opt_in_and_preserves_errors(caplog):
    async def fail(value, runtime, *, params):
        raise ValueError("private details")

    hook = RunHook("before_run", fail, {}, None)
    for level in (logging.INFO, logging.DEBUG):
        caplog.set_level(level, logger="dataagent.execution")
        with pytest.raises(ValueError, match="private details"):
            await hook.ainvoke({})
        assert len(events(caplog, "hook.error")) == int(level == logging.DEBUG)
    assert "private details" not in caplog.text


async def test_tool_parameters_in_file_are_redacted_before_shortening(tmp_path, caplog):
    from dataagent.diagnostics.logging import PrivateRotatingFileHandler

    @tool
    def report(password: str, label: str, count: int) -> str:
        """Return a chart with a private data series."""
        return '{"series":[{"data":["private-series"]}]}'

    logger = logging.getLogger("dataagent.execution")
    caplog.set_level(logging.DEBUG, logger=logger.name)
    directory = tmp_path / "backend"
    directory.mkdir()
    writer = PrivateRotatingFileHandler(directory, 100_000, 200_000)
    writer.setFormatter(TextFormatter())
    logger.addHandler(writer)
    try:
        tracer = LocalLangChainTracer(tmp_path, secrets=("configured-key",))
        await report.ainvoke(
            {"password": "sensitive", "label": "测" * 508 + "configured-key", "count": 10},
            config={"callbacks": [tracer]},
        )
    finally:
        logger.removeHandler(writer)
        writer.close()
    (file,) = directory.glob("backend_*.log")
    lines = file.read_text().splitlines()
    assert len(lines) == 2
    assert "event=tool.input" in lines[0] and '"password":"[REDACTED]"' in lines[0]
    assert "event=tool.output" in lines[1] and "[media]" in lines[1]
    assert all(len(line.encode()) < 4096 for line in lines)
    for value in ("sensitive", "conf", "private-series"):
        assert value not in file.read_text()


async def test_skill_load_only_on_initial_discovery_and_refresh(runtime, caplog):
    caplog.set_level(logging.DEBUG, logger="dataagent.execution")
    saver = InMemorySaver()
    model = ScriptedModel(responses=[AIMessage(content="done")] * 3)
    config = {"configurable": {"thread_id": "skill-test"}}
    for revision, turns in (("initial", 2), ("updated", 1)):
        graph = build_graph(runtime, model=model, checkpointer=saver, extension_revision=revision)
        for _ in range(turns):
            await graph.ainvoke({"messages": [("user", "hello")]}, config)
        assert len(events(caplog, "skill.load")) == (1 if revision == "initial" else 2)
    for load in events(caplog, "skill.load"):
        assert load["status"] == "success" and load["error_count"] == "0"
        assert int(load["count"]) > 0 and int(load["duration_ms"]) >= 0
        assert "number-summary" in load["message"]
        assert "description" not in load["message"]
    assert not events(caplog, "skill.read")


async def test_skill_load_reports_source_failure(runtime, caplog, monkeypatch):
    async def failed_listing(backend, source_path):
        return [], "source unavailable"

    monkeypatch.setattr(
        "dataagent.core.middleware.skills._alist_skills_with_errors", failed_listing
    )
    caplog.set_level(logging.DEBUG, logger="dataagent.execution")
    graph = build_graph(runtime, model=ScriptedModel(responses=[AIMessage(content="done")]))
    await graph.ainvoke({"messages": [("user", "hello")]})
    (load,) = events(caplog, "skill.load")
    assert load["status"] == "error" and int(load["error_count"]) > 0
    assert load["count"] == "0"


async def test_skill_resource_previews_survive_parallel_reads_and_resume(runtime, caplog):
    caplog.set_level(logging.DEBUG, logger="dataagent.execution")
    root = runtime.paths.home / "plugins/common/skills/number-summary"
    resources = {
        "references/sql/rules.md": "reference",
        "scripts/check.py": "script",
        "assets/sample.json": "asset",
        "notes.txt": "other",
    }
    calls = []
    for relative, kind in resources.items():
        path = root / relative
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(f"document-body-{kind}")
        calls.append(call("read_file", {"file_path": str(path)}, kind).tool_calls[0])
    model = ScriptedModel(
        responses=[
            AIMessage(content="", tool_calls=calls),
            AIMessage(content="done"),
            AIMessage(content="resumed"),
        ]
    )
    graph = build_graph(runtime, model=model, checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "resource-test"}}
    await graph.ainvoke({"messages": [("user", "read")]}, config)
    await graph.ainvoke({"messages": [("user", "continue")]}, config)
    reads = events(caplog, "skill.read")
    assert len(reads) == len(resources)
    assert {e["resource_type"] for e in reads} == set(resources.values())
    outputs = {e["tool_call_id"]: e["message"] for e in events(caplog, "tool.output")}
    for relative, kind in resources.items():
        assert f"[skill resource: number-summary/{relative}," in outputs[kind]
        assert any(f"document-body-{kind}" in str(m.content) for m in model.requests[1])
    assert "document-body-" not in caplog.text
    for item in events(caplog, "model.input")[1:]:
        assert "[skill resource: number-summary/" in item["message"]


@pytest.mark.parametrize(
    "entry_kind,revision", [("native", None), ("manifest", None), ("manifest", "initial")]
)
@pytest.mark.parametrize("prefix", ["/", "", "//"])
async def test_skill_reference_is_only_visible_to_model(
    runtime, caplog, entry_kind, revision, prefix
):
    caplog.set_level(logging.DEBUG, logger="dataagent.execution")
    ((root, spec),) = select_plugins(runtime.settings.plugins, runtime.extensions.plugin_roots)
    if entry_kind == "manifest":
        runtime = replace(runtime, plugin_entry=PluginEntry(root, spec, "manifest"))
    path = root / "skills/number-summary/references/rules.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text("private-reference-body")
    raw = path.as_posix()
    if prefix != "/":
        if path.drive:
            pytest.skip("Drive and UNC paths are already absolute")
        raw = prefix + raw.removeprefix("/")
    model = ScriptedModel(
        responses=[
            call("read_file", {"file_path": raw}, "read-rules"),
            AIMessage(content="done"),
        ]
    )
    graph = build_graph(runtime, model=model, extension_revision=revision)
    await graph.ainvoke({"messages": [("user", "read the reference")]})

    assert any("private-reference-body" in str(m.content) for m in model.requests[1])
    assert "private-reference-body" not in caplog.text
    (read,) = events(caplog, "skill.read")
    assert read["skill"] == "number-summary" and read["resource_type"] == "reference"
    assert read["tool_call_id"] == "read-rules" and read["status"] == "success"
    assert read["message"] == 'path="references/rules.md"'
    (output,) = events(caplog, "tool.output")
    summary = "[skill resource: number-summary/references/rules.md,"
    assert summary in output["message"]
    assert summary in events(caplog, "model.input")[1]["message"]


async def test_read_file_outside_skill_keeps_preview(runtime, caplog):
    caplog.set_level(logging.DEBUG, logger="dataagent.execution")
    ordinary = runtime.paths.home / "plugins/common/skills/number-summary-other/notes.txt"
    ordinary.parent.mkdir()
    ordinary.write_text("ordinary preview")
    model = ScriptedModel(
        responses=[call("read_file", {"file_path": str(ordinary)}), AIMessage(content="done")]
    )
    await build_graph(runtime, model=model).ainvoke({"messages": [("user", "read")]})
    assert not events(caplog, "skill.read")
    assert "ordinary preview" in events(caplog, "tool.output")[0]["message"]
    assert "ordinary preview" in events(caplog, "model.input")[-1]["message"]


@pytest.mark.parametrize(
    ("setting", "maximum"), [("1024", 1024), ("4KB", 4096), (" 20 kb ", 20_480)]
)
def test_execution_limit_uses_available_utf8_bytes(monkeypatch, caplog, setting, maximum):
    from dataagent.extensions.execution_log import _emit

    monkeypatch.setenv("DATAAGENT_EXECUTION_LOG_MAX_SIZE", setting)
    caplog.set_level(logging.DEBUG, logger="dataagent.execution")
    _emit("tool.output", {"tool_call_id": "call-1"}, {"result": "内容🌐" * 100_000})
    (record,) = caplog.records
    captured = JsonFormatter().format(record)
    assert json.loads(captured)["tool_call_id"] == "call-1"
    for value in (record.getMessage(), TextFormatter().format(record), captured):
        assert maximum - 3 <= len(value.encode()) + 1 <= maximum
        assert "内容🌐" in value and "[truncated]" in value
        assert "\ufffd" not in value and "\n" not in value
    ordinary = logging.LogRecord("ordinary", logging.DEBUG, "", 1, "文" * maximum, (), None)
    assert TextFormatter().format(ordinary).endswith("文" * maximum)


@pytest.mark.parametrize("maximum", [79, 128, 256])
def test_execution_capture_bounds_oversized_json_header(monkeypatch, caplog, maximum):
    from dataagent.extensions.execution_log import _emit

    monkeypatch.setenv("DATAAGENT_EXECUTION_LOG_MAX_SIZE", str(maximum))
    caplog.set_level(logging.DEBUG, logger="dataagent.execution")
    ids = {k: str(uuid4()) for k in ("threadId", "runId", "parentId", "model_call_id")}
    _emit("model.input", {**ids, "model": "模型🌐" * 60}, {"text": '内容"🌐' * 100})
    (record,) = caplog.records
    line = JsonFormatter().format(record) + "\n"
    assert len(line.encode()) <= maximum
    captured = json.loads(line)
    assert captured["level"] == "DEBUG" and captured["component"] == "dataagent.execution"
    assert captured["message"].endswith("…[truncated]")
    if maximum == 79:
        assert len(line.encode()) == maximum
    else:
        assert captured["event"] == "model.input"
    if maximum == 256:
        assert captured["model_call_id"] == ids["model_call_id"]
        assert captured["threadId"] == ids["threadId"]
    assert record.execution_event["parentId"] == ids["parentId"]


def test_execution_previews_bound_work_and_protect_split_credentials(monkeypatch, caplog):
    from dataagent.diagnostics import render
    from dataagent.extensions.execution_log import _emit

    monkeypatch.setenv("DATAAGENT_EXECUTION_LOG_MAX_SIZE", "1KB")
    caplog.set_level(logging.DEBUG, logger="dataagent.execution")
    original = render.redact_log_text

    def check_size(value, secrets):
        assert len(value) <= 1024
        return original(value, secrets)

    monkeypatch.setattr(render, "redact_log_text", check_size)
    secret = "private-boundary\\key'\"-" + "z" * 256
    for credential in (
        secret,
        repr(secret),
        json.dumps(secret),
        'password="private phrase ' + "a " * 500,
        "https://private:" + "a" * 500 + "@example.org",
    ):
        # Redacting a large first credential brings the raw cut into the visible preview.
        value = "sk-" + "b" * 850 + " " + credential + " extra" * 100_000
        _emit("tool.output", {}, {"result": value}, secrets=(secret,))
    records = events(caplog, "tool.output")
    assert len(records) == 5
    for item in records:
        assert "private" not in item["message"] and "phrase" not in item["message"]
        assert "[REDACTED]" in item["message"] and "[truncated]" in item["message"]


@pytest.mark.parametrize("value", ["0", "78B", "-1KB", "1.5MB", "bad"])
def test_invalid_execution_limit_is_rejected_on_startup(monkeypatch, value):
    from dataagent.diagnostics.logging import configure_logging

    monkeypatch.setenv("DATAAGENT_EXECUTION_LOG_MAX_SIZE", value)
    with pytest.raises(ValueError, match="DATAAGENT_EXECUTION_LOG_MAX_SIZE.*minimum 79B"):
        configure_logging()
