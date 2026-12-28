"""Session sandbox backend: every command and file operation of a session runs in its view."""

import functools
import inspect
import json
import shlex
import threading
import time
from contextvars import ContextVar
from uuid import uuid4

from langsmith.run_helpers import get_current_run_tree

from dataagent.core.backends.protocol import (
    ExecuteOffloadResult,
    ExecuteResponse,
    FileDownloadResponse,
    FileUploadResponse,
)
from dataagent.core.backends.sandbox import _EXECUTE_CAPTURE_MAX_BYTES, BaseSandbox
from dataagent.diagnostics.render import log_event
from dataagent.sandbox.bwrap import (
    LOG,
    RUN_COMMANDS,
    Completed,
    RunNotStarted,
    RunStopped,
    SandboxError,
    SandboxView,
    run,
)
from dataagent.sandbox.environment import check_entrypoints, prepare_environment

_DOWNLOAD_FILE_LIMIT = 10 * 1024 * 1024
_DOWNLOAD_BATCH_LIMIT = 32 * 1024 * 1024
_OUTPUT_LIMIT = 100_000
# Far above what the framework's helpers print: they bound their own output.
_FRAMEWORK_OUTPUT_LIMIT = 16 * 1024 * 1024
_EMPTY_COMMAND = "Error: Command must be a non-empty string."
_CANCELLED = "Error: Command was cancelled because the run was stopped."
# File operations of BaseSandbox parse errors from their Python helpers as JSON.
# The script starts on the next line, which no model command does by accident.
_INTERNAL_COMMAND = 'python3 -c "\n'
_TIMED_OUT = 124
_USER_STOPPED = 130
# Set while a file operation of the framework runs its helper commands.
_FRAMEWORK = ContextVar("dataagent_sandbox_framework_command", default=False)


def _framework_output(method):
    """Run a file operation of the framework with its helpers answered in plain output."""

    if inspect.iscoroutinefunction(method):
        # The flag has to stay set until the coroutine finishes, not until it is created.
        @functools.wraps(method)
        async def wrapped(self, *args, **kwargs):
            token = _FRAMEWORK.set(True)
            try:
                return await method(self, *args, **kwargs)
            finally:
                _FRAMEWORK.reset(token)

    else:

        @functools.wraps(method)
        def wrapped(self, *args, **kwargs):
            token = _FRAMEWORK.set(True)
            try:
                return method(self, *args, **kwargs)
            finally:
                _FRAMEWORK.reset(token)

    return wrapped


def _from_working_directory(method):
    """Search from the session's output directory unless an absolute directory is given.

    Without a directory the framework searches the root of the file system: the whole of a
    remote sandbox, which here would include every system directory the session can see.
    Commands run in the session's output directory, and a search agrees with them.
    """

    @functools.wraps(method)
    def wrapped(self, pattern, path=None, *args, **kwargs):
        root = self._view.outputs / (path or ".")
        return method(self, pattern, str(root), *args, **kwargs)

    return wrapped


def _async_call(method):
    """Keep all processes of one call, including a whole file batch, cancellable together."""

    @functools.wraps(method)
    async def call(self, *args, **kwargs):
        return await RUN_COMMANDS.run_async(getattr(self, method.__name__), *args, **kwargs)

    return call


def stop_run_commands(run_id: str, thread_id: str | None = None, *, wait: bool = False) -> int:
    """End every sandboxed command of the run and refuse new ones; returns how many were running."""
    stopped = RUN_COMMANDS.cancel(run_id, thread_id, wait=wait)
    log_event(
        LOG,
        "sandbox.cancel",
        secrets=(),
        stage="cancel",
        stopped=stopped,
        runId=run_id,
        threadId=thread_id,
    )
    return stopped


