"""Offline rejection → expansion → confirmation → delivered source regression."""

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage

from dataagent.config.declarations import HITLConfig
from dataagent.extensions.loading import PythonLoader

ROOT = Path(__file__).resolve().parents[1] / "dataagent/plugins/de-agent"


@pytest.fixture
def env(tmp_path):
    loader = PythonLoader()
    calls = []

    def retrieve(query):
        calls.append(query)
        if query == "broken":
            raise httpx.ConnectError("offline")
        table = "db.events_total" if query != "original" else "db.events_daily"
        return {"dataAccessPlan": {"tables": [{"db": "db", "table": table.split(".")[1]}]}}

    context = SimpleNamespace(
        session=SimpleNamespace(outputs=tmp_path),
        semantic_client=SimpleNamespace(semantic_retrieve=retrieve),
        get_plugin_config=lambda _: {},
        get_plugin_hitl_config=lambda _: HITLConfig(enabled=True, hitl_auto_resolve=True),
    )
    return loader, context, calls


def test_rejection_expansion_confirmation_delivery(env):
    loader, context, calls = env
    recall = loader.load(ROOT, "utils/recall.py:recall_candidates")
    sync = loader.load(ROOT, "utils/feedback.py:sync_selection")
    check = loader.load(ROOT, "hooks/delivery.py:delivery_guard")
    assert recall(context, "original", "initial")["tables"][0]["table"] == "db.events_daily"
    state = {
        "messages": [HumanMessage(content="original")],
        "hitl_answers": {
            "reject": {"question": "确认 db.events_daily？", "answer": "不要使用 db.events_daily"},
        },
    }
    sync(context, state)
    assert recall(context, "original", "schema db.events_daily")["tables"] == []
    marker = context.session.outputs / ".semantic/hitl_expand_retrieve_request.json"
    assert marker.exists()
    result = recall(context, "original", "累计事件")
    assert not marker.exists()
    assert [t["table"] for t in result["tables"]] == ["db.events_total"]
    state["hitl_answers"]["confirm"] = {"question": "确认 db.events_total？", "answer": "确认"}
    state["messages"].append(AIMessage(content="交付"))
    (context.session.outputs / "insert_result.sql").write_text(
        "INSERT INTO db.target SELECT * FROM db.events_daily"
    )
    reminder = check(state, SimpleNamespace(context=context), params={})
    assert "db.events_total" in reminder.update["messages"][0].content
    (context.session.outputs / "insert_result.sql").write_text(
        "INSERT INTO db.target WITH x AS (SELECT * FROM db.events_total) SELECT * FROM x"
    )
    assert check(state, SimpleNamespace(context=context), params={}) is None
    assert calls == ["original", "累计事件"]


def test_latest_ordinal_choice_overrides_legacy_rejection(env):
    loader, context, _ = env
    sync = loader.load(ROOT, "utils/feedback.py:sync_selection")
    filter_ = loader.load(ROOT, "utils/feedback.py:filter_candidates")
    old = context.session.outputs / ".memory/hitl_rejected_tables.json"
    old.parent.mkdir()
    old.write_text(json.dumps({"rejected_tables": ["db.a"]}))
    state = {
        "hitl_answers": {
            "one": {"question": "候选：db.a、db.b", "answer": "第一张确认；第二张不要"}
        }
    }
    sync(context, state)
    assert filter_(context, [{"table": "a"}, {"table": "b"}]) == [{"table": "a"}]
    marker = context.session.outputs / ".semantic/hitl_expand_retrieve_request.json"
    marker.unlink()
    sync(context, state)
    assert not marker.exists()  # Replaying history does not request expansion again.


def test_optional_expansion_failure_preserves_base_and_cap(env):
    loader, context, calls = env
    recall = loader.load(ROOT, "utils/recall.py:recall_candidates")
    recall(context, "original", "initial")
    marker = context.session.outputs / ".semantic/hitl_expand_retrieve_request.json"
    marker.write_text("{}")
    assert recall(context, "original", "broken")["tables"]
    assert not marker.exists()
    # Three context cache files prevent additional expansion.
    for i in range(2):
        (marker.parent / f"extra{i}.json").write_text('{"tables": []}')
    marker.write_text("{}")
    recall(context, "original", "never queried")
    assert "never queried" not in calls and not marker.exists()


