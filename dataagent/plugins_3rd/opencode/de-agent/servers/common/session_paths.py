"""Session-scoped filesystem layout shared by MCP servers and hooks.

All three MCP servers and the hooks run as separate processes, so the only
shared state is on disk.  Every path in this module is derived from one
``workspace`` directory, resolved in this order:

1. ``$DE_AGENT_WORKSPACE``
2. ``workspace`` in ``config.json``
3. ``<cwd>/de-agent-outputs``

The first two are exact overrides: the resolved directory *is* the workspace,
which keeps evaluation runs (one workspace per question) predictable.  Only the
implicit ``<cwd>/de-agent-outputs`` root is task-scoped: the prompt hook creates
one folder per data task and points ``current_task`` at it, so two SQL tasks in
the same conversation never share ``state/artifacts.json`` or evidence.

Keeping the resolution in one place prevents a server from reading evidence
that another server wrote somewhere else.

Discovery is explicit: tools register what they produced in
``state/artifacts.json`` and ``state/evidence.json`` instead of scanning
directories, so one task never consumes another task's leftovers.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import time
from pathlib import Path
from uuid import uuid4

from .config import PluginConfig, _home_dir

try:  # POSIX only; the plugin targets Linux, but keep a portable fallback.
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None


_UNRESOLVED = re.compile(r"^\$\{[^}]+\}$")
_CURRENT_TASK = "current_task"
_TASK_FILE = "task.json"
_SLUG_UNSAFE = re.compile(r"[^\w\u4e00-\u9fff-]+")
_NEW_TASK_MARKERS = (
    "新建一个任务",
    "新建任务",
    "新任务",
    "新的任务",
    "新需求",
    "新的需求",
    "另一个任务",
    "另外一个任务",
    "另起一个任务",
    "再建一个任务",
    "再开发一个任务",
    "再开发",
    "再做一个任务",
    "再做一版",
    "重新做一个任务",
    "重新开发",
    "换一张表",
    "换表",
)
_REUSE_TASK_MARKERS = (
    "继续",
    "修改",
    "补充",
    "再加",
    "增加",
    "调整",
    "优化",
    "同上",
    "这个任务",
    "该任务",
    "刚才",
)
# Explicit pointers to the existing task override a table change; generic
# "继续/修改" does not, so "继续用另一张表做新任务" is still classified as new.
_EXPLICIT_REUSE_MARKERS = (
    "继续刚才",
    "继续上一个",
    "继续之前的",
    "刚才的任务",
    "上一个任务",
    "之前的任务",
    "该任务",
    "这个任务",
    "同上",
)


def _configured_workspace(config: PluginConfig) -> Path | None:
    """Return an explicit workspace override, or ``None`` for task folders."""
    configured = os.environ.get("DE_AGENT_WORKSPACE")
    if configured and not _UNRESOLVED.match(configured.strip()):
        return Path(configured).expanduser()
    if getattr(config, "workspace", None) is not None:
        return config.workspace.expanduser()
    return None


def resolve_root(config: PluginConfig, cwd: str | None = None, *, create: bool = True) -> Path:
    """Resolve the visible output root (``<cwd>/de-agent-outputs`` by default)."""
    configured = _configured_workspace(config)
    root = configured if configured is not None else Path(cwd or Path.cwd()) / "de-agent-outputs"
    root = root.resolve()
    if create:
        root.mkdir(parents=True, exist_ok=True)
    return root


def _current_task_dir(root: Path) -> Path | None:
    """Return the task directory named by ``current_task``, if it still exists."""
    try:
        value = (root / _CURRENT_TASK).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not value:
        return None
    if value == ".":
        return root if root.is_dir() else None
    candidate = (root / value).resolve()
    if not candidate.is_relative_to(root.resolve()) or not candidate.is_dir():
        return None
    return candidate


def _is_legacy_task(root: Path) -> bool:
    """Detect a real flat-workspace task, not an accidentally created shell.

    A directory that only holds ``state/evidence.json`` or ``metadata/`` was
    created by an old MCP call before task folders existed; it should not block
    creating a proper task folder.  Only real task state counts as legacy.
    """
    state = root / "state"
    return state.is_dir() and any(
        (state / name).is_file() for name in ("artifacts.json", "ir.json")
    )


def resolve_workspace(config: PluginConfig, cwd: str | None = None, *, create: bool = True) -> Path:
    """Resolve the workspace shared by hooks and MCP servers.

    An explicit override (``DE_AGENT_WORKSPACE`` / ``config.workspace``) is
    returned verbatim.  Otherwise the current task folder is used, falling back
    to the legacy flat root when no ``current_task`` pointer exists yet.
    ``create=False`` is for intent gating: a non-data prompt must not create an
    output directory.
    """
    configured = _configured_workspace(config)
    if configured is not None:
        return resolve_root(config, cwd, create=create)

    root = resolve_root(config, cwd, create=False)
    current = _current_task_dir(root)
    if current is not None:
        return current
    if _is_legacy_task(root):
        # Legacy layout: real task state lived directly under the output root.
        return root
    if create:
        root.mkdir(parents=True, exist_ok=True)
    return root


def _prompt_cache_path(cwd: str | None) -> Path:
    """Per-cwd prompt cache outside the output tree (no cwd pollution)."""
    digest = hashlib.sha256(str(Path(cwd or Path.cwd()).resolve()).encode()).hexdigest()
    return _home_dir() / ".cac" / "de-agent" / "prompts" / f"{digest}.txt"


def cache_prompt(cwd: str | None, prompt: str, session_id: str | None = None) -> None:
    """Remember the latest prompt/session so later MCP calls can bind the task."""
    if not prompt:
        return
    path = _prompt_cache_path(cwd)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(prompt, encoding="utf-8")
        if session_id:
            path.with_suffix(".session").write_text(str(session_id), encoding="utf-8")
    except OSError:
        pass


def cached_prompt(cwd: str | None) -> str:
    """Read the prompt cached for this cwd, or an empty string."""
    try:
        return _prompt_cache_path(cwd).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def cached_session(cwd: str | None) -> str:
    """Read the CodeAgent session cached with the latest prompt."""
    try:
        return _prompt_cache_path(cwd).with_suffix(".session").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _task_session(task_dir: Path) -> str:
    data = _read_json(task_dir / _TASK_FILE)
    value = data.get("session_id")
    return str(value).strip() if value else ""


_TABLE_REF = re.compile(r"\b[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*\b", re.IGNORECASE)


def _tables(text: str) -> set[str]:
    return {match.group(0).lower() for match in _TABLE_REF.finditer(text or "")}


def _task_prompts(task_dir: Path) -> str:
    data = _read_json(task_dir / _TASK_FILE)
    return "\n".join(str(data.get(key) or "") for key in ("initial_prompt", "last_prompt"))


def _task_initial_prompt(task_dir: Path) -> str:
    return str(_read_json(task_dir / _TASK_FILE).get("initial_prompt") or "").strip()


def _explicit_new_task(prompt: str) -> bool:
    return any(marker in prompt for marker in _NEW_TASK_MARKERS)


def task_relation(prompt: str, current: Path | None = None) -> dict:
    """Classify the current prompt against the current task.

    Returns ``relation`` (``new``/``continue``), ``confidence``
    (``high``/``medium``/``low``) and the signals used.  Hooks never create a
    new task folder from these signals; they are hints for the model, which
    makes the final call via ``start_task(new_task=...)`` or asks the user.
    """
    if current is None:
        return {
            "relation": "new",
            "confidence": "high",
            "reason": "当前没有任务",
            "prompt_tables": sorted(_tables(prompt)),
            "task_tables": [],
        }
    prompt_tables = _tables(prompt)
    task_tables = _tables(_task_prompts(current))
    base = {
        "prompt_tables": sorted(prompt_tables),
        "task_tables": sorted(task_tables),
    }
    if _explicit_new_task(prompt):
        return {
            **base,
            "relation": "new",
            "confidence": "high",
            "reason": "用户明确要求新建/更换任务",
        }
    if any(marker in prompt for marker in _EXPLICIT_REUSE_MARKERS):
        return {
            **base,
            "relation": "continue",
            "confidence": "high",
            "reason": "用户明确指代当前/上一个任务",
        }
    if prompt_tables and task_tables and not (prompt_tables & task_tables):
        return {
            **base,
            "relation": "new",
            "confidence": "medium",
            "reason": "本轮表名与当前任务表名没有交集",
        }
    if prompt_tables and task_tables:
        return {
            **base,
            "relation": "continue",
            "confidence": "high",
            "reason": "本轮表名与当前任务表名有交集",
        }
    if any(marker in prompt for marker in _REUSE_TASK_MARKERS):
        return {
            **base,
            "relation": "continue",
            "confidence": "medium",
            "reason": "出现继续/修改类表述",
        }
    return {
        **base,
        "relation": "continue",
        "confidence": "low",
        "reason": "没有足够信号判断是否同一任务",
    }


def _slug(prompt: str, limit: int = 30) -> str:
    """Build a short, filesystem-safe, human-readable task slug."""
    text = _SLUG_UNSAFE.sub("-", prompt.strip())
    text = re.sub(r"-{2,}", "-", text).strip("-")
    return text[:limit].rstrip("-")


def _unique_name(root: Path, base: str) -> str:
    name = base
    counter = 2
    while (root / name).exists():
        name = f"{base}-{counter}"
        counter += 1
    return name


def _task_name(
    root: Path,
    prompt: str,
    *,
    title: str = "",
    slug_override: str | None = None,
) -> str:
    """Create a unique task folder name from a title or the initial prompt."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    if slug_override is not None:
        slug = slug_override
    else:
        slug = _slug(title or prompt)
    base = f"{stamp}-{slug}" if slug else stamp
    return _unique_name(root, base)


