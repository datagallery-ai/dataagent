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
    assert mw.answer_mode == "auto" and mw.answer_budget == 8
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


@pytest.mark.parametrize(
    ("aggregation", "expects_dedup"),
    [
        ("ConcatWithRank(app_id, pos, ',')", False),
        ("concat_ws(',', collect_set(app_id))", True),
    ],
)
def test_sequence_sorting_is_not_mistaken_for_deduplication(aggregation, expects_dedup):
    loader = PythonLoader()
    summarize = loader.load(ROOT, "utils/golden_answers.py:_extract_golden_schema_summary")
    answer = loader.load(ROOT, "utils/golden_answers.py:_answer_output_schema_programmatic")
    sql = f"SELECT imei, {aggregation} AS app_seq FROM db.events GROUP BY imei"

    summary = summarize(sql)
    assert "按任务指定的排序依据排列后拼接" in summary
    assert "通常需同对象去重" not in summary
    assert ("集合语义" in summary) is expects_dedup

    reply = answer(sql, "计划输出2列，按 imei 聚合")
    assert reply
    assert ("序列聚合使用集合语义" in reply) is expects_dedup
    if not expects_dedup:
        assert "序列字段需先去重再拼接" not in reply


def test_concat_with_rank_clarification_preserves_duplicate_sequence_elements():
    loader = PythonLoader()
    answer = loader.load(ROOT, "utils/golden_answers.py:_answer_ambiguity_clarify_programmatic")
    sql = "SELECT imei, bicoredata.ConcatWithRank(app_id, pos, ',') FROM db.events GROUP BY imei"

    reply = answer(sql, "序列内应用ID是否需要去重？")

    assert reply
    assert "保留输入的全部元素" in reply
    assert "函数本身不去重" in reply
    assert "上游聚合或去重" in reply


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
    assert middleware.answer_mode == "auto" and middleware.answer_budget == 3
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
    assert middleware.answer_mode == "auto" and middleware.answer_budget == 8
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


def test_wrapped_task_beats_high_keyword_overlap():
    match = PythonLoader().load(ROOT, "utils/golden_answers.py:_find_best_task_match")
    exact = {"query": "按设备统计应用使用次数，保留重复记录。", "golden_sql_path": "right.sql"}
    distractor = {
        "query": "应用使用次数 资源目录 交付文件 指定格式 用户设备 时间窗口 数据来源",
        "golden_sql_path": "wrong.sql",
    }
    wrapped = exact["query"] + "\n资源目录 交付文件 指定格式 用户设备 时间窗口 数据来源" * 8
    for tasks in ([distractor, exact], [exact, distractor]):
        assert match(wrapped, tasks)[0] == exact


def test_contained_task_prefers_longest_and_rejects_ambiguous_duplicates():
    match = PythonLoader().load(ROOT, "utils/golden_answers.py:_find_best_task_match")
    short = {"query": "统计应用次数", "golden_sql_path": "short.sql"}
    full = {"query": "统计应用次数，按设备聚合", "golden_sql_path": "full.sql"}
    assert match(full["query"] + "\n交付SQL", [short, full])[0] == full
    duplicate = {**full, "golden_sql_path": "other.sql"}
    assert match(full["query"] + "\n交付SQL", [full, duplicate])[0] is None


@pytest.mark.parametrize(
    "sql",
    [
        """WITH totals AS (
            SELECT category, SUM(amount) AS amount FROM events GROUP BY category
        ) SELECT u.user_id, u.category, t.amount
          FROM (SELECT user_id, category FROM events GROUP BY user_id, category) u
          LEFT JOIN totals t ON u.category = t.category""",
        """INSERT INTO report
           SELECT u.user_id, u.category, t.amount
           FROM (SELECT user_id, category FROM events GROUP BY user_id, category) u
           LEFT JOIN (SELECT category, SUM(amount) AS amount
                      FROM events GROUP BY category) t ON u.category = t.category""",
    ],
)
def test_inner_aggregation_does_not_define_final_output_grain(sql):
    loader = PythonLoader()
    infer = loader.load(ROOT, "utils/golden_answers.py:_infer_golden_calliber_traits")
    summarize = loader.load(ROOT, "utils/golden_answers.py:_extract_golden_schema_summary")
    answer = loader.load(ROOT, "utils/golden_answers.py:_answer_output_schema_programmatic")
    assert not infer(sql).get("group_by_keys")
    assert "中间聚合" in summarize(sql)
    reply = answer(sql, "输出3列，user_id、category、amount，确认最终主键和列数")
    assert reply
    assert "单 key 单行" not in reply


def test_output_group_uses_outer_scope_and_keeps_expression_together():
    infer = PythonLoader().load(ROOT, "utils/golden_answers.py:_infer_golden_calliber_traits")
    sql = """WITH totals AS (
        SELECT category, SUM(amount) AS amount FROM events GROUP BY category
    ) SELECT COALESCE(category, 'other'), COUNT(*) FROM totals
      GROUP BY COALESCE(category, 'other') HAVING COUNT(*) > 1 ORDER BY 1"""
    keys = infer(sql)["group_by_keys"]
    assert len(keys) == 1
    assert "COALESCE" in keys[0]
    assert "HAVING" not in keys[0]


def test_unparseable_grain_is_not_guessed_from_partial_group_by():
    infer = PythonLoader().load(ROOT, "utils/golden_answers.py:_infer_golden_calliber_traits")
    assert not infer("SELECT FROM ( GROUP BY category").get("group_by_keys")


@pytest.mark.parametrize(
    ("predicate", "filtered"),
    [
        ("WHERE NOT bicoredata.IsEmpty(d.category)", True),
        ("WHERE f.enabled = 1 AND NOT bicoredata.IsEmpty(d.category)", True),
        ("WHERE f.enabled = 1 OR NOT bicoredata.IsEmpty(d.category)", False),
        ("WHERE NOT bicoredata.IsEmpty(f.category)", False),
    ],
)
def test_join_null_description_only_uses_required_right_side_filter(predicate, filtered):
    describe = PythonLoader().load(ROOT, "utils/golden_answers.py:_describe_left_join_null_filters")
    sql = f"SELECT f.id, d.category FROM facts f LEFT JOIN dims d ON f.id = d.id {predicate}"
    assert ("被过滤" in describe(sql)) is filtered


def test_right_input_filter_is_not_post_join_filter():
    describe = PythonLoader().load(ROOT, "utils/golden_answers.py:_describe_left_join_null_filters")
    sql = """SELECT f.id, d.category FROM facts f
        LEFT JOIN (SELECT id, category FROM dims WHERE NOT IsEmpty(category)) d
        ON f.id = d.id"""
    result = describe(sql)
    assert "在该层保留" in result
    assert "被过滤" not in result
