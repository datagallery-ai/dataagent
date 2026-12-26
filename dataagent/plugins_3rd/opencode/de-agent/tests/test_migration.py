"""Offline integration tests for the hook/MCP handoffs. Never use live credentials."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from hooks import history_sql, hitl, ir, metadata, prompt
from servers import checks_server as checks
from servers import dataops_server as ops
from servers.common.checks import hitl_state, ir_state
from servers.common.checks import lifecycle as life
from servers.common.checks.word_roots import validate_word_roots
from servers.common.config import load_config
from servers.common.dataops import rewrite, workflow
from servers.common.dataops.compare import compare_rows
from servers.common.dataops_client import DataOpsClient, DataOpsError
from servers.common.history_sql import corpus_files, write_corpus
from servers.common.session_paths import active_delivery_artifacts, save_evidence

DDL = """CREATE EXTERNAL TABLE IF NOT EXISTS biads.ads_result (
user_id STRING COMMENT '用户', cnt BIGINT COMMENT '计数'
) COMMENT '结果表' PARTITIONED BY (pt_d STRING COMMENT '天分区') STORED AS ORC"""
DML = "INSERT OVERWRITE biads.ads_result PARTITION (pt_d='$date') SELECT user_id, COUNT(*) AS cnt FROM src GROUP BY user_id"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    cfg = replace(
        load_config(),
        dataops_enabled=False,
        ir_enabled=False,
        dataops_mock=False,
        auto_resolve=False,
    )
    for module in (checks, ops):
        monkeypatch.setattr(module, "_workspace", lambda: tmp_path)
        monkeypatch.setattr(module, "_config", lambda: cfg)
    for module in (hitl, history_sql, ir, prompt, metadata):
        monkeypatch.setattr(module, "workspace", lambda *a, **kw: tmp_path)
        monkeypatch.setattr(module, "load_config", lambda: cfg)
    monkeypatch.setattr(ops, "_semantic_client", lambda: None)
    monkeypatch.setattr(DataOpsClient, "_call", lambda *a, **kw: pytest.fail("network"))
    (tmp_path / "create_a.sql").write_text(DDL)
    (tmp_path / "insert_a.sql").write_text(DML)
    life.bind(tmp_path, life.begin(tmp_path, dict(message_id="0"), "生成用户特征"), "new")
    return cfg


def test_same_prompt_and_retry(tmp_path):
    msg = dict(session_id="s", message_id="1")
    for i in (1, 1, 2):
        t = life.begin(tmp_path, dict(msg, message_id=str(i)), "继续")
        life.bind(tmp_path, t, "continue")
    assert life.ir_session.read_session(tmp_path)["queries"] == ["生成用户特征", "继续", "继续"]
    life.bind(tmp_path, life.begin(tmp_path, {}, "查看"), "inspect")
    assert "查看" not in life.ir_session.read_session(tmp_path)["queries"]


def ask(question, answer):
    hitl.record_ask_user(
        dict(
            tool_name="AskUserQuestion",
            tool_input=dict(questions=[dict(question=question)]),
            tool_response=dict(answer=answer),
        )
    )


def test_human_purpose(tmp_path):
    ask("【time_context】时间窗口？", "7 天")
    assert not checks.mark_hitl_ready("final")["ok"]
    ask("【最终确认】交付？", "需要修改")
    assert not hitl_state.is_confirmed(tmp_path, "final")
    ask("【最终确认】交付？", "确认")
    assert hitl_state.is_confirmed(tmp_path, "final")
    life.bind(tmp_path, life.begin(tmp_path, {}, "改成30天"), "continue")
    assert not hitl_state.is_confirmed(tmp_path, "final")


def test_tables(tmp_path):
    ask("【选表】", "拒绝 db.a 确认 db.b")
    assert life.read_rejected(tmp_path) == ["db.a"]
    ask("【选表】", "恢复 db.a 撤销 db.b")
    assert set(life.read_confirmed(tmp_path)) == {"db.a"}
    assert life.read_rejected(tmp_path) == []


def test_cached_selection(tmp_path, monkeypatch):
    ask("【选表】", "拒绝 db.a")
    monkeypatch.setattr(
        metadata, "_read_cache", lambda *a: dict(tables=[dict(table="db.a"), dict(table="db.b")])
    )
    result = metadata.prepare_recall(
        dict(
            tool_name="Agent",
            tool_input=dict(
                subagent_type="de-agent:metadata-recall", description="召回", prompt="候选"
            ),
        )
    )
    assert "db.b" in str(result) and "db.a" not in str(result)


def test_budget(tmp_path, monkeypatch, isolated):
    monkeypatch.setattr(
        prompt, "load_config", lambda: replace(isolated, delivery_policy=dict(max_model_calls=10))
    )
    assert not prompt.budget_notice({})
    assert prompt.budget_notice(dict(model_call_count=8))
    assert not prompt.budget_notice(dict(model_call_count=9))


def test_nl2sql(tmp_path):
    payload = dict(
        tool_name="Agent",
        tool_input=dict(
            subagent_type="de-agent:nl2sql",
            prompt=json.dumps(dict(question="生成 db.dst", source_table=["db.src"])),
        ),
    )
    assert "deny" in str(history_sql.prepare_nl2sql(payload))
    save_evidence(tmp_path, "schema", "db.src", {"db.src.id": {"type": "string"}})
    save_evidence(tmp_path, "joins", ["db.src", "db.other"], {"k": "id"})
    out = history_sql.prepare_nl2sql(payload)["hookSpecificOutput"]["updatedInput"]
    request = json.loads(out["prompt"])
    assert request["schema_evidence"]["db.src"] and not request["join_evidence"]


USER_KEY = {
    "components": [
        {"field_ref": "user_id", "semantic_role": "用户", "null_semantics": "reject_record"}
    ],
    "uniqueness_scope": "final_dataset",
}


def complete_fields(**entries):
    """Supply explicit abstentions for field groups outside the test scenario."""
    return {
        name: entries.get(name, {"value": None, "rationale": f"测试需求未涉及 {name}"})
        for name in ir_state.FIELD_IDS
    }


def test_ir_accumulates_until_all_groups_reviewed(tmp_path, isolated, monkeypatch):
    from servers.common.checks.ir_schema import _catalog

    cfg = replace(isolated, ir_enabled=True, non_interactive=True)
    monkeypatch.setattr(checks, "_config", lambda: cfg)
    monkeypatch.setattr(ir, "load_config", lambda: cfg)
    first = checks.read_ir()
    assert first["missing_fields"] == list(ir_state.FIELD_IDS)
    part = checks.update_ir_fields({"identity": USER_KEY}, operation_id=first["operation_id"])
    assert part["status"] == "extract" and part["next"] == "ir-extract"
    assert part["missing_fields"] == list(ir_state.FIELD_IDS[1:])
    assert checks.read_ir() == part
    assert not ir_state.read_fields(tmp_path)
    assert checks.review_ir(part["operation_id"], [])["status"] == "invalid_transition"
    assert ir.ensure_ir_ready(
        {"tool_name": "Agent", "tool_input": {"subagent_type": "de-agent:nl2sql"}}
    )
    remaining = {
        f["field_id"]: f["few_shots"][0]["output"]
        for f in _catalog()["fields"]
        if f["field_id"] != "identity"
    }
    assert (
        checks.update_ir_fields(remaining, operation_id=first["operation_id"])["status"] == "stale"
    )
    rest = checks.update_ir_fields(remaining, operation_id=part["operation_id"])
    assert rest["status"] == "review" and not rest["missing_fields"]
    assert not ir_state.read_fields(tmp_path)
    assert checks.review_ir(rest["operation_id"], [])["status"] == "committed"
    loaded = checks.read_ir()
    assert loaded["status"] == "loaded"
    assert loaded["fields"]["identity"]["value"] == USER_KEY
    assert all(loaded["fields"][f]["value"] for f in ir_state.FIELD_IDS)
    assert ir_state.read_fields(tmp_path) == loaded["fields"]


def test_legacy_identity_only_reopens_and_can_be_completed(tmp_path, isolated, monkeypatch):
    cfg = replace(isolated, ir_enabled=True)
    monkeypatch.setattr(checks, "_config", lambda: cfg)
    op = checks.read_ir()["operation_id"]
    old = checks.update_ir_fields({"identity": USER_KEY}, operation_id=op)
    ir_state.write_fields(tmp_path, old["fields"])
    life.write_json(
        tmp_path / "state/ir_snapshot.json",
        {**life.snapshot(tmp_path), "status": "committed", "revision": 1},
    )
    retry = checks.read_ir()
    assert retry["status"] == "extract" and retry["fields"] == old["fields"]
    assert not ir_state.read_fields(tmp_path)
    assert retry["operation_id"] != old["operation_id"]
    batch = complete_fields()
    del batch["identity"]
    batch["sequence"] = {"value": None}
    step = checks.update_ir_fields(batch, operation_id=retry["operation_id"])
    assert step["missing_fields"] == ["sequence"]
    review = checks.update_ir_fields(
        {"sequence": {"value": None, "rationale": "输出标量计数，不涉及序列"}},
        operation_id=step["operation_id"],
    )
    assert checks.review_ir(review["operation_id"], [])["revision"] == 2


def test_partial_draft_expires_on_changed_evidence(tmp_path, isolated, monkeypatch):
    monkeypatch.setattr(checks, "_config", lambda: replace(isolated, ir_enabled=True))
    first = checks.read_ir()
    a = checks.update_ir_fields({"identity": USER_KEY}, operation_id=first["operation_id"])
    save_evidence(tmp_path, "schema", "db.src", {"db.src.user_id": {"type": "string"}})
    again = checks.read_ir()
    assert again["operation_id"] != a["operation_id"]
    assert not again["fields"] and again["missing_fields"] == list(ir_state.FIELD_IDS)


@pytest.mark.parametrize("wrap", [True, False])
def test_ir_preserves_template_values_and_metadata(tmp_path, isolated, monkeypatch, wrap):
    from servers.common.checks.ir_schema import _catalog

    cfg = replace(isolated, ir_enabled=True, non_interactive=True)
    monkeypatch.setattr(checks, "_config", lambda: cfg)
    values = {f["field_id"]: f["writable_template"]["value"] for f in _catalog()["fields"]}
    values["identity"] = USER_KEY
    assert set(values) == set(ir_state.FIELD_IDS)
    fields = {k: {"value": v} if wrap else dict(v) for k, v in values.items()}
    for name, entry in fields.items():
        entry["rationale"] = f"已核对 {name}，模板未涉及的属性留空"
    fields["identity"]["rationale"] = "按用户统计"
    op = checks.read_ir()["operation_id"]
    review = checks.update_ir_fields(fields, operation_id=op, source="ir-extract")
    assert review["status"] == "review", review
    assert not ir_state.read_fields(tmp_path)
    assert checks.review_ir(review["operation_id"], [])["status"] == "committed"
    written = ir_state.read_fields(tmp_path)
    assert {k: v["value"] for k, v in written.items()} == values
    assert written["identity"]["rationale"] == "按用户统计"
    assert checks.read_ir()["fields"] == written


@pytest.mark.parametrize("enabled", [True, False])
def test_reject_empty_ir_and_retry(tmp_path, isolated, monkeypatch, enabled):
    monkeypatch.setattr(checks, "_config", lambda: replace(isolated, ir_enabled=enabled))
    op = checks.read_ir().get("operation_id", "")
    for bad in (
        {k: {"value": None} for k in ir_state.FIELD_IDS},
        {"identity": {"value": {"components": [], "uniqueness_scope": None}}},
        {"identity": {"value": None, "components": []}},
        {"identity": {"unknown": "user_id"}},
        {"identity": {"field_id": "sources", "value": USER_KEY}},
    ):
        out = checks.update_ir_fields(bad, operation_id=op)
        assert not out["ok"] and out["errors"]
        assert not ir_state.read_fields(tmp_path)
    res = checks.update_ir_fields(complete_fields(identity=USER_KEY), operation_id=op)
    if enabled:
        assert res["status"] == "review"
        assert checks.review_ir(res["operation_id"], [])["status"] == "committed"
    assert ir_state.read_fields(tmp_path)["identity"]["value"] == USER_KEY


def test_noninteractive_ir_cannot_commit_only_questions(tmp_path, isolated, monkeypatch):
    cfg = replace(
        isolated, ir_enabled=True, non_interactive=True, hitl=replace(isolated.hitl, enabled=True)
    )
    monkeypatch.setattr(checks, "_config", lambda: cfg)
    op = checks.read_ir()["operation_id"]
    question = {"value": None, "unresolved": ["统计主体"], "question": "按用户还是设备？"}
    out = checks.update_ir_fields({"identity": question}, operation_id=op)
    assert out["status"] == "schema_invalid"
    assert checks.read_ir()["operation_id"] == op


def test_retry_legacy_empty_snapshot(tmp_path, isolated, monkeypatch):
    monkeypatch.setattr(checks, "_config", lambda: replace(isolated, ir_enabled=True))
    old = checks.read_ir()["operation_id"]
    empty = {k: {"value": None} for k in ir_state.FIELD_IDS}
    ir_state.write_fields(tmp_path, empty)
    life.write_json(
        tmp_path / "state/ir_snapshot.json",
        {**life.snapshot(tmp_path), "status": "committed", "revision": 1, "fields": empty},
    )
    retry = checks.read_ir()
    assert retry["status"] == "extract" and retry["operation_id"] != old
    assert not retry["prior"] and not ir_state.read_fields(tmp_path)


def test_refresh_review(tmp_path, isolated, monkeypatch):
    cfg = replace(isolated, ir_enabled=True, ir_policy=dict(consistency_policy="enforce"))
    monkeypatch.setattr(checks, "_config", lambda: cfg)
    a = checks.read_ir()
    assert a == checks.read_ir()
    b = checks.update_ir_fields(
        complete_fields(identity={"value": USER_KEY}), operation_id=a["operation_id"]
    )
    assert b["status"] == "review" and not ir_state.read_fields(tmp_path)
    c = checks.review_ir(b["operation_id"], [dict(field="sequence", reason="缺少排序")])
    assert c["status"] == "repair"
    d = checks.update_ir_fields(
        {"sequence": {"unresolved": ["排序"], "question": "【sequence】如何排序？"}},
        operation_id=c["operation_id"],
    )
    assert checks.review_ir(d["operation_id"], [])["revision"] == 1
    assert checks.read_ir()["status"] == "loaded"
    life.bind(tmp_path, life.begin(tmp_path, {}, "7 天"), "continue")
    assert checks.read_ir()["prior"]["sequence"]
    assert checks.review_ir(d["operation_id"], [])["status"] == "stale"


@pytest.mark.parametrize(
    "policy,status", [("strict", "blocked"), ("fallback_without_ir", "fallback_without_ir")]
)
def test_expired_and_failure(tmp_path, isolated, monkeypatch, policy, status):
    cfg = replace(
        isolated, ir_enabled=True, ir_policy=dict(evidence_ttl_seconds=60, failure_policy=policy)
    )
    save_evidence(tmp_path, "schema", "db.src", {"id": {}})

    def step(**kw):
        return life.refresh(tmp_path, cfg, **kw)

    a = step()
    b = step(operation=a["operation_id"], fields=complete_fields(identity={"value": USER_KEY}))
    assert step(operation=b["operation_id"], review=[])["ok"]
    now = life.time.time()
    monkeypatch.setattr(life.time, "time", lambda: now + 61)
    c = step()
    assert c["status"] == "extract" and not c["prior"] and not c["evidence"]
    assert step(operation=c["operation_id"], error="timeout")["status"] == status
    assert not ir_state.read_fields(tmp_path)


@pytest.mark.parametrize("policy", ["eager", "on_consume"])
def test_task_events(tmp_path, isolated, monkeypatch, policy):
    cfg = replace(isolated, ir_enabled=True, ir_policy=dict(refresh_policy=policy))
    monkeypatch.setattr(ir, "load_config", lambda: cfg)
    event = dict(tool_name="TaskUpdate", tool_input=dict(taskId="a", status="completed"))
    assert bool(ir.update_ir(event)) == (policy == "eager")
    assert ir.update_ir(event) is None
    assert life.refresh(tmp_path, cfg)["status"] == "extract"


def test_history_refresh(tmp_path):
    root = tmp_path / "corpus"

    def entry(val):
        return dict(
            guid="1",
            attributes=dict(target_table="db.t", expression="SELECT 1", sql_process_properties=val),
        )

    write_corpus(
        [entry(dict(type="jsonb", value='{"is_verified":"TRUE"}'))], root, verified_only=True
    )
    assert len(corpus_files(root)) == 1
    result = write_corpus(
        [entry(None), entry("???"), entry(dict(is_verified=1))], root, verified_only=True
    )
    assert result.unrecognized_properties == 1 and result.unverified == 2
    assert not corpus_files(root) and not list(root.glob("*.sql"))


def test_roots(tmp_path):
    path = tmp_path / "roots.csv"
    path.write_text("")
    items = [dict(english_name=f"r{i}") for i in range(21)]
    assert validate_word_roots(items, path)["pass"] is None
    path.write_text(
        "词根英文名,词根中文名,描述,词根类型,特殊词根规则,词根简称\nroot,用户,用户,通用,,r0\n"
    )
    result = validate_word_roots(items + [items[0]], path)
    assert result["batches"] == 2 and not result["pass"]
    assert result["results"][21]["match_type"] == "abbreviation"


def prepare():
    return checks.sql_candidate("prepare", ddl_path="create_a.sql", dml_path="insert_a.sql")


def test_rule_block(tmp_path):
    (tmp_path / "insert_a.sql").write_text(DML.replace("ads_result", "other"))
    assert checks.check_sql("create_a.sql", "insert_a.sql", "delivery")["status"] == "BLOCKED"
    assert not active_delivery_artifacts(tmp_path)


def test_string_repair(tmp_path):
    expr = "COALESCE(CAST(user_id AS STRING), '')"
    bad = DML.replace("user_id,", expr + " AS user_id,")
    path = tmp_path / "insert_a.sql"
    path.write_text(bad)
    a = prepare()
    issue = next(i for i in a["units"]["single"]["issues"] if i["rule_id"] == "STRING_COALESCE")
    fix = dict(
        version=a["version"],
        issue_id=issue["issue_id"],
        edits=[dict(file="dml", old_text=expr + " AS user_id", new_text="user_id")],
        reason="去掉字符串回退",
    )
    b = checks.sql_candidate("patch", a["operation_id"], patch=fix)
    assert b.get("status") == "ready", b
    assert path.read_text() == bad
    assert not checks.sql_candidate("patch", a["operation_id"], patch=fix)["ok"]
    assert checks.sql_candidate("publish", a["operation_id"])["passed"]
    assert path.read_text() == DML


def test_publish_and_rename(tmp_path):
    a = prepare()
    assert checks.sql_candidate("publish", a["operation_id"])["passed"]
    assert not checks.rename_file("create_a.sql", "insert_a.sql")["ok"]
    assert not checks.rename_file("create_a.sql", "../evil.sql")["ok"]
    assert checks.rename_file("create_a.sql", "sql/create_c.sql")["ok"]
    assert active_delivery_artifacts(tmp_path)[0]["ddl"] == "sql/create_c.sql"


def test_concurrent_edit(tmp_path):
    a = prepare()
    (tmp_path / "insert_a.sql").write_text("changed")
    assert not checks.sql_candidate("publish", a["operation_id"])["ok"]
    assert not active_delivery_artifacts(tmp_path)


@pytest.mark.parametrize("ref", ["ads_result", "biads.ads_result", "`biads`.`ads_result`"])
def test_scratch(ref):
    temp = "adhoctemp.tmp_user_20260101_ads_result"
    statements = rewrite.scratch_pair(
        DDL.replace("biads.ads_result", ref),
        DML.replace("biads.ads_result", ref),
        "biads.ads_result",
        temp,
    )
    assert all(temp in s for s in statements)


def trial(client, sql):
    return ops.run_trial_validation(
        client,
        target_table="biads.ads_result",
        ddl_sql=DDL,
        dml_sql=sql,
        temp_schema="adhoctemp",
        partition_date="20261217",
        partition_col="pt_d",
        checks=["row_count"],
        row_limit=12,
        sample_size=12,
        correctness_checks=[],
    )


def test_no_wrong_target():
    client = DataOpsClient(url=None)
    client.query = lambda s: pytest.fail(s)
    with pytest.raises(DataOpsError):
        trial(client, DML.replace("ads_result", "unsafe"))


def test_failed_metrics():
    client = DataOpsClient(url=None)
    client.query = lambda s: []
    q = trial(client, DML)["quality_check"]
    assert not q["metrics_computed"] and "row_count" in q["failed_checks"]


def test_empty_table():
    client = DataOpsClient(url=None)
    client.query = lambda s: [dict(row_count=0)]
    q = trial(client, DML)["quality_check"]
    assert any(v["rule"] == "empty_table" for v in q["violations"])


def test_missing_not_null():
    result = compare_rows([{"x": None}], [{}], key_columns=[], fields=["x"])
    assert not result[0]["matched"] and result[0]["fields"]["x"]["missing"]


@pytest.fixture
def remote(monkeypatch, isolated):
    q = replace(
        isolated.dataops_validate_quality,
        checks=("row_count",),
        correctness_checks=(),
        primary_key_columns=("user_id",),
        self_correct_enabled=True,
        self_correct_max_rounds=1,
    )
    cfg = replace(
        isolated,
        dataops_enabled=True,
        sql_dataops_validation_enabled=True,
        dataops_base_url="mock://offline",
        dataops_validate_quality=q,
    )
    for mod in (checks, ops):
        monkeypatch.setattr(mod, "_config", lambda: cfg)
    client = DataOpsClient(url=None)
    commands = []

    def run(sql):
        commands.append(sql)
        if "row_count" in sql.lower():
            return [{"row_count": 23}]
        if sql.strip().upper().startswith("SELECT"):
            return [dict(user_id="1", cnt=2)]
        return []

    client.query = run
    monkeypatch.setattr(ops, "_client", lambda: client)
    return client, commands


def test_remote_candidate(tmp_path, remote):
    client, commands = remote
    a = checks.check_sql("create_a.sql", "insert_a.sql", "delivery")
    assert a["next"] == "verify_candidate"
    assert not active_delivery_artifacts(tmp_path)
    token = a["operation_id"]
    assert ops.verify_candidate(token)["status"] == "ready"
    count = len(commands)
    assert ops.verify_candidate(token)["status"] == "ready" and len(commands) == count
    assert all("adhoctemp." in s and "LIMIT " not in s for s in commands)
    assert checks.sql_candidate("publish", token)["passed"]


def test_multitable(remote, tmp_path):
    _, commands = remote
    (tmp_path / "create_b.sql").write_text(DDL.replace("ads_result", "ads_down"))
    (tmp_path / "insert_b.sql").write_text(
        DML.replace("ads_result", "ads_down").replace("FROM src", "FROM biads.ads_result")
    )
    a = checks.sql_candidate("prepare")
    assert a.get("next") == "verify_candidate", str(a)[:500]
    out = ops.verify_candidate(a["operation_id"])
    assert out.get("status") == "ready", str(out)[:500]
    dml = [s for s in commands if s.startswith("INSERT")]
    assert len(dml) == 2 and "FROM adhoctemp." in dml[1] and "biads.ads_result" not in dml[1]


def test_remote_failure(remote, tmp_path):
    client, commands = remote

    def reject(sql):
        if sql.startswith("INSERT"):
            raise DataOpsError("job=abc rejected")
        commands.append(sql)

    client.query = reject
    token = prepare()["operation_id"]
    assert "abc" in ops.verify_candidate(token)["error"]
    assert not checks.sql_candidate("publish", token)["ok"]
    assert commands[-1].startswith("DROP") and not active_delivery_artifacts(tmp_path)


def test_independent_trial(remote, tmp_path):
    _, commands = remote

    def trial_once():
        return ops.trial_compute_table(dml_path="insert_a.sql", ddl_path="create_a.sql")

    a = trial_once()
    assert a["passed"], a
    assert trial_once()["reused"]
    assert len([s for s in commands if s.startswith("INSERT")]) == 1
    life.bind(tmp_path, life.begin(tmp_path, {}, "重跑"), "continue")
    assert not trial_once().get("reused")


def test_integration(monkeypatch):
    client = DataOpsClient(url=None, integration=True)
    responses = dict(
        submit_job=dict(job_id="j"),
        poll_job=dict(status="completed"),
        collect_job=dict(status="completed", data=[{"id": 1}]),
    )
    client._call = lambda name, params: responses.pop(name)
    assert client.query("SELECT 1") == [{"id": 1}]
    assert not responses


def test_validation_resume_and_repair(remote, tmp_path):
    client, commands = remote
    a = ops.dataops_validate_data(dml_path="insert_a.sql", ddl=DDL)
    assert a.get("next") == "dataops-review", str(a)[:550]
    token = a["operation_id"]
    assert a == ops.continue_validation(token)
    assert not ops.continue_validation(token, "obsolete", [])["ok"]
    queries = ["SELECT user_id,cnt FROM src WHERE pt_d='20261217' AND user_id='1'"]
    b = ops.continue_validation(
        token,
        a["version"],
        [dict(field="cnt", severity="error", message="重复计数", evidence="样本#1")],
        queries,
    )
    assert b.get("next") == "repair", str(b)[:600]
    patch = dict(old_text="COUNT(*)", new_text="COUNT(DISTINCT user_id)")
    c = ops.continue_validation(token, b["version"], patch=patch)
    assert c["round"] == 1 and c["next"] == "dataops-review"
    assert ops.continue_validation(token, b["version"], patch=patch) == c
    d = ops.continue_validation(token, c["version"], [], queries)
    assert d["status"] == "completed", str(d["quality_check"])[:900]
    assert d["self_correct"]["converged"] and Path(d["persisted_report"]).exists()
    assert Path(d["self_correct"]["history"][0]["backup"]).read_text() == DML
    assert sum(sql.startswith("INSERT") for sql in commands) == 2


def test_direct_no_writes(tmp_path, remote):
    _, commands = remote
    (tmp_path / "insert_a.sql").unlink()
    a = ops.dataops_validate_data(target_table="biads.ads_result", fields=["user_id", "cnt"])
    assert a.get("mode") == "direct_table", str(a)[:450]
    b = ops.continue_validation(
        a["operation_id"], a["version"], [dict(severity="error", message="异常", evidence="样本")]
    )
    assert b["status"] == "failed" and b["needs_manual_review"] and not b["self_correct"]["ran"]
    assert all(s.lstrip().upper().startswith("SELECT") for s in commands)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM src",
        "DROP TABLE src",
        "SELECT * FROM other WHERE pt_d=1",
        "SELECT 1;DELETE FROM src",
    ],
)
def test_unsafe_reconciliation(sql):
    with pytest.raises(ValueError):
        workflow.source_query(sql, ["src"], "pt_d")


def test_interrupted_refresh(tmp_path, monkeypatch):
    import servers.common.history_sql as history

    root = tmp_path / "corpus"
    write_corpus([dict(attributes=dict(target_table="db.t", expression="SELECT 1"))], root)

    def fail(*a, **kw):
        raise OSError("interrupted")

    monkeypatch.setattr(history, "_write_snapshot", fail)
    with pytest.raises(OSError):
        write_corpus([], root)
    assert corpus_files(root)[0].read_text().strip() == "SELECT 1"


@pytest.mark.parametrize("integration", [True, False])
def test_transport_trial(integration, monkeypatch):
    client = DataOpsClient(url=None, integration=integration)
    jobs = {}

    def transport(name, args):
        if name == "submit_job":
            assert integration and args["allocation"]["resource_id"] == "dataops"
            jobs[len(jobs) + 1] = args["envelope"]["command"]
            return dict(job_id=str(len(jobs)))
        if name == "dataops_execute_sql":
            assert not integration and args["connectDatabase"] in ("Spark_Sync", "Spark")
            jobs[len(jobs) + 1] = args["sql"]
            return dict(queryJobId=len(jobs))
        if name == "poll_job":
            return dict(status="completed")
        assert name == ("collect_job" if integration else "dataops_get_query_result")
        sql = jobs[int(args.get("job_id") or args.get("queryJobId"))]
        rows = [dict(row_count=25)] if "row_count" in sql else []
        return dict(status="completed" if integration else "Success", data=rows)

    monkeypatch.setattr(client, "_call", transport)
    out = trial(client, DML)
    assert out["quality_check"]["table_metrics"]["row_count"] == 25
    assert out["jobs"][-1]["statement"] == "DROP"
    assert all(job["status"] == "Success" for job in out["jobs"])
    inserts = [s for s in jobs.values() if s.startswith("INSERT")]
    assert len(inserts) == 1 and "adhoctemp.tmp_" in inserts[0] and "LIMIT 12" in inserts[0]


def test_explicit_new_workspace(tmp_path):
    save_evidence(tmp_path, "schema", "db.src", {"k": {"type": "string"}})
    assert checks.sql_candidate("publish", prepare()["operation_id"])["passed"]
    life.bind(tmp_path, life.begin(tmp_path, {}, "新任务"), "new")
    assert not active_delivery_artifacts(tmp_path)
    assert not life.evidence(tmp_path, load_config())
    assert life.ir_session.read_session(tmp_path)["queries"] == ["新任务"]
    assert (tmp_path / "insert_a.sql").read_text() == DML


def test_restore_cleanup(remote, tmp_path):
    client, commands = remote
    client.cleanup_ledger = tmp_path / "state/pending.json"
    client.track_table("adhoctemp.tmp_de_agent_20260101_target")
    assert ops.cleanup_validation()["ok"]
    assert ops.cleanup_validation()["ok"]
    assert commands == ["DROP TABLE IF EXISTS adhoctemp.tmp_de_agent_20260101_target"]


def test_stale_validation(remote, tmp_path):
    a = ops.dataops_validate_data(dml_path="insert_a.sql", ddl=DDL)
    (tmp_path / "insert_a.sql").write_text(DML + " --changed")
    result = ops.continue_validation(
        a["operation_id"], a["version"], [], ["SELECT user_id,cnt FROM src WHERE pt_d='20261217'"]
    )
    assert not result["ok"] and "已改变" in result["error"]


def test_failed_recheck(remote, tmp_path):
    client, _ = remote
    a = ops.dataops_validate_data(dml_path="insert_a.sql", ddl=DDL)
    token = a["operation_id"]
    b = ops.continue_validation(
        token,
        a["version"],
        [dict(severity="error", message="重复", evidence="1")],
        ["SELECT user_id,cnt FROM src WHERE pt_d='20261217'"],
    )
    client.query = lambda sql: []
    c = ops.continue_validation(
        token, b["version"], patch=dict(old_text="COUNT(*)", new_text="COUNT(DISTINCT user_id)")
    )
    assert c["status"] == "incomplete" and not c["passed"] and c["needs_manual_review"]
    assert not c["self_correct"]["converged"]


def test_inline_review_never_edits(tmp_path, remote):
    (tmp_path / "insert_a.sql").unlink()
    a = ops.dataops_validate_data(sql=DML, ddl=DDL)
    assert a["mode"] == "trial"
    out = ops.continue_validation(
        a["operation_id"],
        a["version"],
        [dict(severity="error", message="异常", evidence="1")],
        ["SELECT user_id,cnt FROM src WHERE pt_d='20261217'"],
    )
    assert out["status"] == "failed" and out["needs_manual_review"]
    assert not out["self_correct"]["ran"] and not (tmp_path / "insert_a.sql").exists()


def test_cleanup_rejects_foreign_name():
    with pytest.raises(ValueError):
        rewrite.drop_sql("db.users")


def test_hitl_answer_refreshes_ir_and_sql_request(tmp_path, isolated, monkeypatch):
    cfg = replace(
        isolated, ir_enabled=True, non_interactive=False, hitl=replace(isolated.hitl, enabled=True)
    )
    monkeypatch.setattr(checks, "_config", lambda: cfg)
    for mod in (hitl, ir, history_sql):
        monkeypatch.setattr(mod, "load_config", lambda: cfg)
    save_evidence(tmp_path, "schema", "db.src", {"db.src.user_id": {"type": "string"}})
    question = "【统计主键】按用户还是设备统计？"

    def commit(a, entry):
        b = checks.update_ir_fields(complete_fields(identity=entry), operation_id=a["operation_id"])
        assert b["status"] == "review", b
        assert checks.review_ir(b["operation_id"], [])["status"] == "committed"
        return checks.read_ir()

    first = commit(checks.read_ir(), dict(value=None, unresolved=["统计主体"], question=question))
    assert first["hitl_queue"][0]["field_id"] == "identity"
    ask(question, "按用户 user_id")
    second = checks.read_ir()
    assert second["status"] == "extract" and "按用户 user_id" in second["context"]
    latest = commit(
        second,
        dict(
            value={
                "components": [
                    {
                        "field_ref": "user_id",
                        "semantic_role": "用户",
                        "null_semantics": "reject_record",
                    }
                ],
                "uniqueness_scope": "final_dataset",
            }
        ),
    )
    assert latest["revision"] == 2 and not latest["pending_answers"] and not latest["hitl_queue"]
    assert life.key_candidates(tmp_path, cfg)[0] == ["user_id"]
    payload = dict(
        tool_name="Agent",
        tool_input=dict(
            subagent_type="de-agent:nl2sql",
            prompt=json.dumps(dict(question="生成 db.dst", source_table=["db.src"])),
        ),
    )
    updated = history_sql.prepare_nl2sql(payload)["hookSpecificOutput"]["updatedInput"]
    assert "user_id" in json.loads(updated["prompt"])["data_task_ir"]


def test_second_file_failure_rolls_back(tmp_path, monkeypatch):
    from servers.common.validation import candidates

    a = prepare()
    store = tmp_path / "state/candidates.json"
    data = json.loads(store.read_text())
    unit = data[a["operation_id"]]["texts"]["single"]
    unit.update(ddl=DDL + "\n", dml=DML + "\n")
    store.write_text(json.dumps(data))
    replace_file = candidates.replace_text
    calls = []

    def fail_second(path, sql):
        calls.append(path.name)
        if len(calls) == 2:
            raise OSError("disk full")
        replace_file(path, sql)

    monkeypatch.setattr(candidates, "replace_text", fail_second)
    assert not checks.sql_candidate("publish", a["operation_id"])["ok"]
    assert calls == ["create_a.sql", "insert_a.sql", "create_a.sql"]
    assert (tmp_path / "create_a.sql").read_text() == DDL and (
        tmp_path / "insert_a.sql"
    ).read_text() == DML
    assert not active_delivery_artifacts(tmp_path)


def test_new_evidence_forces_recheck(tmp_path, isolated, monkeypatch):
    cfg = replace(isolated, ir_enabled=True)
    monkeypatch.setattr(checks, "_config", lambda: cfg)
    a = checks.read_ir()
    b = checks.update_ir_fields(
        complete_fields(identity={"value": USER_KEY}), operation_id=a["operation_id"]
    )
    assert checks.review_ir(b["operation_id"], [])["ok"]
    token = prepare()["operation_id"]
    save_evidence(tmp_path, "schema", "db.src", {"db.src.user_id": {"type": "string"}})
    assert not checks.sql_candidate("publish", token)["ok"]
    assert not active_delivery_artifacts(tmp_path)


def test_config_reload_cannot_skip_remote_checks(remote, isolated, monkeypatch, tmp_path):
    token = prepare()["operation_id"]
    monkeypatch.setattr(checks, "_config", lambda: isolated)
    assert not checks.sql_candidate("publish", token)["ok"]
    assert not active_delivery_artifacts(tmp_path)


def test_ir_token_required(tmp_path, isolated, monkeypatch):
    monkeypatch.setattr(checks, "_config", lambda: replace(isolated, ir_enabled=True))
    assert (
        checks.update_ir_fields({"sequence": {"value": None}})["status"] == "missing_operation_id"
    )
    assert not checks.review_ir("", [])["ok"]
    assert not ir_state.read_fields(tmp_path)
