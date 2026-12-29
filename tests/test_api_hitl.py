import json
from types import SimpleNamespace

import pytest
from conftest import ScriptedModel, call
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.func import task
from langgraph.types import interrupt
from test_api import client_for, query, sse, terminal

from dataagent import read_yaml
from dataagent.bootstrap.startup import refresh_extensions
from dataagent.extensions import hitl
from dataagent.server.app import _public_hitl_history, _public_messages, _session_hitl_history


def enable_hitl(plugin, **config):
    path = plugin / ".plugin.yaml"
    spec = read_yaml(path)
    spec["hitl"] = config
    path.write_text(json.dumps(spec))


def pending_event(events):
    return next(
        e["value"] for e in events if e["type"] == "CUSTOM" and e["name"] == "human_feedback"
    )


def history_event(events):
    return next(e["value"] for e in events if e.get("name") == "hitl_history")


def test_only_saved_pauses_include_completed_tasks_in_public_history():
    record = {
        "at": "before_tool",
        "source": "external",
        "message_id": "ask",
        "question": "Proceed?",
        "answer": "yes",
    }
    writes = [{"first": record}, {"second": record}, {"auto": {**record, "source": "auto"}}]
    snapshot = SimpleNamespace(
        values={"hitl_history": {"prior": record}},
        tasks=[
            SimpleNamespace(error=None, result={"hitl_history": {"$writes": writes}}),
            SimpleNamespace(error="failed", result={"hitl_history": {"failed": record}}),
        ],
    )
    row = {"status": "waiting_for_input", "last_checkpoint_id": "saved"}
    assert [item["id"] for item in _session_hitl_history(snapshot, row)] == [
        "prior",
        "first",
        "second",
    ]
    running = _session_hitl_history(snapshot, {**row, "status": "running"})
    assert [item["id"] for item in running] == ["prior"]
    assert list(snapshot.values["hitl_history"]) == ["prior"]


def test_public_history_masks_old_records_without_changing_link_ids():
    record = {
        "at": "before_tool",
        "source": "external",
        "question": "Approve test-secret?",
        "options": ["Yes", "Bearer hidden-value"],
        "answer": "No, test-secret",
        "message_id": "ask-test-secret",
        "tool_call_id": "call-test-secret",
    }
    state = {"hitl_history": {"review": record}}
    (item,) = _public_hitl_history(state, ("test-secret",))
    assert item["question"] == "Approve [REDACTED]?"
    assert item["options"] == ["Yes", "Bearer [REDACTED]"]
    assert item["answer"] == "No, [REDACTED]"
    assert item["messageId"] == record["message_id"]
    assert item["toolCallId"] == record["tool_call_id"]
    assert record["options"] == ["Yes", "Bearer hidden-value"]


def test_history_without_message_ids_uses_delivered_and_deferred_feedback():
    record = {"source": "external", "question": "OK?", "answer": "yes"}
    state = {
        "messages": [
            AIMessage(id="plan", content=""),
            ToolMessage(id="result", tool_call_id="query", content="42"),
            HumanMessage(
                id="hitl_feedback_a", content="private", additional_kwargs={"hitl_feedback": True}
            ),
            AIMessage(id="final", content="done"),
        ],
        "hitl_feedback": {"hitl_feedback_b": "private"},
        "hitl_history": {
            "a": {**record, "at": "after_model"},
            "b": {**record, "at": "after_agent"},
        },
    }
    items = _public_hitl_history(state)
    assert [item["messageId"] for item in items] == ["plan", "final"]
    assert "private" not in json.dumps(items)


