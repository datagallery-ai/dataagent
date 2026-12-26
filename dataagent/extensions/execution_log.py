"""Bounded DEBUG previews of actual LangChain runs and configured hook dispatches."""

import json
import logging
import re
from contextlib import contextmanager
from itertools import islice
from pathlib import PurePath
from time import monotonic

from langchain_core.messages import BaseMessage
from langgraph.types import Command
from langsmith.run_helpers import get_current_run_tree

from dataagent.core.backends.utils import validate_path
from dataagent.diagnostics.logging import (
    diagnostic_secrets,
    execution_limit,
    log_context,
    write_execution,
)
from dataagent.diagnostics.render import is_secret_name, redact_preview

logger = logging.getLogger("dataagent.execution")
_MODEL_PARAMS = (
    "model",
    "model_name",
    "temperature",
    "top_p",
    "max_tokens",
    "max_completion_tokens",
    "stop",
    "seed",
    "stream",
    "reasoning_effort",
    "frequency_penalty",
    "presence_penalty",
)
_MEDIA = re.compile(r"data:[^,\s]*;base64,|<svg\b|```(?:echarts|vega|chart|mermaid)\b", re.I)
_BINARY = re.compile(r"[A-Za-z0-9+/]{256,}={0,2}")


class _Preview:
    """Bound the total input examined across nested fields before encoding the line."""

    def __init__(self, maximum, secrets):
        self.remaining = maximum
        self.secrets = secrets
        self.nodes = 96

    def render(self, value, depth=0):
        if self.nodes <= 0 or self.remaining <= 0:
            return "[truncated]"
        self.nodes -= 1
        if depth >= 6:
            return "[depth limit]"
        if isinstance(value, str):
            # A character takes at least one byte. The formatter accounts for
            # UTF-8, escapes, separators and header bytes after redaction.
            sample = value[: self.remaining]
            self.remaining -= len(sample)
            if _MEDIA.search(sample) or re.search(
                r'"(?:series|chart|image_url|base64)"\s*:', sample
            ):
                return "[media]"
            text = redact_preview(value, self.secrets, len(sample))
            return _BINARY.sub("[binary]", text)
        if isinstance(value, (bytes, bytearray, memoryview)):
            return f"[binary {len(value)} bytes]"
        if isinstance(value, dict):
            if value.get("type") in ("image", "image_url", "audio", "video", "file", "chart"):
                return "[" + value["type"] + "]"
            if "series" in value or "chart" in value or "vega" in value:
                return "[chart]"
            result = {}
            for key, item in islice(value.items(), 12):
                if not isinstance(key, str):
                    continue
                if is_secret_name(key):
                    item = "[REDACTED]"
                elif key.lower() in {"base64", "image_url", "artifact", "image", "audio", "video"}:
                    item = "[media]"
                label = self.render(key)
                result[label] = self.render(item, depth + 1)
            if len(value) > 12:
                result["…"] = "[truncated]"
            return result
        if isinstance(value, (list, tuple)):
            items = [self.render(item, depth + 1) for item in value[:6]]
            if len(value) > 6:
                items.append(f"[{len(value) - 6} more]")
            return items
        if value is None or isinstance(value, (bool, int, float)):
            return value
        return f"[{type(value).__name__}]"


def _content(content):
    if not isinstance(content, list):
        return content
    blocks = []
    for block in content[:6]:
        if isinstance(block, str):
            blocks.append(block)
        elif isinstance(block, dict) and block.get("type") in ("text", "input_text", "output_text"):
            blocks.append(block.get("text", ""))
        else:
            kind = block.get("type") if isinstance(block, dict) else None
            blocks.append(
                f"[{kind}]"
                if isinstance(kind, str) and kind.isidentifier() and len(kind) <= 32
                else "[media]"
            )
    if len(content) > 6:
        blocks.append(f"[{len(content) - 6} more blocks]")
    return blocks


def _message(message, resource=None):
    if isinstance(message, BaseMessage):
        role, fields = message.type, vars(message)
    elif isinstance(message, dict):
        # LangChain stores dumpd(BaseMessage) in model inputs and generations.
        fields = message.get("kwargs", message)
        if not isinstance(fields, dict) or "content" not in fields:
            return message
        role = fields.get("type") or fields.get("role") or "message"
    else:
        return message
    preview = {"role": role}
    for key in ("tool_call_id", "status", "tool_calls", "usage_metadata"):
        if fields.get(key):
            preview[key] = fields[key]
    content = fields.get("content", "")
    if resource:
        skill, path = resource
        size = f"{len(content)} chars" if isinstance(content, str) else f"{len(content)} blocks"
        preview["content"] = f"[skill resource: {skill}/{path}, {size}]"
    else:
        preview["content"] = _content(content)
    return preview