def _write_task_metadata(
    task_dir: Path,
    prompt: str,
    *,
    title: str = "",
    status: str | None = None,
    session_id: str | None = None,
) -> None:
    """Create or refresh ``task.json`` without renaming the task folder."""
    path = task_dir / _TASK_FILE
    data = _read_json(path)
    now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    data["name"] = task_dir.name
    data.setdefault("created_at", now)
    if prompt:
        data.setdefault("initial_prompt", prompt)
        data["last_prompt"] = prompt
    if session_id:
        data["session_id"] = str(session_id)
    if title:
        data["title"] = title
    data["updated_at"] = now
    if status:
        data["status"] = status
    else:
        data.setdefault("status", "active")
    write_json(path, data)


def _create_task(
    root: Path,
    prompt: str,
    *,
    title: str = "",
    status: str = "active",
    slug_override: str | None = None,
    session_id: str | None = None,
) -> Path:
    name = _task_name(root, prompt, title=title, slug_override=slug_override)
    task_dir = root / name
    task_dir.mkdir(parents=True, exist_ok=True)
    _write_task_metadata(task_dir, prompt, title=title, status=status, session_id=session_id)
    if prompt:
        state = task_dir / "state"
        state.mkdir(parents=True, exist_ok=True)
        try:
            (state / "last_user_prompt.txt").write_text(prompt, encoding="utf-8")
        except OSError:
            pass
    (root / _CURRENT_TASK).write_text(name, encoding="utf-8")
    return task_dir