async def test_pause_restart_resume_and_replay(runtime, common_plugin):
    enable_hitl(common_plugin)
    runtime = refresh_extensions(runtime)
    model = ScriptedModel(
        responses=[
            call("request_human_feedback", {"question": "Which ID?", "options": ["user_id"]}, "ask")
        ]
    )
    async with client_for(runtime, model) as (client, app):
        events = sse(await client.post("/api/v1/runs", json=query()))
        assert terminal(events) == ["RUN_FINISHED"], events
        pending = next(
            e["value"] for e in events if e["type"] == "CUSTOM" and e["name"] == "human_feedback"
        )
        assert pending[0]["type"] == "human_feedback"
        assert events[-1]["metadata"]["status"] == "waiting_for_input"
        assert (await client.post("/api/v1/runs", json=query())).status_code == 409
    async with client_for(runtime, ScriptedModel(responses=[AIMessage(content="done")])) as (
        client,
        app,
    ):
        detail = (await client.get("/api/v1/sessions/thread-1")).json()["data"]
        assert detail["pendingInteractions"] == pending
        assert detail["hitlHistory"] == []
        body = query(messages=[], answers={pending[0]["interruptId"]: "user_id"})
        events = sse(await client.post("/api/v1/runs", json=body))
        assert terminal(events) == ["RUN_FINISHED"], events
        assert [e.get("name") or e["type"] for e in events[-4:]] == [
            "human_feedback",
            "hitl_history",
            "MESSAGES_SNAPSHOT",
            "RUN_FINISHED",
        ]
        assert sum(e.get("name") == "hitl_history" for e in events) == 1
        assert events[-1]["metadata"]["status"] == "completed"
        assert (await client.post("/api/v1/runs", json=body)).status_code == 409
        detail = (await client.get("/api/v1/sessions/thread-1")).json()["data"]
        assert detail["pendingInteractions"] == []
        assert (
            history_event(events)
            == detail["hitlHistory"]
            == [
                {
                    "id": "ask",
                    "messageId": detail["messages"][1]["id"],
                    "toolCallId": "ask",
                    "at": "model_request",
                    "question": "Which ID?",
                    "options": ["user_id"],
                    "answer": "user_id",
                }
            ]
        )


def test_legacy_tool_history_requires_an_unambiguous_result():
    record = {
        "at": "model_request",
        "tool_call_id": "call_0",
        "source": "external",
        "question": "Continue?",
        "answer": "Yes",
    }
    messages = []
    for parent in ("first", "second"):
        request = call("request_human_feedback", {"question": "Continue?"}, "call_0")
        messages.append(request.model_copy(update={"id": parent}))
        messages.append(ToolMessage(tool_call_id="call_0", content="Yes"))
    state = {"messages": messages, "hitl_history": {"call_0": record}}
    assert _public_hitl_history(state) == []

    # The second result belongs to a different interaction, even if its answer matches.
    messages[-1].artifact = {"hitl_interaction_id": "call_0:second"}
    (item,) = _public_hitl_history(state)
    assert item["messageId"] == "first"
    assert "message_id" not in record

    # If the first exchange was trimmed, its answer must not move to the second.
    assert _public_hitl_history({**state, "messages": messages[2:]}) == []


async def _save_legacy_tool_history(app, runtime):
    # Before message anchors, neither the record nor the tool result carried a link.
    thread = "thread-1"
    _, agent, _ = await app.state.agents.get(thread, create=False)
    state = await agent.graph.aget_state({"configurable": {"thread_id": thread}})
    ((identity, record),) = state.values["hitl_history"].items()
    legacy = dict(record)
    del legacy["message_id"]
    result = next(m for m in state.values["messages"] if isinstance(m, ToolMessage))
    checkpoint = await agent.graph.aupdate_state(
        state.config,
        {
            "hitl_history": {identity: legacy},
            "messages": [result.model_copy(update={"artifact": None})],
        },
    )
    await app.state.sessions.finish(
        runtime.paths.user_id, thread, "completed", checkpoint["configurable"]["checkpoint_id"]
    )


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("stage", ["before_tool", "after_tool", "model_request"])
async def test_reused_tool_call_id_keeps_answers_on_their_own_messages(
    runtime, common_plugin, stage, legacy
):
    if stage == "model_request":
        enable_hitl(common_plugin)
        calls = [call("request_human_feedback", {"question": q}, "call_0") for q in ("A?", "B?")]
    else:
        name = "common__summarize_numbers"
        enable_hitl(common_plugin, policies=[{"id": "review", "at": stage, "matcher": name}])
        calls = [call(name, {"numbers": [n, n + 1]}, "call_0") for n in (1, 3)]
    runtime = refresh_extensions(runtime)
    model = ScriptedModel(
        responses=[calls[0], AIMessage(content="first"), calls[1], AIMessage(content="second")]
    )
    url = "/api/v1/sessions/thread-1"
    async with client_for(runtime, model) as (client, app):
        previous = []
        for index, answer in enumerate(("first answer", "second answer")):
            events = sse(await client.post("/api/v1/runs", json=query()))
            (pending,) = pending_event(events)
            detail = (await client.get(url)).json()["data"]
            assert history_event(events) == detail["hitlHistory"] == previous
            reply = query(messages=[], answers={pending["interruptId"]: answer})
            events = sse(await client.post("/api/v1/runs", json=reply))
            assert events[-1]["metadata"]["status"] == "completed"
            if index == 0:
                previous = history_event(events)
                assert len(previous) == 1
                if legacy:
                    await _save_legacy_tool_history(app, runtime)
                    assert (await client.get(url)).json()["data"]["hitlHistory"] == previous

        detail = (await client.get(url)).json()["data"]
        history = detail["hitlHistory"]
        assert history == history_event(events)
        assert history[:1] == previous
        parents = [m["id"] for m in detail["messages"] if m.get("toolCalls")]
        assert len(parents) == 2
        assert [record["messageId"] for record in history] == parents
        assert [record["answer"] for record in history] == ["first answer", "second answer"]
        assert [record["toolCallId"] for record in history] == ["call_0", "call_0"]
        assert [m["role"] for m in detail["messages"]] == [
            "user",
            "assistant",
            "tool",
            "assistant",
        ] * 2


