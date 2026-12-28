"""Per-command Linux supervisor. Also executed directly with Python -I -S."""

import os
import select
import signal
import subprocess
import sys
from contextlib import suppress


def linux_fd(name: str, argument: int | str) -> int:
    """Some standalone Python builds omit the os wrappers for these Linux fds."""
    if function := getattr(os, name, None):
        return function(argument)
    import ctypes

    library = ctypes.CDLL(None, use_errno=True)
    function = getattr(library, name, None)
    if function is None:
        raise OSError(f"{name} is unavailable in Python and libc")
    if isinstance(argument, str):
        fd = function(os.fsencode(argument), 1)  # MFD_CLOEXEC
    else:
        fd = function(argument, 0)
    if fd == -1:
        error = ctypes.get_errno()
        raise OSError(error, f"{name}: {os.strerror(error)}")
    return fd


class SupervisedCommand(subprocess.Popen):
    """The Runtime owns the control writer. It closes on stop or process exit."""

    def __init__(self, command: list[str], *, status_fd: int, policy_fd: int, **options):
        reader, writer = os.pipe()
        self._control = os.fdopen(writer, "wb", buffering=0)
        with os.fdopen(reader, "rb"):
            try:
                # Never import code from the session's working directory or venv here.
                super().__init__(
                    [
                        sys.executable,
                        "-I",
                        "-S",
                        __file__,
                        str(reader),
                        str(status_fd),
                        str(policy_fd),
                        *command,
                    ],
                    pass_fds=(reader, status_fd, policy_fd),
                    **options,
                )
            except BaseException:
                self.stop()
                raise

    def stop(self) -> None:
        self._control.close()


def _supervise(control: int, status: int, policy: int, command: list[str]) -> int:
    """Stop the whole group on command exit, cancellation or loss of the Runtime."""
    events = select.poll()
    events.register(control, select.POLLIN)
    if events.poll(0):
        return 130
    launcher, *options = command
    child = subprocess.Popen(
        [launcher, "--json-status-fd", str(status), "--seccomp", str(policy), *options],
        pass_fds=(status, policy),
        process_group=0,
    )
    try:
        os.close(0)  # The supervisor must not keep the command's stdin open.
        os.close(status)
        os.close(policy)
        with os.fdopen(linux_fd("pidfd_open", child.pid), "rb", buffering=0) as leader:
            events.register(leader, select.POLLIN)
            events.poll()
    finally:
        # The leader's PID cannot be reused until wait() reaps it.
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        child.wait()
    return child.returncode if child.returncode >= 0 else 128 - child.returncode


if __name__ == "__main__":
    try:
        sys.exit(_supervise(int(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]), sys.argv[4:]))
    except OSError as exc:
        sys.exit(f"Cannot start bwrap: {exc}")
