"""Read backend logs in the same rotation order as the writer."""

import os

from dataagent.diagnostics.log_files import _file_stamp


def _ordered_logs(directory):
    return sorted(
        (stamp, path)
        for path in directory.glob("backend_*.log")
        if (stamp := _file_stamp(path)) is not None and not path.is_symlink() and path.is_file()
    )


def backend_log_position(directory):
    """Capture the current file and byte offset before submitting a request."""
    files = _ordered_logs(directory)
    if not files:
        return None
    stamp, path = files[-1]
    return (stamp, path), path.stat()


def read_backend_logs(directory, *, since=None):
    start, previous = since or (None, None)
    chunks = []
    for stamp, path in _ordered_logs(directory):
        if start and (stamp, path) < start:
            continue
        with path.open("rb") as stream:
            if (stamp, path) == start:
                current = os.fstat(stream.fileno())
                if os.path.samestat(previous, current) and current.st_size >= previous.st_size:
                    stream.seek(previous.st_size)
            chunks.append(stream.read())
    return b"".join(chunks).decode("utf-8")