@pytest.mark.parametrize(
    ("length", "offloaded"), [(80_001, False), (200_000, False), (200_001, True)]
)
async def test_model_requested_feedback_uses_human_message_limit(
    runtime, common_plugin, length, offloaded
):
    enable_hitl(common_plugin)
    runtime = refresh_extensions(runtime)
    model = ScriptedModel(
        responses=[
            call("request_human_feedback", {"question": "Which ID?"}, "ask"),
            AIMessage(content="done"),
        ]
    )
    answer = "字" * length
    async with client_for(runtime, model) as (client, _):
        events = sse(await client.post("/api/v1/runs", json=query()))
        (pending,) = pending_event(events)
        reply = query(messages=[], answers={pending["interruptId"]: answer})
        events = sse(await client.post("/api/v1/runs", json=reply))
        assert terminal(events) == ["RUN_FINISHED"]
        assert events[-1]["metadata"]["status"] == "completed"
        detail = (await client.get("/api/v1/sessions/thread-1")).json()["data"]

    (feedback,) = [m for m in model.requests[-1] if isinstance(m, ToolMessage)]
    assert feedback.tool_call_id == "ask"
    (saved,) = [m for m in detail["messages"] if m["role"] == "tool"]
    assert saved["content"] == feedback.text
    (record,) = detail["hitlHistory"]
    assert record["answer"] == answer
    archive = runtime.paths.for_session("thread-1").artifacts / "large_tool_results" / "ask"
    if offloaded:
        assert str(archive) in feedback.text
        assert archive.read_text(encoding="utf-8") == answer
    else:
        assert not archive.exists()
        assert feedback.text == answer


async def test_invalid_answer_reinterrupts_and_stale_ids_are_rejected(runtime, common_plugin):
    enable_hitl(common_plugin)
    runtime = refresh_extensions(runtime)
    model = ScriptedModel(
        responses=[
            call("request_human_feedback", {"question": "Which ID?"}, "ask"),
            AIMessage(content="done"),
        ]
    )
    async with client_for(runtime, model) as (client, app):
        pending = pending_event(sse(await client.post("/api/v1/runs", json=query())))
        unknown = query(messages=[], answers={"unknown": "user_id"})
        assert (await client.post("/api/v1/runs", json=unknown)).status_code == 409
        injected = query(
            messages=[], answers={pending[0]["interruptId"]: "user_id"}, state={"injected": True}
        )
        assert (await client.post("/api/v1/runs", json=injected)).status_code == 422
        events = sse(
            await client.post(
                "/api/v1/runs", json=query(messages=[], answers={pending[0]["interruptId"]: " "})
            )
        )
        retry = pending_event(events)
        assert retry[0]["validationError"]
        assert events[-1]["metadata"]["status"] == "waiting_for_input"
        events = sse(
            await client.post(
                "/api/v1/runs",
                json=query(messages=[], answers={retry[0]["interruptId"]: "user_id"}),
            )
        )
        assert events[-1]["metadata"]["status"] == "completed"
        assert (
            await client.post(
                "/api/v1/runs", json=query(messages=[], answers={retry[0]["interruptId"]: "again"})
            )
        ).status_code == 409


