"""只保存本次分析的决策。框架自己的 hitl_history 仍跨轮次保留。"""

import operator
from typing import Annotated

from typing_extensions import TypedDict

from dataagent import reset_plugin_state


class AnalysisState(TypedDict, total=False):
    # 并行分支分别提交自己的键，如 online:duplicates、offline:outliers。
    profiles: Annotated[dict[str, dict], operator.or_]
    choices: Annotated[dict[str, str], operator.or_]
    query: dict
    report: dict
    reviewed: str


def start_analysis(state, runtime, *, params):
    """每个新的用户任务开始时清空上次分析，恢复中断仍沿用原任务的状态。"""
    return reset_plugin_state("data-analysis")
