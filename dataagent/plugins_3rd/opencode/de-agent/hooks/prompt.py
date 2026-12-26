"""UserPromptSubmit hook: gate the data-engineering prompt and remember the query.

The main prompt is only injected when the request looks like a data-warehouse
task, so unrelated conversations stay clean.  The raw prompt is also cached so
``prepare_recall`` can retrieve candidates for it later (the ``PreToolUse``
payload does not carry the original user message).
"""

from __future__ import annotations

import re
from pathlib import Path

from servers.common.config import load_config, plugin_root
from servers.common.hook_io import additional_context, prepare_workspace, workspace
from servers.common.session_paths import cache_prompt

INTENT_KEYWORDS = (
    "词根",
    "是否已开发",
    "命名",
    "执行数据校验",
    "数仓",
    "数据仓库",
    "特征",
    "dataops",
    "数据校验",
    "试算",
    "加列",
    "加字段",
    "建表",
    "表结构",
    "元数据",
    "字段",
    "指标",
    "分区",
    "聚合",
    "序列",
    "键值对",
    "点击率",
    "榜单",
    "搜索词",
    "sql",
    "insert",
    "ddl",
    "dml",
    "hive",
    "spark",
)

PROMPT_CACHE = "last_user_prompt.txt"

_SYNTHETIC_TAGS = (
    "<task-notification>",
    "<system-reminder>",
    "<local-command-stdout>",
    "<local-command-stderr>",
)
_COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)
_COMMAND_PREFIX = re.compile(r"^/[A-Za-z0-9:_-]+\s+")


def _is_synthetic(prompt: str) -> bool:
    """Ignore subagent/tool notifications injected as user messages."""
    text = prompt.lstrip()
    if any(text.startswith(tag) for tag in _SYNTHETIC_TAGS):
        return True
    return any(
        marker in text
        for marker in ("<task-id>", "<tool-use-id>", "<output-file>", "<status>completed</status>")
    )


def _user_text(prompt: str) -> str:
    """Strip slash-command wrappers so the cache and slug contain the request."""
    match = _COMMAND_ARGS.search(prompt)
    if match:
        return match.group(1).strip()
    match = _COMMAND_PREFIX.match(prompt)
    if match:
        return prompt[match.end() :].strip()
    return prompt.strip()


def matches_data_intent(prompt: str) -> bool:
    """Return True when the prompt looks like a data-engineering request."""
    lowered = prompt.lower()
    return any(keyword in lowered for keyword in INTENT_KEYWORDS)


def _hitl_prompt() -> str:
    """Return ``prompts/hitl.md`` only when the HITL gates are enabled."""
    try:
        if not load_config().hitl.enabled:
            return ""
    except (OSError, ValueError):
        return ""
    path = plugin_root() / "prompts" / "hitl.md"
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def last_user_prompt(root: Path) -> str:
    """Read the most recent user prompt cached by this hook."""
    try:
        return (root / "state" / PROMPT_CACHE).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def inject_main_prompt(payload: dict) -> dict | None:
    """Cache the prompt and inject ``prompts/main.md`` on matching intents.

    The workspace is resolved without creating it first: an unrelated chat
    message must not create ``de-agent-outputs``.  If a workspace already
    exists, the prompt cache is still refreshed so a later data request in the
    same session can reuse it.  A data prompt creates or reuses a task folder
    under the output root (see ``prepare_task_workspace``).
    """
    raw_prompt = str(payload.get("prompt") or "").strip()
    if _is_synthetic(raw_prompt):
        return None
    prompt = _user_text(raw_prompt)
    session_id = str(payload.get("session_id") or payload.get("sessionId") or "").strip()
    # Cache outside the output tree so a later MCP call can name the task even
    # when this prompt misses the keyword gate below.
    cache_prompt(payload.get("cwd"), prompt, session_id=session_id or None)
    root = workspace(payload, create=False)
    state = root / "state"

    if not prompt:
        if root.is_dir():
            state.mkdir(parents=True, exist_ok=True)
            try:
                (state / PROMPT_CACHE).write_text("", encoding="utf-8")
            except OSError:
                pass
        return None

    from servers.common.checks.lifecycle import begin, turn

    if not matches_data_intent(prompt) and not (
        root.is_dir()
        and turn(root)
        and re.search("继续|改成|改为|上次|上一轮|刚才|重新|沿用", prompt)
    ):
        if root.is_dir():
            state.mkdir(parents=True, exist_ok=True)
            try:
                (state / PROMPT_CACHE).write_text(prompt, encoding="utf-8")
            except OSError:
                pass
        return None

    root = prepare_workspace(payload, prompt, provisional=True)
    state = root / "state"
    state.mkdir(parents=True, exist_ok=True)
    try:
        (state / PROMPT_CACHE).write_text(prompt, encoding="utf-8")
    except OSError:
        pass

    path = plugin_root() / "prompts" / "main.md"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    hitl = _hitl_prompt()
    if hitl:
        text = f"{text}\n\n{hitl}"
    text = (
        f"{text}\n\n"
        "## 当前任务 workspace（绝对路径）\n"
        f"`{root}`\n"
        '开工第一步先调用 `mcp__plugin_de-agent_checks__get_task_context(prompt="<本轮 query>")` 判断任务关系；'
        'confidence 不是 high 或信号冲突时调用 `Agent(subagent_type="de-agent:task-router")`，'
        "仍为 uncertain 时用 AskUserQuestion 让用户选“继续当前任务/新建任务”。"
        '然后调用 `mcp__plugin_de-agent_checks__start_task(title="<10-20字任务短标题>", new_task=<true|false>)`：'
        "继续旧任务（可跨 session）传 false，新任务（同 session 换表/换指标也算）传 true。"
        "标题不要包含 de-agent、feature-engineering 等命令词。"
        "调用后以返回的 workspace 为当前任务目录；如果该工具被拒绝、不可用或失败，"
        "仅继续独立分析，勿消费旧任务 IR 或覆盖历史交付物。\n"
        "DDL/INSERT 最终交付、`state/nl2sql/` 暂存区、evidence 和报告都必须写入该目录；"
        "不要写到当前工作目录或其他 `de-agent-outputs` 子目录。"
    )
    begin(root, payload, prompt)
    text += (
        "\n只读查看历史时用 start_task(relation='inspect')。任务关系不明确时暂停继承，询问用户。"
    )
    return additional_context(text, event="UserPromptSubmit")


def budget_notice(payload):
    """Warn once per real user turn. Tool invocations are not model calls."""
    import time

    from servers.common.checks.lifecycle import turn
    from servers.common.hook_io import additional_context
    from servers.common.session_paths import update_json

    root = workspace(payload, create=False)
    if not turn(root):
        return None
    options = load_config().delivery_policy
    notices = []

    def check(current):
        if current.get("relation") not in ("continue", "new"):
            return
        if current.get("forced"):
            return
        limits = (
            (
                "秒",
                time.time() - current["started"],
                options.get("task_wall_budget_seconds", 0),
                options.get("forcing_window_seconds", 60),
            ),
            (
                "次模型调用",
                payload.get("model_call_count"),
                options.get("max_model_calls", 0),
                options.get("iteration_window", 2),
            ),
        )
        for metric, used, limit, window in limits:
            if isinstance(used, (float, int)) and limit and max(1, limit - window) <= used:
                current["forced"] = True
                notices.append(
                    f"本轮已用 {int(used)}/{limit} {metric}，请优先保存结果并报告剩余问题。"
                )
                break

    update_json(root / "state/turn.json", {}, check)
    return additional_context(" ".join(notices)) if notices else None