async def test_native_plugin_interrupt_resumes_without_hitl_middleware(runtime, common_plugin):
    (common_plugin / "tools/ask.py").write_text(
        "from langgraph.types import interrupt\n"
        "def ask() -> str:\n"
        '    """Ask for a column name."""\n'
        "    return interrupt({'type': 'human_feedback', 'message': 'Which column?'})\n"
    )
    manifest = common_plugin / ".plugin.yaml"
    spec = read_yaml(manifest)
    spec["tools"]["ask"] = {"entrypoint": "tools/ask.py:ask"}
    manifest.write_text(json.dumps(spec))
    runtime = refresh_extensions(runtime)
    model = ScriptedModel(responses=[call("common__ask", {}, "ask"), AIMessage(content="done")])
    async with client_for(runtime, model) as (client, _):
        events = sse(await client.post("/api/v1/runs", json=query()))
        (pending,) = pending_event(events)
        assert pending["message"] == "Which column?"
        detail = (await client.get("/api/v1/sessions/thread-1")).json()["data"]
        assert detail["pendingInteractions"] == [pending]
        assert "resumeError" not in detail
        body = query(messages=[], answers={pending["interruptId"]: "user_id"})
        events = sse(await client.post("/api/v1/runs", json=body))
        assert events[-1]["metadata"]["status"] == "completed"
        assert model.requests[-1][-1].content == "user_id"


@pytest.mark.parametrize("change", ["version", "remove", "stage", "disable", "disable_model"])
async def test_rest_rejects_incompatible_checkpoint_before_start(runtime, common_plugin, change):
    policy = {"id": "review", "at": "before_model", "params": {"question": "Old question"}}
    model_question = change == "disable_model"
    enable_hitl(common_plugin, policies=[] if model_question else [policy])
    runtime = refresh_extensions(runtime)
    responses = (
        [call("request_human_feedback", {"question": "Old question"}, "old-question")]
        if model_question
        else [AIMessage(content="should not run")]
    )
    model = ScriptedModel(responses=responses)
    async with client_for(runtime, model) as (client, _):
        pending = pending_event(sse(await client.post("/api/v1/runs", json=query())))
        if change == "version":
            enable_hitl(common_plugin, policies=[{**policy, "version": "2"}])
        elif change == "stage":
            enable_hitl(common_plugin, policies=[{**policy, "at": "before_agent"}])
        elif change in {"disable", "disable_model"}:
            enable_hitl(common_plugin, enabled=False)
        else:
            enable_hitl(common_plugin, policies=[])

        submitted = query(messages=[], answers={pending[0]["interruptId"]: "yes"})
        if change in {"version", "disable", "disable_model"}:
            # A page already displaying the question can submit before refreshing.
            response = await client.post("/api/v1/runs", json=submitted)
            assert response.status_code == 409
            assert response.json()["error"]["code"] == "HITL_POLICY_INCOMPATIBLE"
        detail = (await client.get("/api/v1/sessions/thread-1")).json()["data"]
        assert detail["status"] == "interrupted" and detail["pendingInteractions"] == []
        assert detail["resumeError"]["code"] == "HITL_POLICY_INCOMPATIBLE"
        response = await client.post("/api/v1/runs", json=submitted)
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "HITL_POLICY_INCOMPATIBLE"
        assert model.cursor == int(model_question)


async def test_legacy_hitl_plan_prompts_for_new_session_on_resume(
    runtime, common_plugin, monkeypatch
):
    policy = {"id": "review", "at": "before_model", "params": {"question": "Continue?"}}
    enable_hitl(common_plugin, policies=[policy])
    runtime = refresh_extensions(runtime)
    model = ScriptedModel(responses=[AIMessage(content="should not run")])

    async def legacy_interact(self, event, policies, state, runtime):
        # Persist a list under the original task name, keeping the policy version unchanged.
        @task(name="hitl_prepare_" + event)
        async def prepare():
            return [{"policy_id": policies[0].id, "policy_version": policies[0].spec.version}]

        (entry,) = await hitl._durable(prepare)
        interrupt({**entry, "type": "human_feedback", "at": event, "message": "Continue?"})

    with monkeypatch.context() as patch:
        patch.setattr(hitl.HITLMiddleware, "_interact", legacy_interact)
        async with client_for(runtime, model) as (client, _):
            pending = pending_event(sse(await client.post("/api/v1/runs", json=query())))

    async with client_for(runtime, model) as (client, _):
        body = query(messages=[], answers={pending[0]["interruptId"]: "yes"})
        events = sse(await client.post("/api/v1/runs", json=body))
        assert terminal(events) == ["RUN_ERROR"]
        assert events[-1]["code"] == "HITL_CHECKPOINT_INCOMPATIBLE"
        assert "请新建会话" in events[-1]["message"]
        assert model.cursor == 0


