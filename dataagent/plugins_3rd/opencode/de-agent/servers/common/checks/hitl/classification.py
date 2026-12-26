"""Question classification shared by the dispatcher and programmatic replies."""

from __future__ import annotations

import re

from ..ir_queue import is_ir_question

# Question classes migrated from the legacy resolver.  Order is the keyword
# priority: output-structure asks often contain "目标表名" and must not be
# captured by TABLE_CONFIRM.
ACTION_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "OUTPUT_SCHEMA_PREVIEW",
        (
            "输出 schema",
            "列结构",
            "列数",
            "输出字段",
            "输出列",
            "字段顺序",
            "列名",
            "目标表名",
            "输出表",
            "输出结构",
            "输出格式",
            "最终交付",
            "最终输出",
            "是否符合预期",
        ),
    ),
    (
        "TABLE_CONFIRM",
        (
            "源表",
            "数据源",
            "候选表",
            "选哪个表",
            "table selection",
            "源表选择",
            "数据来源",
            "方案a",
            "方案b",
            "方案c",
        ),
    ),
    (
        "AMBIGUITY_CLARIFY",
        (
            "用户标识",
            "device_id",
            "user_id",
            "oaid",
            "imei",
            "时间窗口",
            "是否包含当天",
            "时间范围",
            "过滤条件",
            "主键",
            "join key",
            "去重口径",
            "目标粒度",
            "group by",
            "分区策略",
        ),
    ),
)
DEFAULT_ACTION = "UNA"

# Business-caliber gaps that carry no action keyword but still deserve an
# answer instead of the old UNA refusal.
_CALIBER_GAP_MARKERS = (
    "去重",
    "产生机制",
    "计算机制",
    "对照字典",
    "映射字典",
    "名称映射",
    "对应取值",
    "取值映射",
    "明细还是",
    "取还是",
    "还是聚合",
    "取用层级",
    "二次加工",
)
_IR_CALIBER_REVIEW_MARKERS = ("口径最终检视",)
_SCHEMA_DERIVATION_MARKERS = ("列构成", "列方案", "输出schema")
_COLUMN_ENUMERATION_ASK_PATTERN = re.compile(
    r"(期望|需要|想要|请|明确).{0,12}(哪些列|哪\s*\d+\s*列|列清单|包含哪些字段|哪些字段|具体包含哪些|具体是哪些)"
)


def classify_question(question: str) -> str:
    """Map a HITL question to an action, mirroring the legacy priority order."""
    text = question or ""
    # IR questions wrap unresolved business caliber under 【标题】; classify
    # them before generic output/table/ambiguity keywords steal the answer.
    if is_ir_question(text):
        return "IR_QUESTION"
    lowered = text.lower()
    action = DEFAULT_ACTION
    for name, keywords in ACTION_KEYWORDS:
        if any(keyword.lower() in lowered for keyword in keywords):
            action = name
            break
    if any(marker in text for marker in _IR_CALIBER_REVIEW_MARKERS):
        return "AMBIGUITY_CLARIFY"
    if action == "UNA" and any(marker in text for marker in _CALIBER_GAP_MARKERS):
        return "AMBIGUITY_CLARIFY"
    if action == "UNA" and any(marker in lowered for marker in _SCHEMA_DERIVATION_MARKERS):
        return "OUTPUT_SCHEMA_PREVIEW"
    return action


def is_column_enumeration_ask(question: str) -> bool:
    """True when the agent asks the user to enumerate output columns."""
    return bool(_COLUMN_ENUMERATION_ASK_PATTERN.search(question or ""))
