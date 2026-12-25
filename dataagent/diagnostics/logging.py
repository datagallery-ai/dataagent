"""Standard Python logging configuration shared by backend hosts and plugins."""

import json
import logging
import os
import sys
import traceback
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path

from dataagent.diagnostics import log_files
from dataagent.diagnostics.render import is_secret_name, redact_log_text, safe_log_fields

_secrets: set[str] = set()
log_context: ContextVar[dict] = ContextVar("dataagent_log_context", default={})


class PrivateRotatingFileHandler(logging.Handler):
    def __init__(self, directory, maximum, total):
        super().__init__()
        self.directory = directory
        self.maximum = maximum
        self.total = total

    def emit(self, record):
        try:
            log_files.append(
                self.directory, (self.format(record) + "\n").encode(), self.maximum, self.total
            )
        except Exception:
            self.handleError(record)

    def handleError(self, record):
        # logging's default fallback prints the original, potentially secret-bearing record.
        if not getattr(self, "_warned", False):
            self._warned = True
            try:
                sys.stderr.write("DataAgent: unable to write backend logs\n")
            except OSError:
                pass


def register_log_secrets(values):
    # Keep prior credentials while in-flight runs continue on their original configuration.
    _secrets.update(value for value in values if isinstance(value, str) and value)


def diagnostic_traceback(error: BaseException, secrets=()) -> str:
    return redact_log_text("".join(traceback.format_exception(error)), (*_secrets, *secrets))


_FIELD_ORDER = ("threadId", "runId", "requestId", "event", "stage", "code")


def _field(value):
    if isinstance(value, str) and not any(c.isspace() or c in '"=|' for c in value):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _format_text(data):
    fields = data.copy()
    fields.pop("module", None)
    level = fields.pop("level")
    prefix = [
        fields.pop("timestamp"),
        "WARNING" if level == "WARN" else level,
        _field(fields.pop("component") or "backend"),
    ]
    message = fields.pop("message")
    stack = fields.pop("stack", None)
    if stack:
        message += "\n" + stack
    keys = dict.fromkeys([*_FIELD_ORDER, *fields])
    for key in keys:
        value = fields.get(key)
        if value is None or value == "":
            continue
        prefix.append(f"{_field(key)}={_field(value)}")
    body = message.replace("\r\n", "\n").replace("\r", "\n")
    return " ".join(prefix) + " | " + body.replace("\n", "\n\t")


class TextFormatter(logging.Formatter):
    def format(self, record):
        return _format_text(self.fields(record))

    def fields(self, record):
        data = {
            "timestamp": datetime.fromtimestamp(record.created, UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "level": record.levelname,
            "component": record.name,
            **{key: value for key, value in log_context.get().items() if not key.startswith("_")},
            "message": record.getMessage(),
        }
        for key in ("threadId", "runId", "requestId", "stage", "code", "stack"):
            if hasattr(record, key):
                data[key] = getattr(record, key)
        if record.exc_info:
            data["stack"] = self.formatException(record.exc_info)
        # Redact before encoding so newlines/quotes in configured secrets still match.
        data = {key: redact_log_text(str(value), tuple(_secrets)) for key, value in data.items()}
        if hasattr(record, "dataagent_event"):
            event = safe_log_fields(record.dataagent_event, tuple(_secrets))
            data.update(event)
            data["message"] = event.get("message", event["event"])
        return data


class JsonFormatter(TextFormatter):
    """One structured record per line for the Node launcher."""

    def format(self, record):
        return json.dumps(self.fields(record), ensure_ascii=False)


def _file_handler(directory):
    maximum, total = log_files.limits()
    for folder in (directory.parent.parent, directory.parent, directory):
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        folder.chmod(0o700)
    return PrivateRotatingFileHandler(directory, maximum, total)


def _log_level(key):
    name = os.environ.get(key, "INFO").strip().upper()
    if name not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        raise ValueError(f"{key} must be DEBUG, INFO, WARNING, ERROR or CRITICAL")
    return getattr(logging, name)


def configure_logging(runtime=None):
    console_level = _log_level("DATAAGENT_CONSOLE_LOG_LEVEL")
    file_level = _log_level("DATAAGENT_FILE_LOG_LEVEL")
    captured = os.environ.get("DATAAGENT_LOG_CAPTURE") == "backend"
    register_log_secrets(value for key, value in os.environ.items() if is_secret_name(key))
    if runtime is not None:
        register_log_secrets(runtime.redaction_secrets)
        state = runtime.paths.state_dir
    else:
        raw = os.environ.get("DATAAGENT_HOME", "").strip() or "~/.dataagent"
        state = Path(raw).expanduser() / "runtime"
    formatter = JsonFormatter() if captured else TextFormatter()
    handlers = []
    file_failed = False
    if not captured:
        try:
            file_handler = _file_handler(state / "logs/backend")
            file_handler.setLevel(file_level)
            handlers.append(file_handler)
        except OSError:
            file_failed = True
    stderr = logging.StreamHandler(sys.stderr)
    stderr.setLevel(min(file_level, console_level) if captured else console_level)
    handlers.append(stderr)
    for handler in handlers:
        handler.setFormatter(formatter)
    logging.basicConfig(level=min(file_level, console_level), handlers=handlers, force=True)
    if file_failed:
        logging.getLogger("dataagent.startup").warning(
            "Unable to initialize backend logs; using stderr",
            extra={"stage": "logging"},
        )
    if runtime is not None:
        logging.getLogger("dataagent.startup").info(
            "Enabled plugins and sources: %s", runtime.report.plugin_origins
        )