@pytest.fixture
def resumed_policies(monkeypatch):
    resumed = []

    def proceed(self, context, *, params):
        resumed.append(context.policy_id)
        return hitl.ResumeDecision(action="continue")

    monkeypatch.setattr(hitl.HITLHandler, "resume_handler", proceed)
    return resumed


@pytest.mark.parametrize("change", ["remove", "version", "stage"])
async def test_rest_preflights_later_policies_before_resuming_first(
    runtime, common_plugin, resumed_policies, change
):
    first = {"id": "first", "at": "before_model", "params": {"question": "A"}}
    second = {"id": "second", "at": "before_model", "params": {"question": "B"}}
    enable_hitl(common_plugin, policies=[first, second])
    runtime = refresh_extensions(runtime)
    model = ScriptedModel(responses=[AIMessage(content="should not run")])
    async with client_for(runtime, model) as (client, _):
        (pending,) = pending_event(sse(await client.post("/api/v1/runs", json=query())))
        assert pending == {
            "type": "human_feedback",
            "interruptId": pending["interruptId"],
            "message": "A",
        }
        policies = [first]
        if change == "version":
            policies.append({**second, "version": "2"})
        elif change == "stage":
            policies.append({**second, "at": "after_model"})
        enable_hitl(common_plugin, policies=policies)

        # A stale page can submit without fetching the updated session first.
        body = query(messages=[], answers={pending["interruptId"]: "yes"})
        response = await client.post("/api/v1/runs", json=body)
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "HITL_POLICY_INCOMPATIBLE"
        assert not resumed_policies and model.cursor == 0
        detail = (await client.get("/api/v1/sessions/thread-1")).json()["data"]
        assert detail["status"] == "interrupted"
        assert detail["pendingInteractions"] == []
        assert detail["resumeError"]["code"] == "HITL_POLICY_INCOMPATIBLE"


async def test_rest_resume_preserves_question_and_priority_order(runtime, common_plugin):
    (common_plugin / "continue.py").write_text(
        "from dataagent import HITLHandler, ResumeDecision\n"
        "class Proceed(HITLHandler):\n"
        "    def resume_handler(self, context, *, params):\n"
        "        return ResumeDecision(action='continue')\n"
    )
    policies = [
        {
            "id": name,
            "at": "before_model",
            "priority": priority,
            "handler": "continue.py:Proceed",
            "params": {"question": name},
        }
        for name, priority in (("first", 10), ("second", 20), ("third", 30))
    ]
    enable_hitl(common_plugin, policies=policies)
    runtime = refresh_extensions(runtime)
    async with client_for(runtime, ScriptedModel(responses=[AIMessage(content="done")])) as (
        client,
        _,
    ):
        pending = pending_event(sse(await client.post("/api/v1/runs", json=query())))
        updated = [{**p, "priority": n} for p, n in zip(policies, (40, 30, 10))]
        updated.append({**policies[0], "id": "new", "priority": 1, "params": {"question": "new"}})
        enable_hitl(common_plugin, policies=updated)
        for expected in ("first", "second", "third"):
            assert [item["message"] for item in pending] == [expected]
            body = query(messages=[], answers={pending[0]["interruptId"]: "yes"})
            events = sse(await client.post("/api/v1/runs", json=body))
            pending = pending_event(events)
        assert events[-1]["metadata"]["status"] == "completed" and pending == []


