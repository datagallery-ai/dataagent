import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

root = Path(__file__).resolve().parents[1]


async def main(folder):
    env = dict(
        os.environ,
        DE_AGENT_WORKSPACE=folder,
        DE_AGENT_PYTHON=sys.executable,
        DE_AGENT_IR_ENABLED="true",
        DATAOPS_ENABLED="false",
        DE_AGENT_HITL_AUTO_RESOLVE="false",
        DE_AGENT_HITL_ENABLED="true",
        DE_AGENT_HITL_FINAL_CONFIRMATION_ENABLED="true",
        DE_AGENT_NON_INTERACTIVE="false",
        DE_AGENT_QUALITY_GATE_REQUIRED="true",
        CODEAGENT3_PLUGIN_ROOT=str(root),
        PYTHONDONTWRITEBYTECODE="1",
        HOME=folder,
    )
    run = ["node", str(root / "scripts/run_with_python.js")]

    def event(name, **payload):
        p = subprocess.run(
            [*run, "httpx", str(root / "scripts/run_hook.py"), name],
            input=json.dumps(dict(cwd=folder, session_id="smoke", **payload)),
            cwd=folder,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert "[de-agent hook]" not in p.stderr, p.stderr[:300]
        return json.loads(p.stdout or "{}")

    assert "hookSpecificOutput" in event(
        "hooks.prompt:inject_main_prompt", prompt="给 db.a 生成特征 SQL", message_id="smoke"
    )
    tools = set()
    candidate_id = None
    paths = dict(ddl_path="create_ads_result.sql", dml_path="insert_ads_result.sql")
    for server in ("metadata", "checks", "dataops", "checks"):
        params = StdioServerParameters(
            command=run[0],
            args=[run[1], "mcp", str(root / f"servers/{server}_server.py")],
            cwd=folder,
            env=env,
        )
        async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
            await session.initialize()
            listed = await session.list_tools()
            print(server, len(listed.tools))
            tools.update(f"mcp__plugin_de-agent_{server}__{t.name}" for t in listed.tools)

            async def call(name, **args):
                r = await session.call_tool(name, args)
                assert not r.isError, str(r.content)[:220]
                return r.structuredContent or json.loads(r.content[0].text)

            if server == "checks" and candidate_id:
                loaded = await call("read_ir")
                assert loaded["status"] == "loaded"
                assert len(loaded["fields"]) == 6
                assert loaded["fields"]["sources"]["value"]["facts"][0]["source_ref"] == "src"
                assert (
                    loaded["fields"]["identity"]["value"]["components"][0]["field_ref"] == "user_id"
                )
                out = await call("sql_candidate", action="publish", operation_id=candidate_id)
                assert out["status"] == "PASS" and out["dataops"] == "DISABLED"
                assert event("hooks.stop:delivery_gate")["decision"] == "block"
                assert (await call("write_quality_review", passed=True, **paths))["ok"]
                assert not event("hooks.stop:delivery_gate")
                assert event("hooks.hitl:guard_final_confirmation")["decision"] == "block"
                event(
                    "hooks.hitl:record_ask_user",
                    tool_name="AskUserQuestion",
                    tool_use_id="answer",
                    tool_input={"questions": [{"question": "【最终确认】确认交付吗？"}]},
                    tool_response={"answer": "确认"},
                )
                assert not event("hooks.hitl:guard_final_confirmation")
                assert not event("hooks.ir:guard_ir_stop")
                assert not event("hooks.stop:delivery_gate")
                path = Path(folder) / paths["dml_path"]
                path.write_text(path.read_text() + " -- changed")
                assert event("hooks.stop:delivery_gate")["decision"] == "block"
                continue
            if server == "checks":
                t = await call("start_task", title="试验", relation="new")
                assert t["turn"]["prompt"] == "给 db.a 生成特征 SQL"
                event("hooks.ir:update_ir", tool_name="TaskCreate", tool_input={"subject": "生成"})
                event(
                    "hooks.ir:update_ir",
                    tool_name="TaskUpdate",
                    tool_input={"taskId": "1", "status": "completed"},
                )
                ir = await call("read_ir")
                assert ir["status"] == "extract", ir["status"]
                rejected = await call(
                    "update_ir_fields",
                    fields={"sequence": {"value": None}},
                    operation_id=ir["operation_id"],
                )
                assert rejected["status"] == "schema_invalid"
                partial = await call(
                    "update_ir_fields",
                    fields={
                        "identity": {
                            "components": [
                                {
                                    "field_ref": "user_id",
                                    "semantic_role": "用户",
                                    "null_semantics": "reject_record",
                                }
                            ],
                            "uniqueness_scope": "final_dataset",
                        }
                    },
                    operation_id=ir["operation_id"],
                )
                assert partial["status"] == "extract"
                assert len(partial["missing_fields"]) == 5
                remaining = {
                    name: {"value": None, "rationale": f"本测试未指定 {name}"}
                    for name in partial["missing_fields"]
                }
                remaining["sources"] = {
                    "value": {
                        "facts": [
                            {"source_ref": "src", "filters": [], "derived": [], "dedup": None}
                        ],
                        "dimensions": [],
                    }
                }
                review = await call(
                    "update_ir_fields",
                    fields=remaining,
                    operation_id=partial["operation_id"],
                )
                assert review["status"] == "review"
                done = await call("review_ir", operation_id=review["operation_id"], issues=[])
                assert done["status"] == "committed"
                loaded = await call("read_ir")
                assert loaded["status"] == "loaded"
                assert len(loaded["fields"]) == 6
                assert loaded["fields"]["sources"]["value"]["facts"][0]["source_ref"] == "src"
                assert (
                    loaded["fields"]["identity"]["value"]["components"][0]["field_ref"] == "user_id"
                )
                event(
                    "hooks.hitl:record_ask_user",
                    tool_name="AskUserQuestion",
                    tool_use_id="review",
                    tool_input={"questions": [{"question": "【口径确认】确认统计口径吗？"}]},
                    tool_response={"answer": "确认"},
                )
                (
                    Path(folder) / paths["ddl_path"]
                ).write_text("""CREATE EXTERNAL TABLE IF NOT EXISTS biads.ads_result (
user_id STRING COMMENT '用户', cnt BIGINT COMMENT '计数'
) COMMENT '结果表' PARTITIONED BY (pt_d STRING COMMENT '天分区') STORED AS ORC""")
                (Path(folder) / paths["dml_path"]).write_text(
                    "INSERT OVERWRITE biads.ads_result PARTITION (pt_d='$date') SELECT user_id, COUNT(*) AS cnt FROM src GROUP BY user_id"
                )
                candidate = await call("sql_candidate", action="prepare", **paths)
                assert candidate["status"] == "ready", str(candidate)[:500]
                candidate_id = candidate["operation_id"]
            if server == "dataops":
                assert (await call("dataops_validate_data"))["reason"] == "dataops_disabled"
    for agent in (root / "agents").glob("*.md"):
        metadata = yaml.safe_load(agent.read_text().split("---", 2)[1])
        for tool in metadata["tools"]:
            if tool.startswith("mcp__"):
                assert tool in tools, (agent.name, tool)
    print("ok")


def test_stdio_and_hooks():
    with tempfile.TemporaryDirectory() as folder:
        asyncio.run(main(folder))