class BubblewrapSandbox(BaseSandbox):
    """Isolate one session with Bubblewrap. Nothing here ever runs a command unsandboxed."""

    enable_capture_offload = True

    def __init__(self, view: SandboxView, *, default_timeout: int, max_timeout: int):
        super().__init__()
        self._view = view
        self._default_timeout = default_timeout
        self._max_timeout = max_timeout
        self._session = RUN_COMMANDS.session(view.sandbox)
        self._generation = -1
        self._lock = threading.Lock()
        self._id = f"bubblewrap-{uuid4().hex}"

    @property
    def id(self) -> str:
        return self._id

    # These operations parse what their own helper commands printed, as every other sandbox
    # backend returns it. Only a command of the model gets the text contract of the local
    # shell, which is what execute() produces outside them.
    ls = _framework_output(BaseSandbox.ls)
    als = _framework_output(BaseSandbox.als)
    read = _framework_output(BaseSandbox.read)
    aread = _framework_output(BaseSandbox.aread)
    _write_preflight = _framework_output(BaseSandbox._write_preflight)
    _awrite_preflight = _framework_output(BaseSandbox._awrite_preflight)
    edit = _framework_output(BaseSandbox.edit)
    aedit = _framework_output(BaseSandbox.aedit)
    delete = _framework_output(BaseSandbox.delete)
    # Apply the context wrapper directly to the coroutine so it spans the await.
    grep = _from_working_directory(_framework_output(BaseSandbox.grep))
    agrep = _from_working_directory(_framework_output(BaseSandbox.agrep))
    glob = _from_working_directory(_framework_output(BaseSandbox.glob))
    aglob = _from_working_directory(_framework_output(BaseSandbox.aglob))

    def _invoke(
        self,
        command: str,
        timeout: int | None,
        *,
        output_limit: int,
        combine: bool = False,
        generation: int | None = None,
    ) -> Completed | ExecuteResponse:
        """Keep the raw bytes of a completed command, or return a tool error."""
        if not isinstance(command, str) or not command.strip():
            return ExecuteResponse(output=_EMPTY_COMMAND, exit_code=1, truncated=False)
        seconds = self._default_timeout if timeout is None else timeout
        if seconds <= 0:
            raise ValueError(f"timeout must be positive, got {seconds}")
        if seconds > self._max_timeout:
            raise ValueError(f"timeout must not exceed {self._max_timeout} seconds, got {seconds}")
        try:
            target = "exec 2>&1\n" + command if combine else command
            result = self._run(
                target, timeout=seconds, output_limit=output_limit, generation=generation
            )
        except RunNotStarted as exc:
            return _not_run(command, str(exc))
        except RunStopped:
            return _interrupted(command, _CANCELLED, _USER_STOPPED)
        except SandboxError as exc:
            return _not_run(command, f"Session sandbox is unavailable: {exc}")
        if result.timed_out:
            return _timeout_error(command, seconds, custom=timeout is not None)
        return result

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        # Allow four bytes per character and one extra to detect clipping.
        limit = _FRAMEWORK_OUTPUT_LIMIT if _FRAMEWORK.get() else _OUTPUT_LIMIT
        result = self._invoke(command, timeout, output_limit=4 * (limit + 1))
        if isinstance(result, ExecuteResponse):
            return result
        if _FRAMEWORK.get():
            # Their helpers are parsed line by line: no placeholder for silence, no labels.
            text = result.stdout.decode("utf-8", "replace")
            if result.exit_code != 0:
                text += result.stderr.decode("utf-8", "replace")
            too_long = len(text) > _FRAMEWORK_OUTPUT_LIMIT
            return ExecuteResponse(
                output=text[:_FRAMEWORK_OUTPUT_LIMIT] if too_long else text,
                exit_code=result.exit_code,
                truncated=too_long or result.truncated,
            )
        output, truncated = _clip(_merge(result.stdout, result.stderr), _OUTPUT_LIMIT)
        return ExecuteResponse(
            output=_attach_exit(output, result.exit_code),
            exit_code=result.exit_code,
            truncated=truncated or result.truncated,
        )

    def _run(
        self,
        command: str,
        *,
        timeout: float,
        stdin: bytes | None = None,
        output_limit: int | None = None,
        generation: int | None = None,
    ) -> Completed:
        began = time.monotonic()
        fields: dict[str, object] = {"commandId": uuid4().hex}
        trace = get_current_run_tree()
        if trace is not None and trace.run_type == "tool":
            if call_id := trace.extra.get("tool_call_id"):
                fields["toolCallId"] = call_id
        try:
            with RUN_COMMANDS.operation(self._session, generation):
                self._prepare()
                result = run(
                    self._view, command, stdin=stdin, timeout=timeout, output_limit=output_limit
                )
            fields.update(
                exitCode=result.exit_code, timedOut=result.timed_out, truncated=result.truncated
            )
            return result
        except SandboxError as exc:
            fields["failure"] = type(exc).__name__
            raise
        finally:
            log_event(
                LOG,
                "sandbox.execute",
                secrets=(),
                stage="execute",
                durationMs=round((time.monotonic() - began) * 1000),
                **fields,
            )

    def _prepare(self) -> None:
        RUN_COMMANDS.check_active()
        with self._lock:
            # After cleanup every backend must rejoin the creation lock.
            if self._generation == self._session.generation and self._view.venv.exists():
                check_entrypoints(self._view.venv)
                return
            try:
                outcome = prepare_environment(self._view)
            except OSError as error:
                raise SandboxError(f"Cannot prepare session environment: {error}") from error
            self._generation = self._session.generation
            log_event(LOG, "sandbox.ready", secrets=(), stage="session", outcome=outcome)

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        packed: list[FileUploadResponse] = []
        for path, content in files:
            _, error = self._transfer(f"cat > {shlex.quote(path)}", content)
            packed.append(FileUploadResponse(path=path, error=error))
        return packed

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        packed: list[FileDownloadResponse] = []
        remaining = _DOWNLOAD_BATCH_LIMIT
        for path in paths:
            limit = min(_DOWNLOAD_FILE_LIMIT, remaining)
            # Stop at the first excess byte, including for streams of unknown size.
            content, error = self._transfer(
                f"head -c {limit + 1} -- {shlex.quote(path)}", output_limit=max(300, limit + 1)
            )
            if content is not None:
                if len(content) > limit:
                    bound = "file" if limit == _DOWNLOAD_FILE_LIMIT else "batch"
                    error = f"Download exceeds {bound} limit ({limit} bytes available)"
                    content = None
                else:
                    remaining -= len(content)
            packed.append(FileDownloadResponse(path=path, content=content, error=error))
        return packed

    def _transfer(
        self, command: str, content: bytes | None = None, *, output_limit: int | None = None
    ) -> tuple[bytes | None, str | None]:
        """Run one upload or download; a failed one yields its error instead of its content."""
        try:
            result = self._run(
                command, stdin=content, timeout=self._max_timeout, output_limit=output_limit
            )
        except SandboxError as exc:
            # A cancelled caller no longer needs an error for each remaining file.
            if RUN_COMMANDS.call_cancelled():
                raise
            return None, str(exc)
        if result.exit_code == 0:
            return result.stdout, None
        reason = result.stderr.decode("utf-8", "replace").strip()[:300]
        return None, reason or f"exit code {result.exit_code}"

    def execute_with_offload(
        self,
        command: str,
        capture_path: str,
        *,
        max_inline_bytes: int,
        max_capture_bytes: int | None = None,
        timeout: int | None = None,
    ) -> ExecuteOffloadResult:
        # The framework's capture pipeline waits for EOF, which a background
        # child can hold open. Monitor the actual command, then feed only its
        # bounded output to the existing in-sandbox storage and preview logic.
        if not self.enable_capture_offload:
            return ExecuteOffloadResult(False, self.execute(command, timeout=timeout))
        cap = _EXECUTE_CAPTURE_MAX_BYTES if max_capture_bytes is None else max_capture_bytes
        if cap < 0 or max_inline_bytes < 0:
            raise ValueError("Output limits must be non-negative")
        seconds = self._default_timeout if timeout is None else timeout
        deadline = time.monotonic() + seconds
        # A cleanup between execution and storage invalidates this result.
        generation = self._session.generation
        result = self._invoke(
            command, timeout, output_limit=cap, combine=True, generation=generation
        )
        if isinstance(result, ExecuteResponse):
            return ExecuteOffloadResult(False, result)
        if len(result.stdout) <= max_inline_bytes:
            return ExecuteOffloadResult(
                False,
                ExecuteResponse(
                    result.stdout.decode("utf-8", "replace"), result.exit_code, result.truncated
                ),
            )
        save, _ = self._snapshot_capture_target(
            "cat", capture_path, max_inline_bytes=max_inline_bytes, max_capture_bytes=cap
        )
        remaining = deadline - time.monotonic()
        try:
            stored = (
                self._run(save, stdin=result.stdout, timeout=remaining, generation=generation)
                if remaining > 0
                else None
            )
        except RunStopped:
            return ExecuteOffloadResult(False, _interrupted(command, _CANCELLED, _USER_STOPPED))
        except SandboxError as exc:
            return _capture_failed(result, str(exc))
        if stored is None or stored.timed_out:
            return ExecuteOffloadResult(
                False, _timeout_error(command, seconds, custom=timeout is not None)
            )
        saved = self._offload_from_snapshot(
            True, ExecuteResponse(stored.stdout.decode("utf-8", "replace"), stored.exit_code)
        )
        if not saved.offloaded or stored.exit_code or saved.response.exit_code:
            reason = stored.stderr.decode("utf-8", "replace").strip()[:300]
            return _capture_failed(result, reason or "incomplete result file")
        saved.response.exit_code = result.exit_code
        saved.response.truncated |= result.truncated
        return saved

    aexecute = _async_call(execute)
    aexecute_with_offload = _async_call(execute_with_offload)
    aupload_files = _async_call(upload_files)
    adownload_files = _async_call(download_files)
    adelete = _async_call(delete)


