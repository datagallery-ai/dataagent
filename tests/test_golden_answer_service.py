"""Characterization against main_legacy@7b2abeff and native plugin loading."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage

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


def _service():
    return PythonLoader().load(ROOT, "hitl/golden_answer.py:GoldenSQLAnswerService")


def _context(tmp_path, model=None):
    return SimpleNamespace(session=SimpleNamespace(outputs=tmp_path), get_model=lambda _: model)


async def test_declared_table_selection_beats_column_keyword_misroute(index, tmp_path):
    """The 2026-12-18 run's escape shape: a source-table choice whose text mentions
    输出列数 is stolen into the output-schema lane and the table ask goes unanswered.
    A declared question_type must route deterministically instead."""
    question = "数据源用 db.events 还是 db.logs？两者输出列数不同，选哪个源表？"
    service = _service()({"hitl_task_index_path": str(index)})

    declared_dir = tmp_path / "declared"
    declared_dir.mkdir()
    declared = await service.answer(
        {
            "query": "用户事件次数统计",
            "question": question,
            "metadata": {"question_type": "TABLE_SELECTION"},
            "messages": [],
        },
        _context(declared_dir),
    )
    assert declared["action"] == "TABLE_CONFIRM"
    assert declared["reply_mode"].startswith("programmatic")
    assert "db.events" in declared["answer"]
    assert "符合我的需求" in declared["answer"]

    undeclared_dir = tmp_path / "undeclared"
    undeclared_dir.mkdir()
    undeclared = await service.answer(
        {"query": "用户事件次数统计", "question": question, "messages": []},
        _context(undeclared_dir),
    )
    assert undeclared["action"] == "OUTPUT_SCHEMA_PREVIEW"
    assert "符合我的需求" not in undeclared["answer"]
    # 保底层：误路由答复没有任何候选表判定时，出口必须追加自行选定指令——
    # 表选择问永远拿到决策信号（点名候选或明确的自行推进指令）
    assert "没有给出源表判定" in undeclared["answer"]
    assert "自行比对候选表" in undeclared["answer"]


@pytest.mark.parametrize(
    ("question", "answer", "expected"),
    [
        # 2026-12-18 轮逃逸形：表选择问被误路由，答复只给口径/列数内容
        (
            "方案A 使用 dwd.event_v1 表，方案B 使用 dwd.event_v2 表，源表选哪个？",
            "标识字段建议用 imei。",
            True,
        ),
        (
            "数据源从 db.a、db.b、db.c 三选一，请确认",
            "时间窗口含当天。",
            True,
        ),
        (
            "我检索到 3 个候选表：biads.ads_x_dm、biads.ads_y_dm、biads.ads_z_dm，"
            "作为源表是否可行？",
            "目标粒度按日即可。",
            True,
        ),
        # 两表对比的输出列问（无选择信号）不触发
        ("对比 db.a 和 db.b 两表的字段结构，输出应包含哪些列？", "期望输出 3 列。", False),
        # 答复已点名候选表 = 已有决策信号
        (
            "方案A 使用 dwd.event_v1 表，方案B 使用 dwd.event_v2 表，源表选哪个？",
            "就用 dwd.event_v1，其余放弃。",
            False,
        ),
        # 答复已含自行决定指令
        (
            "方案A 使用 dwd.event_v1 表，方案B 使用 dwd.event_v2 表，源表选哪个？",
            "请基于元数据自主判断并继续。",
            False,
        ),
        # 单候选表（表确认而非表选择）不触发
        ("请确认源表 db.events", "就用它。", False),
        # 无候选表的表选择问（无处点名）不触发
        ("源表选哪个？", "请自行决定。", False),
    ],
)
def test_table_choice_backstop_trigger(question, answer, expected):
    check = PythonLoader().load(
        ROOT, "utils/golden_answers.py:_table_choice_ask_needs_decision_signal"
    )
    assert check(question, answer) is expected


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ("TABLE_CONFIRM", "TABLE_CONFIRM"),
        ("应该是 TABLE_CONFIRM。", "TABLE_CONFIRM"),
        ("UNA", "UNA"),
        ("不是 OUTPUT_SCHEMA_PREVIEW 而是 TABLE_CONFIRM", None),
        ("这个问题我无法分类", None),
        ("", None),
        (None, None),
    ],
)
def test_classified_action_parse(reply, expected):
    parse = PythonLoader().load(ROOT, "utils/golden_answers.py:_parse_classified_action")
    assert parse(reply) is expected


class _ClassifyingModel:
    """Returns a valid classification only for classification prompts."""

    def __init__(self, classification="TABLE_CONFIRM"):
        self.requests = []
        self.classification = classification

    def invoke(self, messages):
        self.requests.append([{"type": m.type, "content": m.content} for m in messages])
        if "只输出类别名" in messages[0].content:
            return AIMessage(content=self.classification)
        return AIMessage(content="好的，请继续。")


@pytest.mark.parametrize(
    ("text", "primary_action", "expected"),
    [
        ("## 待确认2：时间窗口是否包含当天？", "TABLE_CONFIRM", "caliber"),
        ("## 待确认3：统计主键使用 user_id 还是 device_id？", "TABLE_CONFIRM", "caliber"),
        ("## 待确认4：交付目录需要包含哪些文件？", "TABLE_CONFIRM", "gap"),
        ("## 背景：本表记录用户事件流水。", "TABLE_CONFIRM", None),
    ],
)
def test_question_part_signature_caliber_and_gap(text, primary_action, expected):
    """Hole 1: ask-form sections matching no signature regex default to gap
    (unrecognized sub-questions are no longer silently dropped); pure caliber
    sub-questions are marked caliber for the golden-answerability check."""
    signature = PythonLoader().load(ROOT, "utils/golden_answers.py:_question_part_signature")
    assert signature(text, primary_action) == expected


class _GapTopupModel:
    """Records prompts and answers gap top-up calls with a canned reply."""

    def __init__(self, reply="时间口径：按任务指定的时间范围统计。"):
        self.requests = []
        self.reply = reply

    def invoke(self, messages):
        self.requests.append([{"type": m.type, "content": m.content} for m in messages])
        return AIMessage(content=self.reply)


async def test_multipart_gap_topup_answers_unrecognized_section(index, tmp_path):
    """The compound-question coverage hole: an ask-form section that matches
    no signature regex used to be silently skipped. It must default into the
    gap top-up so the agent gets an answer to every structured sub-question."""
    question = "## 待确认1：源表选 db.events 吗？\n## 待确认2：交付目录需要包含哪些文件？"
    model = _GapTopupModel(reply="交付目录以任务说明的产物清单为准。")
    service = _service()({"hitl_task_index_path": str(index)})
    result = await service.answer(
        {
            "query": "用户事件次数统计",
            "question": question,
            "metadata": {"question_type": "TABLE_SELECTION"},
            "messages": [],
        },
        _context(tmp_path, model),
    )
    assert result["reply_mode"] == "programmatic+gap_llm"
    assert "db.events" in result["answer"]
    assert "交付目录需要包含哪些文件？" in model.requests[0][0]["content"]
    assert "交付目录以任务说明的产物清单为准。" in result["answer"]


async def test_multipart_caliber_section_gaps_when_golden_cannot_answer(index, tmp_path):
    """The caliber sub-hole: the fixture golden has no time field, so the
    main answer's _with_caliber append cannot answer a time-window section.
    The section must reach the gap top-up instead of going silent."""
    question = "## 待确认1：源表选 db.events 吗？\n## 待确认2：时间窗口是否包含当天？"
    model = _GapTopupModel()
    service = _service()({"hitl_task_index_path": str(index)})
    result = await service.answer(
        {
            "query": "用户事件次数统计",
            "question": question,
            "metadata": {"question_type": "TABLE_SELECTION"},
            "messages": [],
        },
        _context(tmp_path, model),
    )
    assert result["reply_mode"] == "programmatic+gap_llm"
    assert "时间窗口是否包含当天？" in model.requests[0][0]["content"]
    assert "按任务指定的时间范围统计" in result["answer"]


async def test_multipart_caliber_section_covered_by_main_append(tmp_path):
    """Golden WITH a time field: the main answer's caliber append answers the
    time section, so the section is skipped and the gap LLM is never called."""
    (tmp_path / "golden").mkdir()
    (tmp_path / "golden/one.sql").write_text(
        "SELECT user_id, COUNT(*) AS cnt FROM db.events "
        "WHERE pt_d >= '${start_time,-7,yyyyMMdd}' AND pt_d < '$date' GROUP BY user_id"
    )
    index = tmp_path / "tasks.json"
    index.write_text(
        json.dumps(
            [{"name": "one", "query": "用户事件次数统计", "golden_sql_path": "golden/one.sql"}]
        )
    )
    question = "## 待确认1：源表选 db.events 吗？\n## 待确认2：时间窗口是否包含当天？"
    model = _GapTopupModel()
    service = _service()({"hitl_task_index_path": str(index)})
    result = await service.answer(
        {
            "query": "用户事件次数统计",
            "question": question,
            "metadata": {"question_type": "TABLE_SELECTION"},
            "messages": [],
        },
        _context(tmp_path, model),
    )
    assert result["reply_mode"] == "programmatic"
    assert "时间口径" in result["answer"]
    assert model.requests == []


async def test_multipart_gap_topup_degrades_without_model(index, tmp_path):
    """Without a model the gap top-up is a no-op: the main answer stands."""
    question = "## 待确认1：源表选 db.events 吗？\n## 待确认2：交付目录需要包含哪些文件？"
    service = _service()({"hitl_task_index_path": str(index)})
    result = await service.answer(
        {
            "query": "用户事件次数统计",
            "question": question,
            "metadata": {"question_type": "TABLE_SELECTION"},
            "messages": [],
        },
        _context(tmp_path, None),
    )
    assert result["reply_mode"] == "programmatic"
    assert "db.events" in result["answer"]
    assert "交付目录" not in result["answer"]


async def test_clause_path_caliber_gap_when_golden_cannot_answer(index, tmp_path):
    """The clause fallback (no markdown headers) routes golden-unanswerable
    caliber clauses to the gap top-up as well."""
    question = "请确认源表 db.events 作为输入。另外时间窗口是否包含当天？"
    model = _GapTopupModel()
    service = _service()({"hitl_task_index_path": str(index)})
    result = await service.answer(
        {
            "query": "用户事件次数统计",
            "question": question,
            "metadata": {"question_type": "TABLE_SELECTION"},
            "messages": [],
        },
        _context(tmp_path, model),
    )
    assert result["reply_mode"] == "programmatic+gap_llm"
    assert "时间窗口是否包含当天？" in model.requests[0][0]["content"]


async def test_llm_escalation_reclassifies_una_table_ask(index, tmp_path):
    """Keyword chain rejects this table-choice ask to UNA (no keywords, no
    convergence markers); the LLM fallback must reclassify it so the agent
    gets a table decision instead of a canned refusal."""
    question = "这两张表 biads.ads_event_a_dm / biads.ads_event_b_dm 我拿不准，你定一个吧？"
    out = tmp_path / "escalated"
    out.mkdir()
    model = _ClassifyingModel()
    service = _service()({"hitl_task_index_path": str(index)})
    result = await service.answer(
        {"query": "用户事件次数统计", "question": question, "messages": []},
        _context(out, model),
    )
    assert result["action"] == "TABLE_CONFIRM"
    assert result["action_source"] == "llm_classified"
    assert result["reply_mode"].startswith("programmatic")
    assert len(model.requests) == 1
    # Zero-leak: the classification prompt carries the question text only —
    # no golden SQL, no task query, no message history.
    classification_prompt = model.requests[0][0]["content"]
    assert "SELECT" not in classification_prompt
    assert "用户事件次数统计" not in classification_prompt
    # The reply names both agent-provided candidates (rejection is a decision).
    assert "biads.ads_event_a_dm" in result["answer"]
    assert "biads.ads_event_b_dm" in result["answer"]


async def test_llm_escalation_fixes_column_keyword_misroute(index, tmp_path):
    """The 列数-keyword misroute: with a working classification LLM the table
    ask lands in TABLE_CONFIRM and gets a real decision signal."""
    question = "数据源用 db.events 还是 db.logs？两者输出列数不同，选哪个源表？"
    out = tmp_path / "fixed"
    out.mkdir()
    model = _ClassifyingModel()
    service = _service()({"hitl_task_index_path": str(index)})
    result = await service.answer(
        {"query": "用户事件次数统计", "question": question, "messages": []},
        _context(out, model),
    )
    assert result["action"] == "TABLE_CONFIRM"
    assert result["action_source"] == "llm_classified"
    assert "db.events" in result["answer"]
    assert "符合我的需求" in result["answer"]
    assert len(model.requests) == 1


async def test_llm_escalation_degrades_to_keyword_action_when_unavailable(index, tmp_path):
    """Without a model the escalation must be a no-op: keyword action stands and
    the backstop still guarantees the decision signal."""
    question = "数据源用 db.events 还是 db.logs？两者输出列数不同，选哪个源表？"
    out = tmp_path / "degraded"
    out.mkdir()
    service = _service()({"hitl_task_index_path": str(index)})
    result = await service.answer(
        {"query": "用户事件次数统计", "question": question, "messages": []},
        _context(out, None),
    )
    assert result["action"] == "OUTPUT_SCHEMA_PREVIEW"
    assert result["action_source"] == "keyword"
    assert "没有给出源表判定" in result["answer"]


async def test_declared_final_review_routes_caliber_review_prompt(tmp_path):
    """FINAL_REVIEW must reach the caliber-review prompt even when the question
    text lacks the 口径最终检视 marker; undeclared the same text falls to UNA."""
    (tmp_path / "one.sql").write_text(
        "SELECT user_id, COUNT(*) AS cnt FROM db.events "
        "WHERE pt_d >= '${start_time,-7,yyyyMMdd}' AND pt_d < '$date' GROUP BY user_id"
    )
    index = tmp_path / "tasks.json"
    index.write_text(
        json.dumps([{"name": "one", "query": "用户事件次数统计", "golden_sql_path": "one.sql"}])
    )
    question = (
        "已确认口径摘要：统计维度按账号，时间取近 7 天。请核对是否完整正确，确认后我生成 SQL。"
    )
    requests = []

    class Model:
        def invoke(self, messages):
            requests.append([{"type": m.type, "content": m.content} for m in messages])
            return AIMessage(content="确认，按此生成。")

    service = _service()({"hitl_task_index_path": str(index)})
    declared_dir = tmp_path / "declared"
    declared_dir.mkdir()
    declared = await service.answer(
        {
            "query": "用户事件次数统计",
            "question": question,
            "metadata": {"question_type": "FINAL_REVIEW"},
            "messages": [],
        },
        _context(declared_dir, Model()),
    )
    assert declared["action"] == "AMBIGUITY_CLARIFY"
    assert declared["reply_mode"] == "llm"
    assert len(requests) == 1
    assert "核对【已确认口径摘要】" in requests[0][0]["content"]

    undeclared_dir = tmp_path / "undeclared"
    undeclared_dir.mkdir()
    undeclared = await service.answer(
        {"query": "用户事件次数统计", "question": question, "messages": []},
        _context(undeclared_dir, Model()),
    )
    assert undeclared["action"] == "UNA"
    assert undeclared["reply_mode"] == "programmatic"
    assert len(requests) == 2
    assert "只输出类别名" in requests[1][0]["content"]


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


@pytest.mark.parametrize(
    "review_record",
    [
        # 新记录：metadata 保留声明类型，预算闸门直接识别
        {
            "question": "已确认口径摘要，请核对。",
            "answer": "确认。",
            "metadata": {"question_type": "FINAL_REVIEW"},
        },
        # 旧记录：无 metadata，按「口径最终检视」文本标记识别
        {"question": "口径最终检视：请核对已确认口径摘要。", "answer": "确认。"},
    ],
)
async def test_budget_exempts_declared_final_review_only_once(index, tmp_path, review_record):
    """P2a 回归：预算耗尽后，措辞不带「口径最终检视」的声明式 FINAL_REVIEW
    仍放行一次；历史中已完成的检视（新记录看 metadata、旧记录看文本标记）
    阻止第二次放行。"""
    cls = PythonLoader().load(ROOT, "hitl/golden_answer.py:GoldenSQLAnswerService")
    resolve = cls({"hitl_task_index_path": str(index), "hitl_budget": 1})
    query = "用户事件次数统计"
    question = "已确认口径摘要：统计维度按账号。请核对是否完整正确，确认后我生成 SQL。"
    requests = []

    class Model:
        def invoke(self, messages):
            requests.append([{"type": m.type, "content": m.content} for m in messages])
            return AIMessage(content="确认，按此生成。")

    history = {"one": {"question": "普通问题，请确认。", "answer": "原始确认", "query": query}}
    review_request = {
        "question": question,
        "question_norm": "检视",
        "query": query,
        "metadata": {"question_type": "FINAL_REVIEW"},
        "history": history,
        "messages": [],
    }
    first = await resolve.answer(review_request, _context(tmp_path, Model()))
    assert first["action"] == "AMBIGUITY_CLARIFY"
    assert first["reply_mode"] == "llm"
    assert len(requests) == 1

    history["review"] = {"question_norm": "检视", "query": query, **review_record}
    second = await resolve.answer(
        {**review_request, "question_norm": "检视二"}, _context(tmp_path, Model())
    )
    assert second["action"] == "BUDGET_EXHAUSTED"
    assert len(requests) == 1


async def test_dedup_requires_matching_declared_type(index, tmp_path):
    """P2b 回归：去重键含声明类型——OTHER 时代的列数答复不满足 TABLE_SELECTION
    声明请求（不再复用旧列数答复）；同类型声明才复用历史答复。"""
    cls = PythonLoader().load(ROOT, "hitl/golden_answer.py:GoldenSQLAnswerService")
    resolve = cls({"hitl_task_index_path": str(index)})
    query = "用户事件次数统计"
    history = {"one": {"answer": "期望输出 3 列。", "question_norm": "确认源表", "query": query}}
    request = {
        "question": "请确认源表 db.events",
        "question_norm": "确认源表",
        "query": query,
        "metadata": {"question_type": "TABLE_SELECTION"},
        "history": history,
        "messages": [],
    }
    fresh = await resolve.answer(request, _context(tmp_path))
    assert fresh["action"] == "TABLE_CONFIRM"
    assert "db.events" in fresh["answer"]
    assert "期望输出 3 列。" not in fresh["answer"]

    history["two"] = {
        "question_norm": "确认源表",
        "query": query,
        "answer": "表 A",
        "metadata": {"question_type": "TABLE_SELECTION"},
    }
    assert await resolve.answer(request, _context(tmp_path)) == {
        "answer": "表 A",
        "action": "DEDUP_HIT",
        "reply_mode": "reused",
    }
