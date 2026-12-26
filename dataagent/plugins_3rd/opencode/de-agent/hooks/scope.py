"""PreToolUse hook: keep data-engineering reads on-task.

Read confinement is opt-in (``DE_AGENT_READ_SCOPE=on``).  When enabled, only
data-engineering sessions are guarded: they may read their own workspace and
the plugin's ``skills/`` documents, but not plugin implementation files or
another de-agent session's workspace.  ``DE_AGENT_READ_SCOPE_STRICT=on``
additionally denies every path outside the workspace/skills, which keeps
evaluation runs from reading unrelated local artifacts.  Non-data sessions are
left untouched so unrelated tasks can still inspect any directory.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

from servers.common.config import _home_dir, load_config, plugin_root
from servers.common.hook_io import deny, workspace

from hooks.prompt import last_user_prompt, matches_data_intent

_READ_TOOLS = {"Read", "Glob", "Grep"}
_BASH_TOOLS = {"Bash"}
_IMPLEMENTATION_DIRS = ("servers", "hooks", "scripts", "prompts", "agents")
_SESSION_MARKER = Path("state") / "last_user_prompt.txt"
_EVAL_MARKERS = ("sql_feature_eval", "golden_schema", "golden/", "tasks.json")
_SYSTEM_ROOTS = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/opt", "/dev/null")
_ABSOLUTE_PATH = re.compile(
    r"(?:^|[\s'\"=:(])"
    r"(?:\"((?:/[^\"]+)|(?:[A-Za-z]:[\\/][^\"]+))\""
    r"|'((?:/[^']+)|(?:[A-Za-z]:[\\/][^']+))'"
    r"|((?:/(?:\\ |[^\s'\"|;&<>()])+)|(?:[A-Za-z]:[\\/][^\s'\"|;&<>()]+)))"
)


def _enabled() -> bool:
    """Read confinement is opt-in via ``read_scope.enabled`` (or its env var)."""
    return load_config().read_scope_enabled


def _resolve(value: str, payload: dict) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path(payload.get("cwd") or Path.cwd()) / path
    return path.resolve()


def _targets(payload: dict) -> list[Path]:
    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return []
    # Read always names a file; Glob/Grep may omit ``path`` and default to cwd.
    if payload.get("tool_name") == "Read":
        value = tool_input.get("file_path")
    else:
        value = tool_input.get("path")
    if not isinstance(value, str) or not value.strip():
        return []
    return [_resolve(value, payload)]


def _allowed_artifact(target: Path) -> bool:
    """Native large-result spill files live under the session's tool-results dir."""
    return "tool-results" in target.parts and ".cac" in target.parts


def _is_plugin_internals(target: Path) -> bool:
    root = plugin_root()
    return any(
        target == root / name or target.is_relative_to(root / name) for name in _IMPLEMENTATION_DIRS
    )


def _is_other_session(target: Path, root: Path) -> bool:
    """Return True when ``target`` belongs to a sibling de-agent session."""
    parent = root.parent
    if target == root or target.is_relative_to(root):
        return False
    if target != parent and not target.is_relative_to(parent):
        return False
    if target == parent:
        return any(
            (child / _SESSION_MARKER).is_file() for child in parent.iterdir() if child.is_dir()
        )
    first = parent / target.relative_to(parent).parts[0]
    return (first / _SESSION_MARKER).is_file() or (target / _SESSION_MARKER).is_file()


def guard_read_scope(payload: dict) -> dict | None:
    """Deny plugin internals and sibling sessions for data-engineering tasks."""
    if not _enabled() or payload.get("tool_name") not in _READ_TOOLS:
        return None
    # The history subagent has its own corpus-only guard; it must be able to
    # read the corpus outside this workspace.
    if str(payload.get("agent_type") or "").endswith("history-sql-recall"):
        return None
    root = workspace(payload, create=False)
    if not root.is_dir() or not matches_data_intent(last_user_prompt(root)):
        return None
    skills = plugin_root() / "skills"
    for target in _targets(payload):
        if target == root or target.is_relative_to(root):
            continue
        if target == skills or target.is_relative_to(skills):
            continue
        if _allowed_artifact(target):
            continue
        if load_config().read_scope_strict:
            return deny("数据开发任务只允许读取当前 workspace 与插件 skills/ 文档。")
        if _is_plugin_internals(target):
            return deny(
                "数据开发任务不需要阅读插件实现（servers/、hooks/、scripts/、"
                "prompts/、agents/）。需要规范时请读取 skills/*/SKILL.md 及其 "
                "references/。"
            )
        if _is_other_session(target, root):
            return deny("不要读取其他 de-agent 会话的目录，只使用当前 workspace 的证据。")
    return None


def _expand_command(command: str, root: Path) -> str:
    text = command.replace("${DE_AGENT_WORKSPACE}", str(root))
    text = text.replace("$DE_AGENT_WORKSPACE", str(root))
    home = str(_home_dir())
    text = text.replace("${HOME}", home).replace("$HOME", home)
    return text


def _command_paths(command: str, root: Path) -> list[Path]:
    text = _expand_command(command, root)
    paths = []
    for match in _ABSOLUTE_PATH.finditer(text):
        raw = match[1] or match[2] or match[3].replace("\\ ", " ")
        raw = raw.rstrip(".,:")
        if not raw or raw.startswith("//"):
            continue
        paths.append(Path(raw).expanduser().resolve())
    return paths