def test_pool_hint_prefers_recent_service_order_and_excludes_rejected(env):
    loader, context, _ = env
    recall = loader.load(ROOT, "utils/recall.py:recall_candidates")
    recall(context, "original", "initial")
    old = context.session.outputs / ".memory/hitl_rejected_tables.json"
    old.parent.mkdir()
    old.write_text(json.dumps({"want_tokens": ["total"], "rejected_tables": ["db.bad_total"]}))
    cache = context.session.outputs / ".semantic/extra.json"
    cache.write_text(
        json.dumps(
            {
                "query": "extra",
                "evidence_path": next(
                    (context.session.outputs / "metadata").glob("*.json")
                ).as_posix(),
                "tables": [
                    {"table": "db.z_total"},
                    {"table": "db.a_total"},
                    {"table": "db.bad_total"},
                ],
            }
        )
    )
    note = recall(context, "original", "schema check")["caliber_note"]
    assert note.index("db.z_total") < note.index("db.a_total")
    assert "db.bad_total" not in note


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "used,expected", [(1, "优先澄清"), (2, "合并"), (3, "最后一个阻塞点"), (4, "已耗尽")]
)
async def test_budget_guidance_only_modifies_model_request(used, expected):
    from dataagent.extensions.hitl import HITLMiddleware

    mw = HITLMiddleware([], answer_mode="auto", answer_service=object(), answer_budget=4)
    state = {"hitl_answers": {str(i): {"answer": "reply"} for i in range(used)}, "messages": []}
    request = SimpleNamespace(
        state=state, system_message=None, override=lambda **kw: SimpleNamespace(**kw)
    )

    async def handler(updated):
        return updated.system_message.text

    assert expected in await mw.awrap_model_call(request, handler)
    assert state["messages"] == []


def test_framework_tail_does_not_change_query_or_cache(env):
    loader, context, calls = env
    recall = loader.load(ROOT, "utils/recall.py:recall_candidates")
    recall(context, "original\n\n资源目录：/tmp/run-one", "schema")
    recall(context, "original\n\n资源目录：/tmp/run-two", "schema")
    assert calls == ["original"]


@pytest.mark.asyncio
async def test_budget_preserves_structured_system_blocks():
    from langchain_core.messages import SystemMessage

    from dataagent.extensions.hitl import HITLMiddleware

    original = SystemMessage(
        content=[{"type": "text", "text": "rules", "cache_control": {"type": "ephemeral"}}]
    )
    mw = HITLMiddleware([], answer_mode="auto", answer_service=object())
    request = SimpleNamespace(
        state={"hitl_answers": {"one": {"answer": "reply"}}},
        system_message=original,
        override=lambda **kw: SimpleNamespace(**kw),
    )

    async def handler(updated):
        return updated.system_message

    updated = await mw.awrap_model_call(request, handler)
    assert updated.content_blocks[0] == original.content_blocks[0]
    assert len(original.content_blocks) == 1
    assert "剩余自动回答预算" in updated.content_blocks[-1]["text"]


def test_recursive_sql_parse_does_not_abort_delivery(env, monkeypatch):
    loader, context, _ = env
    check = loader.load(ROOT, "hooks/delivery.py:delivery_guard")
    (context.session.outputs / "insert_result.sql").write_text(
        "INSERT INTO db.target SELECT * FROM db.a"
    )
    state = {
        "messages": [HumanMessage(content="task"), AIMessage(content="done")],
        "hitl_answers": {
            "one": {"question": "确认 db.a？", "answer": "确认"},
        },
    }

    def recursive(*args, **kwargs):
        raise RecursionError("deep SQL")

    monkeypatch.setattr(check.__globals__["sqlglot"], "parse", recursive)
    assert check(state, SimpleNamespace(context=context), params={}) is not None