def ensure_task_workspace(
    config: PluginConfig, cwd: str | None = None, prompt: str | None = None
) -> Path:
    """Return a task workspace, creating one on the first real data action.

    MCP servers call this on their first tool call.  A prompt that did not match
    the keyword gate is still a real data task once a de-agent tool is used, so
    the task folder is created here from the cached prompt instead of leaving
    ``state/`` and ``metadata/`` flat under the output root.
    """
    configured = _configured_workspace(config)
    if configured is not None:
        return resolve_root(config, cwd, create=True)

    root = resolve_root(config, cwd, create=True)
    session_id = cached_session(cwd)
    effective_prompt = prompt if prompt is not None else cached_prompt(cwd)
    current = _current_task_dir(root)
    if current is not None:
        # Task boundaries are the model's call (``start_task(new_task=...)``).
        # Reuse until it decides, so a stray marker cannot create a folder.
        return current
    if _is_legacy_task(root) and not session_id:
        # Legacy flat workspace: keep it as the current task.
        (root / _CURRENT_TASK).write_text(".", encoding="utf-8")
        return root
    return _create_task(root, effective_prompt, session_id=session_id)


def prepare_task_workspace(
    config: PluginConfig,
    cwd: str | None,
    prompt: str,
    *,
    provisional: bool = False,
    session_id: str | None = None,
) -> Path:
    """Return the task folder for a data prompt, creating or reusing it.

    A provisional folder is named with the timestamp only; the main agent later
    supplies a short title via ``start_named_task``.  Every prompt reuses the
    current task until the model decides otherwise with ``start_task``.  An
    explicit workspace override bypasses task folders.
    """
    configured = _configured_workspace(config)
    if configured is not None:
        return resolve_root(config, cwd, create=True)

    root = resolve_root(config, cwd, create=True)
    session_id = session_id or cached_session(cwd)
    current = _current_task_dir(root)
    if current is not None:
        if not provisional:
            _write_task_metadata(current, prompt, session_id=session_id)
        return current
    if _is_legacy_task(root) and not session_id:
        # Legacy flat workspace: keep it as the current task, but add metadata.
        (root / _CURRENT_TASK).write_text(".", encoding="utf-8")
        _write_task_metadata(root, prompt)
        return root
    return _create_task(
        root,
        prompt,
        status="provisional" if provisional else "active",
        slug_override="" if provisional else None,
        session_id=session_id,
    )


