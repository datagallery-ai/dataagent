"""在终端演示一次 HITL 任务。可选参数为任务文本和 --env-file。"""

import argparse
import asyncio
from pathlib import Path
from uuid import uuid4

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from dataagent import LaunchOptions, create_agent, prepare_runtime

DEFAULT_TASK = "请在同一轮并行检查线上和线下订单的数据质量，只需说明问题和清洗决定。"


def read_answer(question):
    print(question["message"])
    options = question["options"]
    for number, option in enumerate(options, 1):
        print(f"  {number}. {option}")
    while True:
        answer = input("选项编号或文字回答 > ").strip()
        if answer and options and answer.isdecimal():
            if 1 <= int(answer) <= len(options):
                return options[int(answer) - 1]
            print("请输入有效的选项编号。")
        elif answer:
            return answer


async def main(task, env_file):
    path = Path(__file__).with_name("config.example.yaml")
    runtime = prepare_runtime(LaunchOptions(config=path, env_file=env_file))
    thread_id = f"hitl-{uuid4().hex}"
    config = {"configurable": {"thread_id": thread_id}}
    print(f"任务：{task}\n输出目录：{runtime.paths.for_session(thread_id).outputs}")
    async with create_agent(runtime, checkpointer=InMemorySaver()) as agent:
        result = await agent.ainvoke({"messages": [("user", task)]}, config)
        while pending := result.get("__interrupt__"):
            # 同一批逐题收集，只提交一次。恢复后仍可能产生下一批问题。
            answers = {}
            for index, item in enumerate(pending, 1):
                question = item.value
                print(
                    f"\n[{index}/{len(pending)}] {question['at']} {question.get('policy_id', '')}"
                )
                answers[item.id] = read_answer(question)
            result = await agent.ainvoke(Command(resume=answers), config)
        print(result["messages"][-1].text)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", nargs="?", default=DEFAULT_TASK)
    parser.add_argument("--env-file", type=Path)
    args = parser.parse_args()
    asyncio.run(main(args.task, args.env_file))
