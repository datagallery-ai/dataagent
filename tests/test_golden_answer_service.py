"""Characterization against main_legacy@7b2abeff and native plugin loading."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage

from dataagent.config.declarations import PluginSpec
from dataagent.config.strict_yaml import read_yaml
from dataagent.extensions.compiler import compile_extensions
from dataagent.extensions.hitl import HITLMiddleware
from dataagent.extensions.loading import PythonLoader

ROOT = Path(__file__).resolve().parents[1] / "dataagent/plugins/de-agent"
FIXTURE = json.loads((Path(__file__).parent / "fixtures/legacy_golden_answers.json").read_text())


@pytest.mark.parametrize("case", FIXTURE["cases"])
def test_legacy_rule_parity(case):
    function = PythonLoader().load(ROOT, "utils/golden_answers.py:" + case["method"])
    assert function(*case["args"]) == case["expected"]


@pytest.fixture
def index(tmp_path):
    (tmp_path / "golden").mkdir()
    (tmp_path / "golden/one.sql").write_text(
        "SELECT user_id, COUNT(*) AS cnt FROM db.events GROUP BY user_id"
    )
    path = tmp_path / "tasks.json"
    path.write_text(
        json.dumps(
            [{"name": "one", "query": "用户事件次数统计", "golden_sql_path": "golden/one.sql"}],
            ensure_ascii=False,
        )
    )
    return path


async def test_service_does_not_expose_golden_paths(index, tmp_path):
    cls = PythonLoader().load(ROOT, "hitl/golden_answer.py:GoldenSQLAnswerService")
    context = SimpleNamespace(session=SimpleNamespace(outputs=tmp_path), get_model=lambda _: None)
    result = await cls({"hitl_task_index_path": str(index)}).answer(
        {
            "query": "用户事件次数统计",
            "question": "请确认源表 db.events",
            "messages": [HumanMessage(content="用户事件次数统计")],
        },
        context,
    )
    assert result and result["reply_mode"].startswith("programmatic")
    assert "golden" not in json.dumps(result)
    assert (tmp_path / ".memory/hitl_confirmed_tables.json").is_file()


async def test_service_rejects_incorrect_source_and_native_filter_reads_ledger(index, tmp_path):
    loader = PythonLoader()
    cls = loader.load(ROOT, "hitl/golden_answer.py:GoldenSQLAnswerService")
    context = SimpleNamespace(session=SimpleNamespace(outputs=tmp_path), get_model=lambda _: None)
    result = await cls({"hitl_task_index_path": str(index)}).answer(
        {"query": "用户事件次数统计", "question": "请确认源表 db.wrong", "messages": []}, context
    )
    assert "不是我想要的数据来源" in result["answer"]
    assert "db.events" not in result["answer"]
    filter_ = loader.load(ROOT, "utils/feedback.py:filter_candidates")
    assert filter_(context, [{"table": "db.wrong"}, {"table": "db.other"}]) == [
        {"table": "db.other"}
    ]


def test_compiler_enables_service_from_hitl_config(index):
    spec = PluginSpec.model_validate(read_yaml(ROOT / ".plugin.yaml"))
    # Keep the real HITL declaration and service loader, omit unrelated tools/workflows.
    spec = spec.model_copy(
        update={"tools": {}, "subagents": [], "skills": [], "hooks": [], "system_prompt_file": None}
    )
    spec = spec.model_copy(
        update={
            "hitl": spec.hitl.model_copy(
                update={
                    "hitl_auto_resolve": True,
                    "hitl_task_index_path": str(index),
                    "hitl_budget": 8,
                }
            )
        }
    )
    compiled = compile_extensions([(ROOT, spec)])
    mw = next(m for m in compiled["middleware"] if isinstance(m, HITLMiddleware))
    assert mw.answer_mode == "auto" and mw.answer_service.budget == 8
    spec = spec.model_copy(
        update={"hitl": spec.hitl.model_copy(update={"hitl_auto_resolve": False})}
    )
    compiled = compile_extensions([(ROOT, spec)])
    assert (
        next(m for m in compiled["middleware"] if isinstance(m, HITLMiddleware)).answer_mode
        == "human"
    )


def test_missing_index_rejected_before_execution():
    cls = PythonLoader().load(ROOT, "hitl/golden_answer.py:GoldenSQLAnswerService")
    with pytest.raises(ValueError, match="hitl_task_index_path"):
        cls({})


def test_disabled_hitl_ignores_auto_service_and_resources(tmp_path):
    spec = PluginSpec.model_validate(
        {
            "id": "disabled",
            "hitl": {
                "enabled": False,
                "hitl_auto_resolve": True,
                "answer_service": "missing.py:Service",
                "instructions": "missing.md",
                "policies": [{"id": "gate", "at": "before_tool", "handler": "missing.py:Handler"}],
            },
        }
    )
    compiled = compile_extensions([(tmp_path, spec)])
    assert not any(isinstance(m, HITLMiddleware) for m in compiled["middleware"])
    assert "request_human_feedback" not in {tool.name for tool in compiled["tools"]}


@pytest.mark.parametrize("auto_plugins", [1, 2])
def test_compiler_merges_plugin_hitl_with_one_shared_service(tmp_path, auto_plugins):
    (tmp_path / "answer.py").write_text(
        "class Service:\n"
        "    def __init__(self, config): pass\n"
        "    async def answer(self, request, context): return {'answer': '确认'}\n"
    )
    specs = [
        PluginSpec.model_validate(
            {
                "id": name,
                "hitl": {
                    "hitl_auto_resolve": i < auto_plugins,
                    "answer_service": "answer.py:Service",
                    "hitl_budget": 3,
                    "policies": [{"id": "gate", "at": "before_tool"}],
                },
            }
        )
        for i, name in enumerate(("first", "second"))
    ]
    if auto_plugins == 2:
        with pytest.raises(ValueError, match="Only one automatic HITL answer service"):
            compile_extensions([(tmp_path, spec) for spec in specs])
        return
    compiled = compile_extensions([(tmp_path, spec) for spec in specs])
    middlewares = [m for m in compiled["middleware"] if isinstance(m, HITLMiddleware)]
    assert len(middlewares) == 1
    middleware = middlewares[0]
    assert set(middleware.policies) == {"first/gate", "second/gate"}
    assert middleware.answer_mode == "auto"
    assert [tool.name for tool in middleware.tools] == ["request_human_feedback"]


def test_mixed_confirmation_and_rejection_is_idempotent(tmp_path):
    loader = PythonLoader()
    record = loader.load(ROOT, "utils/feedback.py:record_feedback")
    load = record.__globals__["load_rejections"]
    context = SimpleNamespace(session=SimpleNamespace(outputs=tmp_path))
    answer = "db.correct 符合需求，就此定下来。db.wrong 不是我想要的数据来源。"
    record(context, answer)
    first = load(context)
    record(context, answer)
    assert load(context) == first
    assert first["rejected_tables"] == ["db.wrong"]


@pytest.mark.parametrize(
    "case",
    json.loads((Path(__file__).parent / "fixtures/legacy_golden_llm_answers.json").read_text()),
)
async def test_legacy_llm_prompts_and_postprocessing_match(case, tmp_path):
    from langchain_core.messages import AIMessage

    requests = []

    class Model:
        def invoke(self, messages):
            requests.append([{"type": m.type, "content": m.content} for m in messages])
            return AIMessage(content=case["reply"])

    (tmp_path / "one.sql").write_text(case["sql"])
    index = tmp_path / "tasks.json"
    index.write_text(
        json.dumps([{"name": "one", "query": case["query"], "golden_sql_path": "one.sql"}])
    )
    cls = PythonLoader().load(ROOT, "hitl/golden_answer.py:GoldenSQLAnswerService")
    context = SimpleNamespace(
        session=SimpleNamespace(outputs=tmp_path), get_model=lambda _: Model()
    )
    result = await cls({"hitl_task_index_path": str(index)}).answer(
        {"query": case["query"], "question": case["question"], "messages": []}, context
    )
    assert result["answer"] == case["answer"]
    assert result["reply_mode"] == case["reply_mode"]
    assert requests == case["requests"]


def test_from_config_reads_nested_auto_answer_fields(index):
    config = read_yaml(ROOT / ".plugin.yaml")["hitl"]
    config.update(hitl_auto_resolve=True, hitl_task_index_path=str(index), hitl_budget=8)
    middleware = HITLMiddleware.from_config(config, root=ROOT, namespace="de-agent")
    assert middleware.answer_mode == "auto" and middleware.answer_service.budget == 8
    assert middleware.answer_service.index_path == str(index)


@pytest.mark.parametrize(
    "field,value",
    [
        ("hitl_auto_resolve", "true"),
        ("hitl_budget", -1),
        ("hitl_budget", True),
        ("hitl_budget", "4"),
    ],
)
def test_nested_auto_answer_fields_are_validated(field, value):
    from dataagent.config.declarations import HITLConfig

    with pytest.raises(ValueError):
        HITLConfig.model_validate({field: value})


@pytest.mark.parametrize("budget", [-1, True, "4"])
def test_golden_resolver_validates_its_budget(index, budget):
    cls = PythonLoader().load(ROOT, "hitl/golden_answer.py:GoldenSQLAnswerService")
    with pytest.raises(ValueError, match="budget"):
        cls({"hitl_task_index_path": str(index), "hitl_budget": budget})


async def test_golden_resolver_owns_deduplication_and_budget(index):
    cls = PythonLoader().load(ROOT, "hitl/golden_answer.py:GoldenSQLAnswerService")
    resolve = cls({"hitl_task_index_path": str(index), "hitl_budget": 2})
    query = "用户事件次数统计"
    history = {"one": {"answer": "原始确认", "question_norm": "q", "query": query}}
    request = {"question": "确认源表？", "question_norm": "q", "query": query, "history": history}
    assert (await resolve.answer(request, None))["action"] == "DEDUP_HIT"
    history["two"] = {"answer": "另一个答复"}
    assert (await resolve.answer(request, None))["action"] == "BUDGET_EXHAUSTED"


async def test_golden_resolver_reuses_last_matching_answer(index):
    cls = PythonLoader().load(ROOT, "hitl/golden_answer.py:GoldenSQLAnswerService")
    resolve = cls({"hitl_task_index_path": str(index)})
    match = {"question_norm": "确认源表", "query": "用户事件次数统计"}
    history = {
        "one": {**match, "answer": "表 A"},
        "two": {**match, "answer": "表 B"},
        "other": {**match, "query": "其他任务", "answer": "表 C"},
    }
    request = {**match, "question": "确认源表？", "history": history}
    assert await resolve.answer(request, None) == {
        "answer": "表 B",
        "action": "DEDUP_HIT",
        "reply_mode": "reused",
    }
