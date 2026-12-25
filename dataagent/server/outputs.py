"""Read session output files for hosts, independently of Agent streaming events."""

import codecs
import errno
import mimetypes
import os
import stat
import sys
from datetime import UTC, datetime
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from secrets import token_hex

import anyio
from fastapi import HTTPException
from fastapi.responses import FileResponse
from starlette.datastructures import Headers, MutableHeaders

PREVIEW_BYTES = 64 * 1024
_INTERNAL = {"artifacts/conversation_history", "artifacts/large_tool_results"}
# Missing / not-a-directory / symlink-not-followed: all mean "unchecked path, refuse".
_NOT_FOUND_CODES = frozenset({errno.ENOENT, errno.ENOTDIR, errno.EISDIR, errno.ELOOP})
# Per-component drive checks only apply where they change path resolution.
_WINDOWS = os.name == "nt"


def _fold_part(part: str) -> str:
    """Fold one component the way the platform filesystem compares names.

    Mirrors bootstrap.path_key: macOS/Windows filenames compare case-
    insensitively, POSIX byte-exactly, so `_INTERNAL` aliases must be matched
    with the same folding or an `Artifacts/Conversation_History` spelling
    reaches the session history on case-insensitive volumes.
    """
    if sys.platform == "darwin":
        return part.casefold()
    if os.name == "nt":
        return part.lower()
    return part


_INTERNAL_PREFIXES = tuple(
    tuple(_fold_part(part) for part in internal.split("/")) for internal in _INTERNAL
)


def _is_internal(parts: tuple[str, ...]) -> bool:
    """Whether a relative path is (or lives under) an internal output directory."""
    folded = tuple(_fold_part(part) for part in parts)
    return any(folded[: len(prefix)] == prefix for prefix in _INTERNAL_PREFIXES)


def output_file(root: Path, relative: str) -> Path:
    """Only regular files below outputs; never follow links to other sessions."""
    if "\\" in relative or "\x00" in relative or PurePath(relative).anchor:
        raise HTTPException(400, "Invalid output path")
    parts = PurePosixPath(relative).parts
    if not parts or relative.startswith("/") or ".." in parts:
        raise HTTPException(400, "Invalid output path")
    if _WINDOWS:
        # A drive letter in a middle component makes joinpath discard
        # everything before it (Path("base") / "C:" / "x" -> "C:x"), silently
        # leaving the outputs directory; a whole-path anchor check misses it.
        # Single-colon filenames stay legal on POSIX, so this is Windows-only.
        for part in parts:
            if PureWindowsPath(part).drive or PureWindowsPath(part).root:
                raise HTTPException(400, "Invalid output path")
    if _is_internal(parts):
        raise HTTPException(404, "Output file not found")
    current = root
    for part in ("", *parts):
        current = current / part
        if current.is_symlink():
            raise HTTPException(404, "Output file not found")
    if not current.is_file():
        raise HTTPException(404, "Output file not found")
    return current


def list_outputs(root: Path) -> list[dict]:
    if root.is_symlink():
        raise HTTPException(409, "Session outputs directory cannot be a symbolic link")
    if not root.exists():
        return []
    if not root.is_dir():
        raise HTTPException(409, "Session outputs path is not a directory")
    files = []

    def on_error(error):
        raise error  # Permission failures must not masquerade as an empty session.

    for directory, dirs, names in os.walk(root, onerror=on_error, followlinks=False):
        parent = Path(directory)
        for entries in (dirs, names):
            # Same folding as output_file: internal aliases (case variants on
            # macOS/Windows volumes) never appear in the listing either.
            entries[:] = [
                name
                for name in entries
                if not _is_internal((parent / name).relative_to(root).parts)
            ]
        dirs[:] = [name for name in dirs if not (parent / name).is_symlink()]
        for name in names:
            path = parent / name
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue  # The Agent may still be writing/removing files.
            if not stat.S_ISREG(info.st_mode):
                continue
            files.append(
                {
                    "path": path.relative_to(root).as_posix(),
                    "size": info.st_size,
                    "modifiedAt": datetime.fromtimestamp(info.st_mtime, UTC).isoformat(),
                }
            )
    return sorted(files, key=lambda item: (item["modifiedAt"], item["path"]), reverse=True)