def _task_is_renameable(task_dir: Path) -> bool:
    """A task can take the model title while it has no real artifacts yet."""
    if not task_dir.is_dir():
        return False
    allowed = {"state/turn.json", "state/turn.json.lock", "task.json", "state/last_user_prompt.txt"}
    for path in task_dir.rglob("*"):
        if path.is_file() and path.relative_to(task_dir).as_posix() not in allowed:
            return False
    return True


def _task_stamp(name: str) -> str:
    parts = name.split("-")
    if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
        return f"{parts[0]}-{parts[1]}"
    return time.strftime("%Y%m%d-%H%M%S")


def start_named_task(
    config: PluginConfig,
    title: str,
    cwd: str | None = None,
    *,
    new_task: bool | None = None,
) -> Path:
    """Create or rename the current task using a short model-generated title.

    ``new_task`` is the model's task-relation verdict.  ``True`` forces a new
    task folder, ``False`` forces reuse, and ``None`` defaults to reuse so an
    omitted verdict never splits the task by accident.
    """
    # An explicit workspace is the task directory itself (evaluation uses one
    # workspace per question); never create a nested task folder there.
    if _configured_workspace(config) is not None:
        return resolve_root(config, cwd, create=True)

    root = resolve_root(config, cwd, create=True)
    prompt = cached_prompt(cwd)
    session_id = cached_session(cwd)
    title = str(title or "").strip()
    current = _current_task_dir(root)
    if current is None:
        if _is_legacy_task(root):
            _write_task_metadata(root, prompt, title=title, status="active", session_id=session_id)
            return root
        return _create_task(root, prompt, title=title, status="active", session_id=session_id)

    is_new = bool(new_task) if new_task is not None else False
    if is_new:
        # A provisional folder created for this exact prompt can simply be
        # renamed.  Otherwise the current folder belongs to an older task and
        # must not be repurposed.
        same_provisional = (
            _task_is_renameable(current)
            and _task_session(current) == session_id
            and _task_initial_prompt(current) == prompt
        )
        if not same_provisional:
            return _create_task(root, prompt, title=title, status="active", session_id=session_id)

    if title and _task_is_renameable(current):
        slug = _slug(title)
        base = f"{_task_stamp(current.name)}-{slug}" if slug else _task_stamp(current.name)
        new_name = _unique_name(root, base)
        new_dir = root / new_name
        current.rename(new_dir)
        (root / _CURRENT_TASK).write_text(new_name, encoding="utf-8")
        _write_task_metadata(new_dir, prompt, title=title, status="active", session_id=session_id)
        return new_dir

    _write_task_metadata(current, prompt, title=title, status="active", session_id=session_id)
    return current


