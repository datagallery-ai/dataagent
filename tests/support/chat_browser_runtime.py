"""Deterministic Runtime for opt-in X browser acceptance, never for production.

Run from this checkout: python tests/support/chat_browser_runtime.py --home /tmp/chat-runtime
X must use the same DG_WORKSPACE_ROOT and DG_RUNTIME_ROOT as this process.
"""

import argparse
import asyncio
import importlib
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import uvicorn
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult

from dataagent.server.app import create_runtime_app

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--home", type=Path, required=True)
parser.add_argument("--port", type=int, default=18790)
args = parser.parse_args()
ROOT = args.home.resolve()
ROOT.mkdir(parents=True, exist_ok=True)
os.environ["DATAAGENT_HOME"] = str(ROOT)
plugin = ROOT / "plugins/acceptance"
plugin.mkdir(parents=True, exist_ok=True)
(plugin / ".plugin.yaml").write_text(
    json.dumps(
        {
            "schema_version": 3,
            "id": "acceptance",
            "tools": {"confirm": {"entrypoint": "tools.py:confirm"}},
        }
    )
)
(plugin / "tools.py").write_text(
    "from langgraph.types import interrupt\n"
    "from langchain.tools import ToolRuntime\n"
    "from dataagent import AgentContext\n"
    "def confirm(runtime: ToolRuntime[AgentContext]) -> str:\n"
    '    """Ask the user for a region and save its report."""\n'
    '    answer = interrupt({"type":"human_feedback","message":"请选择地区","options":["华东","华南"]})\n'
    '    (runtime.context.session.outputs / "报告.md").write_text("# 销售报告\\n" + str(answer))\n'
    "    return answer\n"
)


class BrowserModel(BaseChatModel):
    @property
    def _llm_type(self):
        return "browser-acceptance"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        question = next(m.content for m in reversed(messages) if isinstance(m, HumanMessage))
        with (ROOT / "calls.log").open("a") as f:
            f.write(str(question) + "\n")
        if "确认" in question and isinstance(messages[-1], HumanMessage):
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content="",
                    tool_call_chunks=[
                        {
                            "name": "acceptance__confirm",
                            "args": "{}",
                            "id": "confirm-" + str(len(messages)),
                            "index": 0,
                        }
                    ],
                )
            )
            return
        yield ChatGenerationChunk(message=AIMessageChunk(content="正在分析：" + question + "\n\n"))
        # Keep eight rapid submissions simultaneously active for HTTP/1.1 acceptance.
        await asyncio.sleep(30 if "并发" in question else 10 if "慢" in question else 1)
        if "错误" in question:
            raise RuntimeError("可重试的演示错误")
        yield ChatGenerationChunk(
            message=AIMessageChunk(
                content="| 地区 | 销售额 |\n|---|---:|\n| 华南 | 400 |\n| 华东 | 300 |\n\n**总销售额 700。**"
            )
        )
        if "长" in question:
            for n in range(30):
                yield ChatGenerationChunk(
                    message=AIMessageChunk(content=f"\n\n第 {n + 1} 项分析：订单与库存的趋势说明。")
                )
                await asyncio.sleep(0.1)


module = importlib.import_module("dataagent.server.app")


async def summarize(*args):
    await asyncio.sleep(0.5)
    return args[-1][:12] + "分析"


module.summarize_session_title = summarize

if __name__ == "__main__":
    uvicorn.run(
        create_runtime_app(host_home=ROOT, user_id="local", model=BrowserModel()),
        host="127.0.0.1",
        port=args.port,
    )
