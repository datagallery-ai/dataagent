"""Timestamped backend logs. The on-disk writer protocol is shared with Node."""

import hashlib
import os
import re
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

_BYTE_UNITS = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3}
_RETENTION_PERCENT = 95


def read_size(key, default, *, minimum=1):
    value = os.getenv(key, str(default)).strip()
    match = re.fullmatch(r"([0-9]+)[ \t]*(B|KB|MB|GB)?", value.upper())
    if match:
        digits = match[1].lstrip("0")
        if 0 < len(digits) <= 16:
            size = int(digits) * _BYTE_UNITS[match[2] or "B"]
            if minimum <= size < 2**53:
                return size
    mb = _BYTE_UNITS["MB"]
    label = f"{minimum // mb}MB" if minimum % mb == 0 else f"{minimum}B"
    raise ValueError(f"{key} must be a positive size in bytes, KB, MB or GB (minimum {label})")


def limits():
    mb = _BYTE_UNITS["MB"]
    single = read_size("DATAAGENT_BACKEND_LOG_MAX_SIZE", 5 * mb, minimum=mb)
    total = read_size("DATAAGENT_BACKEND_LOG_TOTAL_MAX_SIZE", 20 * mb, minimum=5 * mb)
    if total < single:
        raise ValueError(
            "DATAAGENT_BACKEND_LOG_TOTAL_MAX_SIZE must be >= DATAAGENT_BACKEND_LOG_MAX_SIZE"
        )
    return single, total


def _linux_process_stat(pid):
    # The parenthesized command can itself contain spaces and closing parentheses.
    try:
        fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b") ", 1)[1].split()
        return fields[0], fields[19]  # state and start time
    except (OSError, IndexError):
        return None


def _writer_alive(pid):
    if sys.platform.startswith("linux"):
        # Check on every poll: kill(pid, 0) still succeeds for an unreaped zombie.
        stat = _linux_process_stat(pid)
        if stat is not None:
            return stat[0] != b"Z"
    if os.name == "nt":
        # os.kill(pid, 0) on Windows can terminate the target. Query a process handle.
        from ctypes import WinDLL, get_last_error
        from ctypes.wintypes import BOOL, DWORD, HANDLE

        kernel = WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [DWORD, BOOL, DWORD]
        kernel.OpenProcess.restype = HANDLE
        kernel.WaitForSingleObject.argtypes = [HANDLE, DWORD]
        kernel.CloseHandle.argtypes = [HANDLE]
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return get_last_error() != 87  # ERROR_INVALID_PARAMETER for an absent PID
        try:
            return kernel.WaitForSingleObject(handle, 0) != 0
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _generation(pid):
    """Use the same OS process-start identifier as the Node writer."""
    try:
        if sys.platform.startswith("linux"):
            stat = _linux_process_stat(pid)
            if stat is None:
                return None
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            identity = boot + ":" + stat[1].decode()
        elif os.name == "nt":
            from ctypes import WinDLL, byref, c_uint64
            from ctypes.wintypes import BOOL, DWORD, HANDLE

            kernel = WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.argtypes = [DWORD, BOOL, DWORD]
            kernel.OpenProcess.restype = HANDLE
            kernel.CloseHandle.argtypes = [HANDLE]
            handle = kernel.OpenProcess(0x1000, False, pid)
            if not handle:
                return None
            try:
                times = [c_uint64() for _ in range(4)]
                if not kernel.GetProcessTimes(HANDLE(handle), *(byref(t) for t in times)):
                    return None
                identity = str(times[0].value)
            finally:
                kernel.CloseHandle(handle)
        else:
            identity = (
                subprocess.check_output(
                    ["ps", "-o", "lstart=", "-p", str(pid)],
                    env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
                    stderr=subprocess.DEVNULL,
                    timeout=2,
                )
                .decode()
                .strip()
            )
        return hashlib.sha256(identity.encode()).hexdigest()[:15] if identity else None
    except (OSError, subprocess.SubprocessError):
        return None


