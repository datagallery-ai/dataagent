"""两道串行审批。任何命令都先确认，识别到覆盖已有文件时再问一次。"""

import re
import shlex
from pathlib import Path

from dataagent import HITLHandler, InteractionRequest, ResumeDecision, TriggerDecision


def command_info(command):
    """只解释常见简单命令。无法识别时仍展示原命令，绝不自动授权。"""
    try:
        words = shlex.split(command)
    except ValueError:
        return "执行 Shell 命令", None
    if not words:
        return "执行 Shell 命令", None

    program = Path(words[0]).name
    # 示例只识别单个 > 重定向和简单的位置参数，不尝试实现 Shell 解析器。
    redirect = re.search(r"(?<!>)>(?!>)\s*([^\s;&|]+)\s*$", command)
    if redirect:
        target = redirect[1].strip("'\"")
        return f"将命令输出写入 {target}", target
    if program in {"cp", "mv"} and len(words) == 3:
        action = "复制" if program == "cp" else "移动"
        return f"将 {words[1]} {action}到 {words[2]}", words[2]
    if program == "zip" and len(words) >= 3 and not words[1].startswith("-"):
        return f"创建或更新压缩包 {words[1]}", words[1]
    if program in {"python", "python3"} and len(words) > 1 and words[1].endswith(".py"):
        if "--output" in words and words.index("--output") + 1 < len(words):
            target = words[words.index("--output") + 1]
            return f"运行 {words[1]}，指定输出 {target}", target
        return f"运行脚本 {words[1]}", None
    return f"使用 {program} 执行命令", None


class BashApprovalHandler(HITLHandler):
    def interaction_builder(self, context, *, params):
        command = context.tool_call["args"]["command"]
        purpose, _ = command_info(command)
        return InteractionRequest(
            question=f"准备{purpose}。是否允许本次调用？请核对完整命令：\n\n{command}",
            options=["允许执行", "拒绝执行", "调整命令"],
        )

    def resume_handler(self, context, *, params):
        answer = context.answer.strip().casefold()
        if answer in {"允许执行", "允许", "同意", "批准", "approve", "allow", "yes", "y"}:
            return ResumeDecision(action="continue")
        if answer in {"拒绝执行", "拒绝", "不同意", "deny", "reject", "no", "n"}:
            return ResumeDecision(action="reject", message="未授权此次命令，请勿原样重试。")
        return ResumeDecision(action="replan", message="未授权执行，请按用户反馈调整命令。")


class FileOverwriteApproval(HITLHandler):
    def trigger_policy(self, context, *, params):
        _, target = command_info(context.tool_call["args"]["command"])
        if not target:
            return TriggerDecision(triggered=False)
        path = context.runtime.context.session.outputs / target
        return TriggerDecision(triggered=path.is_file(), payload={"target": target})

    def interaction_builder(self, context, *, params):
        target = context.decision.payload["target"]
        return InteractionRequest(
            question=f"{target} 已存在。这条命令可能改写原文件，是否保留旧版本？",
            options=["允许覆盖", "改用新文件名", "取消操作"],
        )

    def resume_handler(self, context, *, params):
        answer = context.answer.strip()
        if answer == "允许覆盖":
            return ResumeDecision(action="continue")
        if answer == "取消操作":
            return ResumeDecision(action="reject", message="请保留原文件，取消本次操作。")
        return ResumeDecision(action="replan", message="禁止覆盖原文件，换文件名后重新申请授权。")