def _capture_failed(result: Completed, reason: str) -> ExecuteOffloadResult:
    message = f"Error: Cannot save command output: {reason}"
    return ExecuteOffloadResult(False, ExecuteResponse(message, result.exit_code, result.truncated))


def _timeout_error(command: str, seconds: int, *, custom: bool) -> ExecuteResponse:
    message = (
        f"Error: Command timed out after {seconds} seconds (custom timeout). "
        "The command may be stuck or require more time."
        if custom
        else f"Error: Command timed out after {seconds} seconds. For long-running "
        "commands, re-run using the timeout parameter."
    )
    return _interrupted(command, message, _TIMED_OUT)


def _interrupted(command: str, message: str, exit_code: int) -> ExecuteResponse:
    # ls/als parse JSON lines and ignore plain error text.
    if _FRAMEWORK.get() and command.startswith(_INTERNAL_COMMAND):
        message = json.dumps({"error": message})
    return ExecuteResponse(output=message, exit_code=exit_code)


def _not_run(command: str, explanation: str) -> ExecuteResponse:
    """Report a command the sandbox did not run; it never ran outside the sandbox.

    File tools read their scripts' output, so they get the ``{"error": ...}`` row every
    one of those scripts prints on failure, and their shell helpers get a failed exit
    code, so that each reports the reason instead of reading a line of text as a result.
    """
    if command.startswith(_INTERNAL_COMMAND):
        return ExecuteResponse(
            output=json.dumps({"error": explanation}), exit_code=1, truncated=False
        )
    if _FRAMEWORK.get():
        return ExecuteResponse(output=explanation, exit_code=1, truncated=False)
    return ExecuteResponse(output=f"Error: {explanation}", exit_code=None, truncated=False)


def _merge(stdout: bytes, stderr: bytes) -> str:
    """Same contract as the local shell: stdout as written, stderr lines labelled."""
    pieces = [stdout.decode("utf-8", "replace")] if stdout else []
    if stderr:
        lines = stderr.decode("utf-8", "replace").strip().split("\n")
        pieces.extend(f"[stderr] {line}" for line in lines)
    return "\n".join(pieces) if pieces else "<no output>"


def _clip(text: str, limit: int) -> tuple[str, bool]:
    if len(text) > limit:
        return f"{text[:limit]}\n\n... Output truncated at {limit} bytes.", True
    return text, False


def _attach_exit(text: str, returncode: int) -> str:
    if returncode != 0:
        return f"{text.rstrip()}\n\nExit code: {returncode}"
    return text


__all__ = ["BubblewrapSandbox", "SandboxView", "stop_run_commands"]