def _legacy_ticket_stale(path, pid):
    """Older writers stored only a PID. Compare against its current start time."""
    try:
        if sys.platform.startswith("linux"):
            stat = _linux_process_stat(pid)
            if stat is None:
                return False
            boot = int(re.search(rb"^btime (\d+)$", Path("/proc/stat").read_bytes(), re.M)[1])
            started = boot + int(stat[1]) / os.sysconf("SC_CLK_TCK")
        elif os.name == "nt":
            ticks = subprocess.check_output(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    f"(Get-Process -Id {pid}).StartTime.ToFileTimeUtc()",
                ],
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
            started = int(ticks) / 10_000_000 - 11_644_473_600
        else:
            value = subprocess.check_output(
                ["ps", "-o", "lstart=", "-p", str(pid)],
                env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
            started = parsedate_to_datetime(value.decode().strip()).replace(tzinfo=UTC).timestamp()
        return path.stat().st_mtime < started - 2
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


@lru_cache(maxsize=1)
def _own_generation(pid):
    return _generation(pid)


@contextmanager
def writer_lock(directory):
    directory = directory / ".writers"
    directory.mkdir(mode=0o700, exist_ok=True)
    if not stat.S_ISDIR(directory.lstat().st_mode):
        raise NotADirectoryError(directory)
    # Publish a choosing marker, then atomically replace it with a numbered ticket.
    # Concurrent writers with the same ticket are ordered by their unique ID.
    pid = os.getpid()
    generation = _own_generation(pid)
    nonce = uuid4().hex
    # Preserve the existing 32-hex ticket protocol. Old tickets have version 4.
    if generation:
        nonce = generation[:12] + "8" + generation[12:] + nonce[16:]
    owner = f"{pid}-{nonce}"
    checked = set()
    marker = directory / f".writer-0-{owner}"
    marker.touch(mode=0o600, exist_ok=False)

    def tickets():
        for entry in directory.iterdir():
            match = re.fullmatch(r"\.writer-(\d+)-((\d+)-[a-f0-9]{32})", entry.name)
            if match and match[2] != owner:
                other_pid = int(match[3])
                other_nonce = match[2].split("-")[1]
                stale = not _writer_alive(other_pid)
                if not stale and other_nonce[12] == "8" and match[2] not in checked:
                    actual = generation if other_pid == pid else _generation(other_pid)
                    stale = (
                        actual != other_nonce[:12] + other_nonce[13:16]
                        if actual is not None
                        else _legacy_ticket_stale(entry, other_pid)
                    )
                    if not stale:
                        checked.add(match[2])
                if not stale and other_nonce[12] == "4" and match[2] not in checked:
                    stale = _legacy_ticket_stale(entry, other_pid)
                    checked.add(match[2])
                if stale:
                    entry.unlink(missing_ok=True)
                    continue
                yield int(match[1]), match[2]

    try:
        number = 1 + max((n for n, _ in tickets()), default=0)
        marker = marker.rename(directory / f".writer-{number}-{owner}")
        deadline = time.monotonic() + 5
        while any(ticket < (number, owner) for ticket in tickets()):
            if time.monotonic() >= deadline:
                raise OSError("Timed out waiting for log writer")
            time.sleep(0.005)
        yield directory
    finally:
        marker.unlink(missing_ok=True)


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_STAMP_FORMAT = "%Y-%m-%dT%H-%M-%S.%fZ"


def _file_stamp(path):
    local = re.fullmatch(r"backend_([0-9]{14})(?:-([0-9]{6,}))?\.log", path.name)
    if local:
        return (1, int(local[1]), int(local[2] or 0))
    match = re.fullmatch(
        r"backend_([0-9]{13}|[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-[0-9]{2}\.[0-9]{3}Z)\.log",
        path.name,
    )
    if not match:
        return None
    value = match[1]
    if value.isdigit():
        return (0, int(value), 0)
    try:
        date = datetime.strptime(value, _STAMP_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        return None
    return (0, (date - _EPOCH) // timedelta(milliseconds=1), 0)


def _next_file(directory, latest):
    label = datetime.now().strftime("%Y%m%d%H%M%S")
    if latest[0] and int(label) <= latest[1]:
        label = f"{latest[1]:014d}-{latest[2] + 1:06d}"
    return directory / f"backend_{label}.log"


def _cached_active(directory, cache, length, maximum, total):
    # Shared with Node. The directory mtime detects added/removed files, while
    # ordinary appends only change the size of the active file.
    try:
        info = cache.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > 128:
            return None
        match = re.fullmatch(rb"(\d+) (\d+) (\d{14}(?:-\d{6,})?)\n", cache.read_bytes())
        if not match or int(match[1]) != directory.stat().st_mtime_ns:
            return None
        active = directory / f"backend_{match[3].decode()}.log"
        info = active.lstat()
        used = int(match[2]) + info.st_size
        if not stat.S_ISREG(info.st_mode) or used + length > total:
            return None
        if info.st_size + length <= maximum:
            return active, None
        # On rotation the entire previous file becomes history.
        dest = _next_file(directory, _file_stamp(active))
        if not dest.exists():
            return dest, used
    except FileNotFoundError:
        pass
    return None


def _select_active(directory, length, maximum, total):
    files = []
    for path in directory.iterdir():
        stamp = _file_stamp(path)
        if stamp is not None:
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                files.append((stamp, path, info.st_size))
    files.sort()
    latest, active, size = files[-1] if files else ((0, 0, 0), None, 0)
    if not latest[0] or size + length > maximum:
        active = _next_file(directory, latest)
        size = 0
    history = sum(n for _, _, n in files) - size
    # Only prune on overflow. Leave room for subsequent writes, counting the pending line.
    if history + size + length <= total:
        return active, history
    target = total * _RETENTION_PERCENT // 100
    for _, old, old_size in files:
        if history + size + length <= target or old == active:
            break
        old.unlink()
        history -= old_size
    return active, history


def append(directory: Path, line: bytes, maximum: int, total: int):
    if len(line) > maximum:
        marker = b" [truncated]\n"
        line = (
            line[: max(0, maximum - len(marker))].decode("utf-8", "ignore").encode()
            + marker[-maximum:]
        )
    with writer_lock(directory) as writers:
        cache = writers / "backend.active"
        cached = _cached_active(directory, cache, len(line), maximum, total)
        if cached is None or cached[1] is not None:
            # Invalidate before pruning/rotation so an interrupted write forces a rescan.
            cache.unlink(missing_ok=True)
        active, history = cached or _select_active(directory, len(line), maximum, total)
        fd = os.open(
            active, os.O_APPEND | os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600
        )
        with os.fdopen(fd, "ab") as out:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            out.write(line)
        if history is not None:
            label = active.stem.removeprefix("backend_")
            data = f"{directory.stat().st_mtime_ns} {history} {label}\n"
            fd = os.open(cache, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as out:
                out.write(data.encode("ascii"))