def _preview_secrets(secrets):
    """Match raw values and the string forms LangChain passes to callbacks."""
    variants = set()
    for secret in set(filter(None, diagnostic_secrets(secrets))):
        variants.add(secret)
        # ToolMessage can already contain a JSON-encoded tool result.
        variants.add(json.dumps(secret, ensure_ascii=False)[1:-1])
        variants.add(json.dumps(secret)[1:-1])
        # Exception repr chooses quotes based on the entire error message.
        literal = repr(secret)
        variants.add(literal[1:-1])
        if literal.startswith('"'):
            variants.add(literal[1:-1].replace("'", "\\'"))
    return tuple(variants)


def _emit(event, fields, details, secrets=()):
    try:
        maximum = execution_limit()
        secrets = _preview_secrets(secrets)
        header = {"event": event}
        for key, value in fields.items():
            if value is not None and value != "":
                header[key] = redact_preview(str(value), secrets, min(160, maximum))
        parts = []
        preview = _Preview(maximum, secrets)
        for key, value in details.items():
            encoded = json.dumps(preview.render(value), ensure_ascii=False, separators=(",", ":"))
            parts.append(
                f"{key}=" + encoded.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
            )
        body = " ".join(parts) or event
        write_execution(logger, header, body, maximum)
    except Exception:
        # Diagnostics must never replace a tool result or mask the original exception.
        return


def _correlation(run):
    metadata = (run.extra or {}).get("metadata") or {}
    context = log_context.get()
    return {
        "threadId": context.get("threadId") or metadata.get("thread_id"),
        "runId": context.get("runId") or metadata.get("dataagent_root_run_id") or run.trace_id,
        "agent": metadata.get("lc_agent_name"),
        "parentId": run.parent_run_id,
    }


def _skill_catalog(ancestors):
    """Use only the current agent's run tree, including checkpointed model state."""
    for node in ancestors:
        if node.run_type == "tool" and node.name == "task":
            break
        state = node.inputs or {}
        request = state.get("request")
        if isinstance(request, dict):
            state = request.get("state") or state
        if "skills_metadata" in state:
            return state["skills_metadata"] or ()
        # Manifest tool wrappers omit state. Their workflow retains the sibling
        # model's input and the discovery result for this invocation.
        for child in reversed(node.child_runs):
            if child.run_type != "chain":
                continue
            if child.name == "model" and "skills_metadata" in (child.inputs or {}):
                return child.inputs["skills_metadata"] or ()
            if child.name == "SkillsMiddleware.before_agent":
                return (child.outputs or {}).get("skills_metadata") or ()
    return ()


def _skill_path(path):
    path = PurePath(path)
    # POSIX normpath preserves exactly two leading slashes. Collapse those for
    # local file matching without changing Windows UNC drives.
    return PurePath("/", *path.parts[1:]) if path.root == "//" else path


def _skill_resource(path, ancestors):
    if not isinstance(path, str):
        return None
    # Both tool callbacks and model history contain the raw read_file argument.
    try:
        target = _skill_path(validate_path(path))
    except ValueError:
        return None
    for skill in _skill_catalog(ancestors):
        root = _skill_path(skill["path"].replace("\\", "/")).parent
        if target.is_relative_to(root):
            return skill["name"], target.relative_to(root).as_posix()
    # Keep standalone reads of an instruction file private even without a catalog.
    if target.name == "SKILL.md":
        return target.parent.name, target.name
    return None


def _input_message(messages, index, ancestors):
    message = messages[index]
    fields = message.get("kwargs", message) if isinstance(message, dict) else {}
    call_id = fields.get("tool_call_id")
    if not call_id:
        return _message(message)
    # The matching AIMessage can precede the preview window for parallel calls.
    for previous in range(index - 1, -1, -1):
        record = messages[previous]
        if not isinstance(record, dict):
            break
        request = record.get("kwargs", record)
        if request.get("type") == "tool":
            continue
        for call in request.get("tool_calls") or ():
            if call.get("id") == call_id and call.get("name") == "read_file":
                path = call["args"].get("file_path")
                return _message(message, _skill_resource(path, ancestors))
        break
    return _message(message)


def _model_details(run, starting, ancestors):
    if starting:
        params = run.extra.get("invocation_params") or {}
        inputs = run.inputs
        batches = inputs.get("messages")
        messages = batches[0] if batches else inputs.get("prompts", [])
        return {
            "params": {key: params[key] for key in _MODEL_PARAMS if params.get(key) is not None},
            "message_count": len(messages),
            "latest_first": [
                _input_message(messages, index, ancestors)
                for index in reversed(range(max(0, len(messages) - 3), len(messages)))
            ],
        }
    batches = (run.outputs or {}).get("generations")
    if not batches or not batches[0]:
        return {}
    first = batches[0][0]
    return {"output": _message(first.get("message", first.get("text")))}


def _tool_output(run):
    output = (run.outputs or {}).get("output")
    if isinstance(output, Command) and isinstance(output.update, dict):
        messages = output.update.get("messages")
        if messages:
            return messages[-1]
    return output