def task_context(
    config: PluginConfig,
    cwd: str | None = None,
    prompt: str | None = None,
) -> dict:
    """Return the model-facing task context: current task, recent tasks and
    the deterministic relation signals.  The model makes the final decision.
    """
    root = resolve_root(config, cwd, create=False)
    configured = _configured_workspace(config)
    current = _current_task_dir(root) if configured is None else (root if root.is_dir() else None)
    effective = str(prompt or cached_prompt(cwd) or "")
    relation = (
        task_relation(effective, current) if current is not None else task_relation(effective, None)
    )
    current_info = {}
    if current is not None:
        data = _read_json(current / _TASK_FILE)
        current_info = {
            "name": current.name,
            "path": str(current),
            "title": data.get("title", ""),
            "initial_prompt": data.get("initial_prompt", ""),
            "last_prompt": data.get("last_prompt", ""),
            "status": data.get("status", ""),
            "session_id": data.get("session_id", ""),
            "updated_at": data.get("updated_at", ""),
        }
    recent = []
    if configured is None and root.is_dir():
        for child in root.iterdir():
            if not child.is_dir() or not (child / _TASK_FILE).is_file():
                continue
            data = _read_json(child / _TASK_FILE)
            recent.append(
                {
                    "name": child.name,
                    "title": data.get("title", ""),
                    "initial_prompt": data.get("initial_prompt", ""),
                    "last_prompt": data.get("last_prompt", ""),
                    "status": data.get("status", ""),
                    "updated_at": data.get("updated_at", ""),
                }
            )
        recent.sort(key=lambda item: str(item.get("updated_at") or ""), reverse=True)
        recent = recent[:5]
    return {
        "ok": True,
        "workspace": str(current) if current is not None else None,
        "cached_prompt": effective,
        "session_id": cached_session(cwd),
        "current_task": current_info,
        "recent_tasks": recent,
        "relation": relation,
    }


def metadata_dir(workspace: Path) -> Path:
    """Directory holding raw semantic-service evidence records."""
    folder = workspace / "metadata"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def reports_dir(workspace: Path) -> Path:
    """Directory holding per-SQL check reports keyed by content hash."""
    folder = workspace / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def state_dir(workspace: Path) -> Path:
    """Directory holding cross-server mutable state."""
    folder = workspace / "state"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def ir_path(workspace: Path) -> Path:
    """Path of the data-task IR document written by the IR hook."""
    return state_dir(workspace) / "ir.json"


def dataops_budget_path(workspace: Path) -> Path:
    """Path of the shared DataOps validation budget."""
    return state_dir(workspace) / "dataops_budget.json"


def evidence_manifest_path(workspace: Path) -> Path:
    """Path of the per-task evidence registry written by the metadata server."""
    return state_dir(workspace) / "evidence.json"


def artifacts_manifest_path(workspace: Path) -> Path:
    """Path of the per-task artifact registry written by the checks server."""
    return state_dir(workspace) / "artifacts.json"