async def test_after_tool_preflight_includes_replayed_before_tool_plan(
    runtime, common_plugin, resumed_policies
):
    tool = "common__summarize_numbers"
    before, after = [
        {
            "id": stage,
            "at": stage,
            "matcher": tool,
            "params": {"question": stage},
        }
        for stage in ("before_tool", "after_tool")
    ]
    enable_hitl(common_plugin, policies=[before, after])
    runtime = refresh_extensions(runtime)
    model = ScriptedModel(responses=[call(tool, {"numbers": [1, 3]}, "stats")])
    async with client_for(runtime, model) as (client, _):
        (first,) = pending_event(sse(await client.post("/api/v1/runs", json=query())))
        assert first["message"] == "before_tool"
        body = query(messages=[], answers={first["interruptId"]: "yes"})
        (second,) = pending_event(sse(await client.post("/api/v1/runs", json=body)))
        assert second["message"] == "after_tool"
        enable_hitl(common_plugin, policies=[after])
        detail = (await client.get("/api/v1/sessions/thread-1")).json()["data"]
        assert detail["resumeError"]["code"] == "HITL_POLICY_INCOMPATIBLE"
        assert detail["pendingInteractions"] == []
        body = query(messages=[], answers={second["interruptId"]: "yes"})
        assert (await client.post("/api/v1/runs", json=body)).status_code == 409
        assert resumed_policies == ["common/before_tool"]


@pytest.mark.parametrize("at", ["before_tool", "after_tool"])
async def test_streaming_tool_guards_allow_partial_parallel_resumes(runtime, common_plugin, at):
    (common_plugin / "hitl_handler.py").write_text(
        "from dataagent import HITLHandler, ResumeDecision\n"
        "class Handler(HITLHandler):\n"
        "    def resume_handler(self, context, *, params):\n"
        '        return ResumeDecision(action="continue")\n'
    )
    enable_hitl(
        common_plugin,
        policies=[
            {
                "id": "approval",
                "at": at,
                "matcher": "common__summarize_numbers",
                "handler": "hitl_handler.py:Handler",
                "params": {"question": "Approve statistics?"},
            }
        ],
    )
    runtime = refresh_extensions(runtime)
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    call("common__summarize_numbers", {"numbers": [1, 3]}, "one").tool_calls[0],
                    call("common__summarize_numbers", {"numbers": [2, 4]}, "two").tool_calls[0],
                ],
            ),
            AIMessage(content="done"),
        ]
    )
    async with client_for(runtime, model) as (client, app):
        events = sse(await client.post("/api/v1/runs", json=query()))
        assert terminal(events) == ["RUN_FINISHED"], events
        pending = pending_event(events)
        assert len(pending) == 2
        events = sse(
            await client.post(
                "/api/v1/runs", json=query(messages=[], answers={pending[0]["interruptId"]: "yes"})
            )
        )
        assert terminal(events) == ["RUN_FINISHED"], events
        remaining = pending_event(events)
        assert [item["interruptId"] for item in remaining] == [pending[1]["interruptId"]]
        assert events[-1]["metadata"]["status"] == "waiting_for_input"
        detail = (await client.get("/api/v1/sessions/thread-1")).json()["data"]
        (answered,) = history_event(events)
        assert answered["at"] == at
        assert answered["answer"] == "yes"
        assert detail["hitlHistory"] == [answered]
        assert detail["pendingInteractions"] == remaining
        events = sse(
            await client.post(
                "/api/v1/runs",
                json=query(messages=[], answers={remaining[0]["interruptId"]: "yes"}),
            )
        )
        assert terminal(events) == ["RUN_FINISHED"], events
        assert events[-1]["metadata"]["status"] == "completed"
        snapshot = next(e["messages"] for e in events if e["type"] == "MESSAGES_SNAPSHOT")
        results = [
            m for m in snapshot if m["role"] == "tool" and m.get("toolCallId") in {"one", "two"}
        ]
        assert len(results) == 2
        assert {json.loads(m["content"])["mean"] for m in results} == {2, 3}
        history = history_event(events)
        assert {item["toolCallId"] for item in history} == {"one", "two"}
        assert {item["messageId"] for item in history} == {snapshot[1]["id"]}
        assert len(history) == 2
        detail = (await client.get("/api/v1/sessions/thread-1")).json()["data"]
        assert detail["hitlHistory"] == history