def preview_output(root: Path, relative: str) -> dict:
    output_file(root, relative)
    # Reads through the same safely opened handle as the download endpoints.
    with _open_output(root, relative) as stream:
        data = stream.read(PREVIEW_BYTES + 1)
    truncated = len(data) > PREVIEW_BYTES
    try:
        if b"\x00" in data:
            raise ValueError("binary")
        content = codecs.getincrementaldecoder("utf-8")().decode(
            data[:PREVIEW_BYTES], final=not truncated
        )
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(
            415, "Preview supports UTF-8 text only; download the file for full content"
        ) from None
    # Same relative path as list_outputs; content is file text only.
    return {"type": "file", "path": relative, "content": content, "truncated": truncated}


def serve_output(root: Path, relative: str, *, inline: bool) -> FileResponse:
    """Stream a session output file for download or inline preview.

    The file is opened safely once here (path components bound through
    directory fds, symlinks never followed), and that one handle supplies both
    the content-length and the bytes, so neither a whole-file replacement nor
    a path swap during the transfer can desynchronize or redirect the
    response.
    """
    path = output_file(root, relative)
    guessed, _ = mimetypes.guess_type(path.name)
    # no-cache: revalidate with the origin on every use. Embedded resources
    # (markdown images, iframe subresources) carry no revision parameter, and
    # heuristic caching (no explicit freshness) could serve stale copies after
    # an agent overwrites a same-named file.
    headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-cache"}
    if inline and guessed != "application/pdf":
        headers["Content-Security-Policy"] = "sandbox"
    return _OpenedFileResponse(
        _open_output(root, relative),
        path,
        media_type=guessed or "application/octet-stream",
        headers=headers,
        content_disposition_type="inline" if inline else "attachment",
        filename=_disposition_name(path.name),
    )


def _open_output(root: Path, relative: str):
    """Open one output file bound to the pre-checked path components.

    Every component below `root` resolves through a directory fd opened with
    `O_NOFOLLOW`, so a symlink swapped into any position after (or during) the
    pre-flight check is refused instead of being followed to an unchecked
    file — the handle this returns is the only file object the caller reads.
    On platforms without `dir_fd` (Windows) the checked path is opened
    directly and the pre-flight check remains the guard.
    """
    parts = PurePosixPath(relative).parts
    try:
        if os.open in os.supports_dir_fd:
            fd = _open_bound(root, parts)
        else:
            # O_NONBLOCK closes the check→open race against FIFO swaps: without
            # it, opening a path that just became a FIFO blocks; it is a no-op
            # for regular files, and Windows has neither the flag nor FIFOs.
            fd = os.open(root.joinpath(*parts), os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except OSError as error:
        if error.errno in _NOT_FOUND_CODES:
            raise HTTPException(404, "Output file not found") from None
        raise
    try:
        # Whatever the pre-flight check saw, serve only what this handle holds —
        # and only if it is a regular file (a swap may have landed elsewhere).
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise HTTPException(404, "Output file not found")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _open_bound(root: Path, parts) -> int:
    """Walk the checked components under one directory fd each, no symlink following."""
    nofollow = os.O_NOFOLLOW
    directory = os.O_DIRECTORY
    current = os.open(root, os.O_RDONLY | directory | nofollow)
    try:
        for name in parts[:-1]:
            nxt = os.open(name, os.O_RDONLY | directory | nofollow, dir_fd=current)
            os.close(current)
            current = nxt
        return os.open(
            parts[-1],
            os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0),
            dir_fd=current,
        )
    finally:
        os.close(current)


class _RangeNotSatisfiable(Exception):
    """No byte range in the header can be served for this file size."""

    def __init__(self, file_size: int):
        super().__init__(file_size)
        self.file_size = file_size


class _TransferAborted(RuntimeError):
    """The opened file can no longer fill the response it already promised."""


_MAX_RANGES = 100