def _read_json(path: Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def write_json(path: Path, payload: dict) -> Path:
    """Write one JSON file atomically (tmp + replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)
    return path


def update_json(path: Path, default: dict, mutate) -> dict:
    """Atomically read-modify-write a JSON file under an exclusive lock."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    with open(lock_path, "a+", encoding="utf-8") as lock:
        if fcntl is not None:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            data = _read_json(path)
            if not data:
                data = copy.deepcopy(default)
            mutate(data)
            temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
            temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(path)
            return data
        finally:
            if fcntl is not None:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _relative(path: Path, workspace: Path) -> str:
    resolved = path.resolve()
    try:
        return resolved.relative_to(workspace.resolve()).as_posix()
    except ValueError:
        return resolved.as_posix()


def _resolve(workspace: Path, value: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = workspace / path
    path = path.resolve()
    if not path.is_relative_to(workspace.resolve()):
        raise ValueError("Path must remain inside the session workspace")
    return path


def save_evidence(workspace: Path, kind: str, query, payload) -> dict:
    """Persist raw evidence and register it for the current task."""
    path = metadata_dir(workspace) / f"{kind}_{uuid4().hex}.json"
    recorded_at_ns = time.time_ns()
    record = {
        "kind": kind,
        "query": query,
        "payload": payload,
        "recorded_at_ns": recorded_at_ns,
    }
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    register_evidence(workspace, kind, query, path, recorded_at_ns)
    return {"data": payload, "evidence_path": str(path)}


def register_evidence(
    workspace: Path, kind: str, query, path: Path, recorded_at_ns: int | None = None
) -> None:
    """Append one evidence file to ``state/evidence.json``."""
    relative = _relative(path, workspace)

    def mutate(data: dict) -> None:
        records = data.setdefault("records", [])
        records.append(
            {
                "kind": kind,
                "query": query,
                "path": relative,
                "recorded_at_ns": recorded_at_ns or time.time_ns(),
            }
        )

    update_json(evidence_manifest_path(workspace), {"records": []}, mutate)


def read_evidence_records(workspace: Path) -> list[dict]:
    """Read registered evidence with its workspace-relative source path."""
    records = []
    for item in _read_json(evidence_manifest_path(workspace)).get("records", []):
        if not isinstance(item, dict) or not item.get("path"):
            continue
        try:
            path = _resolve(workspace, str(item["path"]))
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        timestamp = record.get("recorded_at_ns", item.get("recorded_at_ns", 0))
        source = path.relative_to(workspace.resolve()).as_posix()
        records.append(
            (
                timestamp,
                source,
                {**record, "source": source, "recorded_at_ns": timestamp},
            )
        )
    records.sort(key=lambda item: (item[0], item[1]))
    return [record for _, _, record in records]


def read_evidence(workspace: Path) -> list[dict]:
    """Read only the evidence registered for the current task, in write order."""
    return read_evidence_records(workspace)


def read_artifacts(workspace: Path) -> dict:
    """Return the current task's artifact registry (never a directory scan)."""
    data = _read_json(artifacts_manifest_path(workspace))
    if not isinstance(data.get("artifacts"), list):
        data = {"seq": 0, "artifacts": [], "staging": []}
    data.setdefault("staging", [])
    return data


def register_artifact(
    workspace: Path,
    ddl_path: Path,
    dml_path: Path,
    *,
    stage: str,
    report_path: Path | None = None,
    content_hash: str | None = None,
) -> dict:
    """Register or refresh one DDL/DML pair for the current task."""
    ddl = _relative(ddl_path, workspace)
    dml = _relative(dml_path, workspace)
    report = _relative(report_path, workspace) if report_path is not None else None
    staging = ddl.startswith("state/nl2sql/") or dml.startswith("state/nl2sql/")
    registered_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    entry: dict = {}

    def mutate(data: dict) -> None:
        artifacts = data.setdefault("artifacts", [])
        staging_paths = data.setdefault("staging", [])
        if staging and dml not in staging_paths:
            staging_paths.append(dml)
        for item in artifacts:
            if item.get("ddl") == ddl and item.get("dml") == dml:
                item.update(
                    {
                        "stage": stage,
                        "report_path": report,
                        "content_hash": content_hash,
                        "registered_at": registered_at,
                    }
                )
                if stage == "delivery":
                    item["status"] = "active"
                entry.update(item)
                return
        data["seq"] = int(data.get("seq", 0)) + 1
        new_entry = {
            "id": data["seq"],
            "ddl": ddl,
            "dml": dml,
            "stage": stage,
            "status": "active" if stage == "delivery" else "draft",
            "report_path": report,
            "content_hash": content_hash,
            "registered_at": registered_at,
        }
        artifacts.append(new_entry)
        entry.update(new_entry)

    update_json(
        artifacts_manifest_path(workspace),
        {"seq": 0, "artifacts": [], "staging": []},
        mutate,
    )
    return entry


def register_staging(workspace: Path, path: Path) -> None:
    """Record one NL2SQL staging file without creating a full artifact entry."""
    relative = _relative(path, workspace)

    def mutate(data: dict) -> None:
        staging = data.setdefault("staging", [])
        if relative not in staging:
            staging.append(relative)

    update_json(
        artifacts_manifest_path(workspace),
        {"seq": 0, "artifacts": [], "staging": []},
        mutate,
    )


def retire_artifact(workspace: Path, ddl_path: Path, dml_path: Path) -> bool:
    """Mark one registered pair as retired so the Stop gate ignores it."""
    ddl = _relative(ddl_path, workspace)
    dml = _relative(dml_path, workspace)
    changed = {"value": False}

    def mutate(data: dict) -> None:
        for item in data.get("artifacts", []):
            if item.get("ddl") == ddl and item.get("dml") == dml:
                if item.get("status") != "retired":
                    item["status"] = "retired"
                    changed["value"] = True

    update_json(
        artifacts_manifest_path(workspace),
        {"seq": 0, "artifacts": [], "staging": []},
        mutate,
    )
    return changed["value"]


def active_delivery_artifacts(workspace: Path) -> list[dict]:
    """Return the pairs the Stop gate must check."""
    return [
        item
        for item in read_artifacts(workspace).get("artifacts", [])
        if item.get("stage") == "delivery" and item.get("status") == "active"
    ]


def staged_insert_paths(workspace: Path) -> list[Path]:
    """Return the INSERT staging files registered by NL2SQL for this task."""
    paths = []
    for value in read_artifacts(workspace).get("staging", []):
        try:
            paths.append(_resolve(workspace, str(value)))
        except ValueError:
            continue
    return paths


def retrieval_tables(payload: dict) -> list[dict]:
    """Project coarse retrieval to table names, descriptions and retention periods."""
    tables = []
    seen = set()
    plan = payload.get("dataAccessPlan") if isinstance(payload, dict) else None
    if not isinstance(plan, dict):
        return tables
    for table in plan.get("tables") or []:
        if not isinstance(table, dict):
            continue
        database, name = table.get("db"), table.get("table")
        if not database or not name or (database, name) in seen:
            continue
        seen.add((database, name))
        tables.append(
            {
                "table": f"{database}.{name}",
                "description": table.get("description", ""),
                "dataRetentionPeriodDays": table.get("dataRetentionPeriodDays"),
            }
        )
    return tables


_DIAGNOSTIC_KEYS = frozenset({"diagnostic", "diagnostics", "tooltrace", "reasoningtrace"})


def _without_diagnostics(value):
    """Drop diagnostic-only keys so they never count as business evidence."""
    if isinstance(value, dict):
        return {
            key: _without_diagnostics(item)
            for key, item in value.items()
            if str(key).lower() not in _DIAGNOSTIC_KEYS
        }
    if isinstance(value, list):
        return [_without_diagnostics(item) for item in value]
    return value


def model_evidence(workspace: Path) -> list[dict]:
    """Return deduplicated business evidence, keeping raw responses only on disk."""
    records = []
    seen = set()
    # Keep the latest occurrence: A -> B -> A must still leave A as the latest schema.
    for record in reversed(read_evidence(workspace)):
        payload = record.get("payload")
        if record.get("kind") == "retrieve":
            payload = {"tables": retrieval_tables(payload)}
        projected = {
            "kind": record.get("kind"),
            "query": record.get("query"),
            "payload": _without_diagnostics(payload),
        }
        key = json.dumps(projected, ensure_ascii=False, sort_keys=True)
        if key not in seen:
            seen.add(key)
            records.append(projected)
    return list(reversed(records))