@pytest.mark.parametrize(
    "feedback", ["用户反馈：private", "replan: 用户反馈：private", "private guidance"]
)
def test_history_hides_unmarked_policy_feedback_and_skipped_tool_copy(feedback):
    messages = [
        HumanMessage(id="user", content=feedback),
        ToolMessage(id="hitl_skipped_run", tool_call_id="run", status="error", content=feedback),
        HumanMessage(id="hitl_feedback_run:main/gate", content=feedback),
    ]
    state = {"messages": messages, "hitl_history": {"run:main/gate": {"answer": "private"}}}
    assert [m.content for m in _public_messages(state)] == [feedback, "本次工具调用已跳过。"]
    assert all(m.content == feedback for m in messages)


@pytest.mark.parametrize("status", ["本次工具调用已被拒绝。", "本次工具调用已取消，请重新规划。"])
def test_public_messages_preserve_current_skipped_tool_status(status):
    message = ToolMessage(id="hitl_skipped_run", tool_call_id="run", status="error", content=status)
    assert _public_messages({"messages": [message]})[0].content == status


def test_public_messages_hide_marked_and_legacy_feedback_without_mutating_history():
    messages = [
        HumanMessage(id="user", content="HITL 交互：普通消息"),
        HumanMessage(id="hitl_feedback_user", content="普通问题"),
        HumanMessage(id="internal", content="private", additional_kwargs={"hitl_feedback": True}),
        HumanMessage(id="hitl_feedback_old", content="HITL 交互：private"),
        ToolMessage(id="hitl_skipped_old", tool_call_id="old", content="HITL 交互：private"),
        AIMessage(id="hitl_feedback_old_rejected", content="本次执行已被拒绝。\nprivate"),
    ]
    public = _public_messages({"messages": messages})
    assert [m.content for m in public] == [
        "HITL 交互：普通消息",
        "普通问题",
        "本次工具调用已跳过。",
        "本次执行已被拒绝。",
    ]
    assert all("private" in m.content for m in messages[2:])


@pytest.mark.parametrize(
    "stage,action",
    [
        ("before_agent", "continue"),
        ("before_model", "continue"),
        ("after_model", "reject"),
        ("before_tool", "replan"),
        ("after_tool", "reject"),
        ("after_agent", "continue"),
    ],
)
async def test_public_history_keeps_policy_guidance_model_only(
    runtime, common_plugin, stage, action
):
    (common_plugin / "review.py").write_text(
        "from dataagent import HITLHandler, ResumeDecision\n"
        "class Review(HITLHandler):\n"
        "    def resume_handler(self, context, *, params):\n"
        f"        return ResumeDecision(action={action!r}, message='private-guidance')\n"
    )
    enable_hitl(
        common_plugin,
        policies=[
            {
                "id": "review",
                "at": stage,
                "handler": "review.py:Review",
                "params": {"question": "private-question", "options": ["private-option"]},
            }
        ],
    )
    runtime = refresh_extensions(runtime)
    responses = [AIMessage(content="done")]
    if stage in {"after_model", "before_tool", "after_tool"}:
        responses.insert(0, call("common__summarize_numbers", {"numbers": [1, 2]}, "compute"))
    model = ScriptedModel(responses=responses)
    async with client_for(runtime, model) as (client, app):
        events = sse(await client.post("/api/v1/runs", json=query()))
        (item,) = pending_event(events)
        assert item["options"] == ["private-option"]
        body = query(messages=[], answers={item["interruptId"]: "private-answer"})
        events = sse(await client.post("/api/v1/runs", json=body))
        assert events[-1]["metadata"]["status"] == "completed"
        assert "private-guidance" not in json.dumps(events, ensure_ascii=False)
        assert "private-" not in json.dumps([e for e in events if e.get("name") != "hitl_history"])
        assert not any(e["type"] == "SUBAGENT_STARTED" for e in events)
        snapshot = next(e["messages"] for e in events if e["type"] == "MESSAGES_SNAPSHOT")
        detail = (await client.get("/api/v1/sessions/thread-1")).json()["data"]
        assert "private-" not in json.dumps(detail["messages"])
        assert "private-guidance" not in json.dumps(detail)
        assert history_event(events) == detail["hitlHistory"]
        (record,) = detail["hitlHistory"]
        anchor = snapshot[0] if stage in {"before_agent", "before_model"} else snapshot[1]
        assert record == {
            "id": record["id"],
            "at": stage,
            "messageId": anchor["id"],
            **({"toolCallId": "compute"} if stage.endswith("_tool") else {}),
            "question": "private-question",
            "options": ["private-option"],
            "answer": "private-answer",
        }
        for messages in (snapshot, detail["messages"]):
            assert [m["content"] for m in messages if m["role"] == "user"] == ["hello"]
            if stage == "after_model":
                assert messages[-1]["content"] == "本次执行已被拒绝。"
        _, agent, _ = await app.state.agents.get("thread-1", create=False)
        state = await agent.graph.aget_state({"configurable": {"thread_id": "thread-1"}})
        if stage == "after_agent":
            assert state.values["hitl_feedback"]
            return
        (feedback,) = [
            m for m in state.values["messages"] if m.additional_kwargs.get("hitl_feedback")
        ]
        for field in ("question", "option", "answer", "guidance"):
            assert "private-" + field in feedback.content
        if stage != "after_model":
            assert feedback in model.requests[-1]


