#!/usr/bin/env python3
"""Single launcher for every plugin hook.

Usage::

    python3 scripts/run_hook.py hooks.files:guard_insert

The launcher validates Python >= 3.11 and ``sqlglot`` before importing the
handler.  Any failure is non-blocking (exit 0, empty stdout) so a broken hook
cannot stop the agent; the reason is written to stderr for ``--debug hooks``.
"""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _read_stdin() -> str:
    """Read hook input as UTF-8 regardless of the process locale.

    Windows hooks may inherit a ``cp936``/``surrogateescape`` stdin, which turns
    UTF-8 payload bytes into lone surrogates and makes the handler fail while
    writing files.  Read the raw bytes and decode them explicitly instead.
    """
    stream = getattr(sys.stdin, "buffer", None)
    if stream is not None:
        return stream.read().decode("utf-8", errors="replace")
    return sys.stdin.read()


def _write_stdout(text: str) -> None:
    stream = getattr(sys.stdout, "buffer", None)
    if stream is not None:
        stream.write(text.encode("utf-8"))
        stream.flush()
    else:
        sys.stdout.write(text)


def _fail(message: str) -> int:
    text = f"[de-agent hook] {message}\n"
    stream = getattr(sys.stderr, "buffer", None)
    if stream is not None:
        stream.write(text.encode("utf-8", errors="replace"))
        stream.flush()
    else:
        sys.stderr.write(text)
    return 0


def main(argv: list[str]) -> int:
    if len(argv) != 2 or ":" not in argv[1]:
        return _fail("usage: run_hook.py <module>:<function>")
    if sys.version_info < (3, 11):
        return _fail(f"Python >= 3.11 is required, got {sys.version.split()[0]}")
    try:
        import sqlglot  # noqa: F401
    except ImportError:
        return _fail("sqlglot is not installed in this interpreter")

    try:
        raw = _read_stdin()
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError as exc:
        return _fail(f"invalid hook input JSON: {exc}")

    module_name, function_name = argv[1].split(":", 1)
    sys.path.insert(0, str(PLUGIN_ROOT))
    try:
        module = importlib.import_module(module_name)
        handler = getattr(module, function_name)
        result = handler(payload)
    except Exception as exc:  # noqa: BLE001 - hooks must never crash the agent
        return _fail(f"{module_name}:{function_name} failed: {type(exc).__name__}: {exc}")

    if result is not None:
        _write_stdout(json.dumps(result, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