def _ancestors(run, runs):
    # Middleware spans can be missing from run_map. LangSmith's dotted order
    # still contains each ancestor as <UTC timestamp>Z<run UUID>.
    for segment in reversed(run.dotted_order.split(".")[:-1]):
        ancestor = runs.get(segment.rpartition("Z")[2])
        if ancestor is not None:
            yield ancestor


def _parent_calls(run, ancestors):
    fields = {}
    for ancestor in ancestors:
        if ancestor.run_type != "tool":
            continue
        call_id = ancestor.extra.get("tool_call_id") or ancestor.id
        if ancestor.name == "task":
            fields["task_call_id"] = call_id
            break
        if run.run_type == "llm":
            fields.setdefault("tool_call_id", call_id)
    return fields


def _tool_details(run, fields, starting, secrets, ancestors):
    fields["tool_call_id"] = run.extra.get("tool_call_id") or run.id
    if starting:
        return {"params": run.inputs}
    output = _tool_output(run)
    failed = run.error or getattr(output, "status", None) == "error"
    fields["status"] = "error" if failed else "success"
    resource = None
    if run.name == "read_file":
        resource = _skill_resource(run.inputs.get("file_path"), ancestors)
        if resource:
            skill, path = resource
            types = {"references": "reference", "scripts": "script", "assets": "asset"}
            resource_type = (
                "instruction" if path == "SKILL.md" else types.get(path.partition("/")[0], "other")
            )
            fields.update(skill=skill, resource_type=resource_type)
            _emit("skill.read", fields, {"path": path}, secrets)
    return {"result": _message(output, resource)}


def _log_skill_load(run, fields, secrets):
    # A cached catalog returns no state update. An empty catalog is still a load.
    update = run.outputs or {}
    if "skills_metadata" not in update and not run.error:
        return
    skills = update.get("skills_metadata") or []
    errors = update.get("skills_load_errors") or []
    status = "success"
    if run.error or errors:
        status = "partial" if skills else "error"
    fields.update(status=status, count=len(skills), error_count=len(errors) + int(bool(run.error)))
    details = {"skills": [skill["name"] for skill in skills[:6]]}
    if len(skills) > 6:
        details["omitted"] = len(skills) - 6
    if run.error:
        details["error"] = str(run.error).partition("\n")[0]
    _emit("skill.load", fields, details, secrets)


def _kind(run, runs):
    if run.run_type == "llm":
        return "model"
    if run.run_type == "tool":
        return "tool"
    if run.run_type == "chain" and run.name == "SkillsMiddleware.before_agent":
        return "skill"
    parent = runs.get(str(run.parent_run_id))
    if run.run_type == "chain" and parent and parent.run_type == "tool" and parent.name == "task":
        return "subagent"
    return None


def log_run(run, runs, secrets, *, starting):
    if not logger.isEnabledFor(logging.DEBUG):
        return
    try:
        kind = _kind(run, runs)
        if kind is None or (kind == "skill" and starting):
            return
        ancestors = list(_ancestors(run, runs))
        fields = {**_correlation(run), **_parent_calls(run, ancestors)}
        if not starting:
            fields["duration_ms"] = max(
                0, round((run.end_time - run.start_time).total_seconds() * 1000)
            )
        if kind == "skill":
            _log_skill_load(run, fields, secrets)
            return
        fields["tool_run_id" if kind == "tool" else kind + "_call_id"] = run.id
        fields[kind] = run.name
        error = run.error
        if kind == "model":
            details = _model_details(run, starting, ancestors)
        elif kind == "tool":
            details = _tool_details(run, fields, starting, secrets, ancestors)
        else:
            error = error or (run.extra.get("metadata") or {}).get("dataagent.subagent.error")
            messages = ((run.inputs if starting else run.outputs) or {}).get("messages")
            details = {"message": _message(messages[-1])} if messages else {}
        phase = "input" if starting else "output"
        if error or fields.get("status") == "error":
            phase = "error"
            if error:
                details = {"error": str(error).partition("\n")[0]}
        _emit(f"{kind}.{phase}", fields, details, secrets)
    except Exception:
        # A custom Runnable may use a different payload shape.
        return


@contextmanager
def log_hook(event, name, request=None):
    if not logger.isEnabledFor(logging.DEBUG):
        yield
        return
    try:
        run = get_current_run_tree()
        fields = _correlation(run) if run else {}
        if run:
            fields["hook_run_id"] = run.id
        if request is not None:
            tool_call = getattr(request, "tool_call", {})
            fields.update(tool=tool_call.get("name"), tool_call_id=tool_call.get("id"))
    except Exception:
        fields = {}
    fields.update(hook=event, handler=name)
    _emit("hook.start", fields, {})
    start = monotonic()
    try:
        yield
    except BaseException as error:
        fields["duration_ms"] = round((monotonic() - start) * 1000)
        _emit("hook.error", fields, {"error": type(error).__name__})
        raise
    else:
        fields["duration_ms"] = round((monotonic() - start) * 1000)
        _emit("hook.end", fields, {})