async def test_private_handler_and_resolver_models_do_not_start_subagents(runtime, common_plugin):
    (common_plugin / "internal.py").write_text(
        """from langchain_core.language_models.fake_chat_models import FakeListChatModel
from dataagent import HITLHandler, TriggerDecision, ResumeDecision

class Handler(HITLHandler):
    async def trigger_policy(self, context, *, params):
        reply = await FakeListChatModel(responses=["private-check"]).ainvoke("check")
        return TriggerDecision(triggered=reply.content == "private-check")

    def resume_handler(self, context, *, params):
        return ResumeDecision(action="continue" if context.answer == "yes" else "reject")

class Service:
    def __init__(self, config):
        pass

    async def answer(self, request, context):
        reply = await FakeListChatModel(responses=["private-answer"]).ainvoke("resolve")
        return {"answer": "yes" if reply.content == "private-answer" else "no"}
"""
    )
    enable_hitl(
        common_plugin,
        hitl_auto_resolve=True,
        answer_service="internal.py:Service",
        policies=[{"id": "check", "at": "before_model", "handler": "internal.py:Handler"}],
    )
    runtime = refresh_extensions(runtime)
    model = ScriptedModel(responses=[AIMessage(content="root-answer")])
    async with client_for(runtime, model) as (client, app):
        events = sse(await client.post("/api/v1/runs", json=query()))
        assert terminal(events) == ["RUN_FINISHED"]
        assert not any(event["type"].startswith("SUBAGENT_") for event in events)
        assert "private-" not in json.dumps(events)
        assert history_event(events) == []
        assert "root-answer" in json.dumps(events)
        _, agent, _ = await app.state.agents.get("thread-1", create=False)
        state = await agent.graph.aget_state({"configurable": {"thread_id": "thread-1"}})
        (record,) = state.values["hitl_history"].values()
        assert record["answer"] == "yes" and record["source"] == "auto"


async def test_hitl_event_filter_preserves_concurrent_tool_events_and_closes_stream():
    from contextlib import aclosing

    from dataagent.client import _agent_events

    def event(kind, name, run_id, parents=(), node=None):
        return {
            "event": kind,
            "name": name,
            "run_id": run_id,
            "parent_ids": parents,
            "metadata": {
                "langgraph_node": node or name,
                "langgraph_checkpoint_ns": "tools:1|hitl_execute_x:2|tools:3",
            },
        }

    tool = event("on_tool_start", "hitl_prepare_data", "t", ["exec"])
    child = event("on_chat_model_stream", "model", "m", ["exec", "t"])
    business = event("on_chain_start", "hitl_question_custom", "c", node="business")
    closed = False

    async def stream():
        nonlocal closed
        try:
            yield event("on_chain_start", "hitl_question_a", "q")
            yield event("on_chain_start", "hitl_execute_x", "exec")
            yield event("on_chat_model_stream", "check", "private", ["q", "nested"])
            yield tool
            yield child
            yield event("on_chain_end", "hitl_question_a", "q")
            yield event("on_chain_end", "hitl_execute_x", "exec")
            yield business
            pytest.fail("consumer stopped early")
        finally:
            closed = True

    async with aclosing(_agent_events(stream())) as events:
        for expected in (tool, child, business):
            assert await anext(events) is expected
    assert closed