def _parse_byte_ranges(header: str, file_size: int) -> list[tuple[int, int]] | None:
    """Parse a Range header into normalized, merged (start, end) spans.

    A faithful port of starlette FileResponse's (private) parser so this
    module does not depend on its signature: `bytes` units only, at most 100
    ranges, open-ended and suffix ranges, invalid parts ignored, overlapping
    ranges merged. Returns [] when range handling should be skipped, None for
    a malformed header (400); raises _RangeNotSatisfiable for 416.
    """
    try:
        units, range_part = header.split("=", 1)
    except ValueError:
        return None
    if units.strip().lower() != "bytes":
        return None
    if range_part.count(",") + 1 > _MAX_RANGES:
        return []
    ranges: list[tuple[int, int]] = []
    for part in range_part.split(","):
        part = part.strip()
        # If the range is empty, a single dash, or not "start-end", skip it.
        if not part or part == "-" or "-" not in part:
            continue
        start_str, end_str = part.split("-", 1)
        start_str, end_str = start_str.strip(), end_str.strip()
        try:
            start = int(start_str) if start_str else max(file_size - int(end_str), 0)
            end = (
                int(end_str) + 1
                if start_str and end_str and int(end_str) < file_size
                else file_size
            )
            ranges.append((start, end))
        except ValueError:
            # If the range is not numeric, skip it.
            continue
    if not ranges:
        return None
    if any(not (0 <= start < file_size) for start, _ in ranges):
        raise _RangeNotSatisfiable(file_size)
    if any(start >= end for start, end in ranges):
        return None
    if len(ranges) == 1:
        return ranges
    # Merge overlapping ranges.
    ranges.sort()
    merged: list[tuple[int, int]] = [ranges[0]]
    for start, end in ranges[1:]:
        last_start, last_end = merged[-1]
        if start <= last_end:
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


def _multipart_plan(ranges, boundary: str, file_size: int, content_type: str):
    """Multipart/byteranges plan mirroring FileResponse.generate_multipart.

    The content-length is computed from the exact part-header layout below, so
    the promised length always equals the bytes the send loop produces.
    """
    boundary_len = len(boundary)
    static_header_part_len = 49 + boundary_len + len(content_type) + len(str(file_size))
    content_length = sum(
        (len(str(start)) + len(str(end - 1)) + static_header_part_len)  # Headers
        + (end - start)  # Content
        for start, end in ranges
    ) + (
        4 + boundary_len  # --boundary--
    )
    return (
        content_length,
        lambda start, end: (
            f"--{boundary}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Range: bytes {start}-{end - 1}/{file_size}\r\n"
            f"\r\n"
        ).encode("latin-1"),
    )


