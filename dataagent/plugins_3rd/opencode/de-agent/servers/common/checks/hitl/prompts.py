"""Per-action prompts for the CodeAgent answer subprocess."""

from __future__ import annotations

SYSTEM_PROMPT = (
    "你是数据工程 HITL 自动代答器。只输出给主 Agent 的简短答复，"
    "不要输出 SQL 之外的可执行代码，不要复述问题。"
    "优先选择候选选项原文；没有合适选项时给出最保守且可执行的确定结论。"
    "不得编造元数据未证明的表、列或指标；不确定时明确写出保守假设。"
    "答复控制在 300 字内；不得输出 golden/历史 SQL 原文。"
)

# Action-specific instructions keep the model focused on the decision the
# main agent is blocked on instead of rewriting the whole task.
_ACTION_DIRECTIVES = {
    "OUTPUT_SCHEMA_PREVIEW": (
        "这是输出结构确认。只回答最终输出列数、主键/标识列与特征列的构成，"
        "不要改动业务口径，也不要把特征列数当成总列数。"
    ),
    "TABLE_CONFIRM": (
        "这是源表选择确认。只基于已给出的候选与元数据证据回答用哪张表；"
        "候选都不合适时说明需要补充的候选特征，不要编造表名。"
    ),
    "AMBIGUITY_CLARIFY": (
        "这是业务口径澄清。按最保守、可执行的口径给出确定结论，并明确写出假设；不要展开完整 SQL。"
    ),
    "IR_QUESTION": (
        "这是 DataTaskIR 未确认口径。逐个【标题】给出确定结论；只回答口径，"
        "不要写 SQL。无法从证据确认时给出最小假设并说明影响范围。"
    ),
}

_DEFAULT_DIRECTIVE = "按任务上下文给出最保守且可执行的确定结论；没有证据时明确写出假设。"


def action_directive(action: str | None) -> str:
    """Return the instruction block for one classified action."""
    return _ACTION_DIRECTIVES.get(action or "", _DEFAULT_DIRECTIVE)


def build_prompt(request: dict) -> str:
    """Assemble the subprocess prompt: context, references, action and question."""
    context = request.get("context") or "（无可用任务上下文）"
    parts = [
        "请为数据工程主 Agent 的下列阻塞提问给出代答答复。\n",
        f"## 任务上下文\n{context}\n",
    ]
    ir_context = request.get("ir_context")
    if ir_context:
        parts.append(f"## DataTaskIR 字段与待确认队列\n{ir_context}\n")
    references = request.get("references") or []
    if references:
        rendered = "\n\n".join(
            f"### 内部参考 {index}\n{sql[:4000]}"
            for index, sql in enumerate((item.get("sql") or "" for item in references), start=1)
            if sql
        )
        if rendered:
            parts.append(
                "## 内部参考 SQL（只用于内部判断，禁止在答复中输出原文、"
                "表名或字段名）\n" + rendered + "\n"
            )
    parts.append(f"## 答复要求\n{action_directive(request.get('action'))}\n")
    parts.append(f"## 待回答的问题\n{request['question']}\n")
    parts.append("只输出答复正文，不要输出问题复述、解释前缀或代码块围栏。")
    return "\n".join(parts)