def _allowed_bash_path(target: Path, root: Path) -> bool:
    if target == root or target.is_relative_to(root):
        return True
    plugin = plugin_root()
    for allowed in (plugin / "skills", plugin / "data"):
        if target == allowed or target.is_relative_to(allowed):
            return True
    return any(target == Path(item) or target.is_relative_to(Path(item)) for item in _SYSTEM_ROOTS)


def _find_root(value: str, cwd: Path | None, root: Path) -> Path | None:
    """Resolve a literal search root without running Bash or expanding arbitrary variables."""
    prefix, _, suffix = value.partition("/")
    if prefix == "~" or prefix.startswith("$"):
        bases = {
            "HOME": _home_dir(),
            "DE_AGENT_WORKSPACE": root,
            "CODEAGENT3_PLUGIN_ROOT": plugin_root(),
            "PWD": cwd,
        }
        key = "HOME" if prefix == "~" else prefix[1:]
        if key.startswith("{") and key.endswith("}"):
            key = key[1:-1]
        base = bases.get(key)
        if base is None:
            return None
        value = str(base / suffix.lstrip("/"))
    if not value or value.startswith("~") or any(c in value for c in "$`*?[]{}<>"):
        return None
    path = Path(value)
    if not path.is_absolute():
        if cwd is None:
            return None
        path = cwd / path
    return path.resolve()


def _find_allowed(command: str, payload: dict, root: Path) -> bool:
    """Check every find starting point, including the implicit current directory."""
    if not re.search(r"\bfind\b", command):
        return True
    if "$(" in command or "`" in command:
        return False
    # System tools may be executable without their directories being searchable.
    allowed = (root, plugin_root() / "skills")
    cwd: Path | None = Path(payload.get("cwd") or Path.cwd())
    separators = ";&|\n()"
    lexer = shlex.shlex(command, posix=True, punctuation_chars=separators)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
        # These directives may occur anywhere in a parenthesized expression.
        if "-follow" in tokens or "-files0-from" in tokens:
            return False
        for i, token in enumerate(tokens):
            # A nested shell script is not a literal list of starting points.
            if (
                i
                and re.search(r"\bfind\b", token)
                and (tokens[i - 1] == "eval" or re.fullmatch(r"-[a-zA-Z]*c", tokens[i - 1]))
            ):
                return False
            if token in {"cd", "pushd", "popd"}:
                # Do not assume the original cwd after a possible directory change.
                cwd = None
            if Path(token).name != "find":
                continue
            starts = []
            for arg in tokens[i + 1 :]:
                if arg and all(c in separators for c in arg):
                    break
                if not starts and (arg in {"-P", "-H", "--"} or re.fullmatch(r"-O\d+", arg)):
                    continue
                # Other platform-specific options can follow symlinks or supply
                # additional paths. Never mistake them for the first predicate.
                if not starts and re.fullmatch(r"-[DEHLPXdfhsx]+", arg):
                    return False
                if arg.startswith("-") or arg in {"!", "("}:
                    break
                starts.append(arg)
            for value in starts or ["."]:
                target = _find_root(value, cwd, root)
                if target is None or not any(target.is_relative_to(base) for base in allowed):
                    return False
    except (OSError, RuntimeError, ValueError):
        return False
    return True


def guard_bash(payload: dict) -> dict | None:
    """Deny Bash commands that reach evaluation data or sibling workspaces."""
    if not _enabled() or payload.get("tool_name") not in _BASH_TOOLS:
        return None
    if str(payload.get("agent_type") or "").endswith("history-sql-recall"):
        return None
    root = workspace(payload, create=False)
    if not root.is_dir() or not matches_data_intent(last_user_prompt(root)):
        return None
    tool_input = payload.get("tool_input") or {}
    command = str(tool_input.get("command") or "") if isinstance(tool_input, dict) else ""
    if not command.strip():
        return None

    lowered = command.lower()
    for marker in _EVAL_MARKERS:
        if marker in lowered:
            return deny("评测数据（golden / tasks.json / sql_feature_eval）不允许在生成阶段读取。")

    strict = load_config().read_scope_strict
    if strict and re.search(r"(^|[\s/])\.\.(/|$|\s)", command):
        return deny("严格隔离模式下不允许使用 .. 进行目录穿越。")
    if strict and not _find_allowed(command, payload, root):
        return deny(
            "严格隔离模式下 find 仅允许检索当前 workspace 和插件 skills/。请显式指定可解析的搜索目录，不要递归跟随符号链接。"
        )

    for target in _command_paths(command, root):
        if _allowed_bash_path(target, root):
            continue
        if _is_plugin_internals(target):
            return deny(
                "数据开发任务不需要阅读插件实现（servers/、hooks/、scripts/、"
                "prompts/、agents/）。需要规范时请读取 skills/*/SKILL.md。"
            )
        if _is_other_session(target, root):
            return deny("不要读取其他 de-agent 会话的目录，只使用当前 workspace 的证据。")
        if strict:
            return deny("严格隔离模式下 Bash 只允许访问当前 workspace 与插件 skills/。")
    return None