class _OpenedFileResponse(FileResponse):
    """FileResponse that streams one pre-opened regular file.

    The constructor reuses the parent's public behavior (stat headers, RFC
    5987 disposition, accept-ranges); the ASGI send path is implemented here
    instead of delegating to the parent's private `_handle_*` loops. Those
    signatures are not API — starlette 1.11 hands them an open file object
    where 1.6 passed a boolean, which a subclass override misreads as "header
    only" and answers Range requests with empty bodies. Every byte is read
    from the one handle opened by the endpoint, so headers and body always
    describe the same copy. Two guarantees the parent does not provide: the
    send loops watch for `http.disconnect` and stop reading once the client
    is gone, and a file truncated in place aborts the response instead of
    spinning on empty reads.
    """

    def __init__(self, file, path, **kwargs):
        self.file = file
        super().__init__(path, stat_result=os.fstat(file.fileno()), **kwargs)

    async def __call__(self, scope, receive, send):
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(self._watch_disconnect, receive, tg.cancel_scope)
                await self._respond(scope, send)
                # Response complete. The watcher is parked on receive() and
                # would otherwise hold the group open until the server drops
                # the connection, so cancel it for a prompt exit.
                tg.cancel_scope.cancel()
        finally:
            self.file.close()

    async def _watch_disconnect(self, receive, cancel_scope):
        # The only receive() caller: the send loops never read messages. ASGI
        # only offers http.disconnect, which real servers deliver once the
        # client goes away — cancelling the group's scope cancels the send
        # loops at their next checkpoint (the scope contains the
        # cancellation), so an abandoned large transfer stops reading.
        while True:
            if (await receive())["type"] == "http.disconnect":
                cancel_scope.cancel()
                return

    async def _respond(self, scope, send):
        header_only = scope["method"].upper() == "HEAD"
        request_headers = Headers(scope=scope)
        http_range = request_headers.get("range")
        http_if_range = request_headers.get("if-range")
        if http_range is None or (
            http_if_range is not None and not self._range_current(http_if_range)
        ):
            await self._send_simple(send, header_only)
        else:
            file_size = self.stat_result.st_size
            try:
                ranges = _parse_byte_ranges(http_range, file_size)
            except _RangeNotSatisfiable as error:
                await self._send_error(
                    send,
                    416,
                    b"Requested range not satisfiable",
                    [("content-range", f"bytes */{error.file_size}")],
                )
                return
            if ranges is None:
                await self._send_error(send, 400, b"Invalid range header", [])
                return
            if not ranges:
                await self._send_simple(send, header_only)
            elif len(ranges) == 1:
                await self._send_single(send, ranges[0], file_size, header_only)
            else:
                await self._send_multipart(send, ranges, file_size, header_only)
        if self.background is not None:
            await self.background()

    def _range_current(self, http_if_range: str) -> bool:
        """Whether an If-Range value still matches this copy of the file."""
        return http_if_range in (self.headers.get("last-modified"), self.headers.get("etag"))

    async def _send_error(self, send, status, body, extra_headers):
        headers = MutableHeaders(raw=list(self.raw_headers))
        for name, value in extra_headers:
            headers[name] = value
        headers["content-length"] = str(len(body))
        await send({"type": "http.response.start", "status": status, "headers": headers.raw})
        await send({"type": "http.response.body", "body": body, "more_body": False})

    async def _send_simple(self, send, header_only):
        # No http.response.pathsend either: this response promises bytes from
        # this handle, not a path the server would re-open by name.
        await send(
            {"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers}
        )
        if header_only:
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return
        stream = anyio.wrap_file(self.file)
        remaining = self.stat_result.st_size
        if remaining == 0:
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return
        while remaining > 0:
            chunk = await stream.read(min(self.chunk_size, remaining))
            if not chunk:
                raise _TransferAborted
            remaining -= len(chunk)
            await send({"type": "http.response.body", "body": chunk, "more_body": remaining > 0})

    async def _send_single(self, send, span, file_size, header_only):
        start, end = span
        headers = MutableHeaders(raw=list(self.raw_headers))
        headers["content-range"] = f"bytes {start}-{end - 1}/{file_size}"
        headers["content-length"] = str(end - start)
        await send({"type": "http.response.start", "status": 206, "headers": headers.raw})
        if header_only:
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return
        stream = anyio.wrap_file(self.file)
        await stream.seek(start)
        await self._send_span(send, stream, start, end)

    async def _send_multipart(self, send, ranges, file_size, header_only):
        boundary = token_hex(13)
        content_length, part_header = _multipart_plan(
            ranges, boundary, file_size, self.headers["content-type"]
        )
        headers = MutableHeaders(raw=list(self.raw_headers))
        headers["content-type"] = f"multipart/byteranges; boundary={boundary}"
        headers["content-length"] = str(content_length)
        await send({"type": "http.response.start", "status": 206, "headers": headers.raw})
        if header_only:
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return
        stream = anyio.wrap_file(self.file)
        for start, end in ranges:
            await send(
                {
                    "type": "http.response.body",
                    "body": part_header(start, end),
                    "more_body": True,
                }
            )
            await stream.seek(start)
            await self._send_span(send, stream, start, end, last_more_body=True)
            await send({"type": "http.response.body", "body": b"\r\n", "more_body": True})
        await send(
            {
                "type": "http.response.body",
                "body": f"--{boundary}--".encode("latin-1"),
                "more_body": False,
            }
        )

    async def _send_span(self, send, stream, start, end, last_more_body=False):
        """Send [start, end) from the opened handle, guarding against shrinkage.

        A regular-file read only comes back short at EOF, so an empty read
        while bytes remain means the file was truncated in place: rereading
        would spin forever and a short body would hang the client on its
        content-length. Abort the response (the server drops the connection)
        instead — the finally in __call__ still closes the handle.
        """
        remaining = end - start
        while remaining > 0:
            chunk = await stream.read(min(self.chunk_size, remaining))
            if not chunk:
                raise _TransferAborted
            remaining -= len(chunk)
            await send(
                {
                    "type": "http.response.body",
                    "body": chunk,
                    "more_body": remaining > 0 or last_more_body,
                }
            )


def _disposition_name(name: str) -> str:
    """Header-safe basename; Starlette adds the RFC 5987 form for non-ASCII names."""
    safe = "".join(ch if ch.isprintable() and ch not in '"\\' else "_" for ch in name)
    return safe or "download"
