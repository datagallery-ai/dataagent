"""Read regular files from installed plugin packages without loading their code."""

import base64
import os
import re
import stat
from contextlib import ExitStack, contextmanager

from dataagent.bootstrap.paths import builtin_plugins_path
from dataagent.config.declarations import NAME_PATTERN

_MAX_PREVIEW_BYTES = 100 * 1024 * 1024


def _parts(path):
    # POSIX may return surrogate-escaped bytes that cannot be sent as JSON.
    # Reject just this path while _files can still skip the individual entry.
    path.encode("utf-8")
    parts = path.split("/")
    if (
        any(part in {"", ".", "..", "__pycache__"} for part in parts)
        or "\\" in path
        or any(ord(char) < 32 or ord(char) == 127 for char in path)
    ):
        raise ValueError("Invalid plugin path")
    return parts


@contextmanager
def _descriptor(path, flags, *, parent=None):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _read(root, parts, limit):
    with ExitStack() as stack:
        parent = root
        for part in parts[:-1]:
            parent = stack.enter_context(
                _descriptor(part, os.O_RDONLY | os.O_DIRECTORY, parent=parent)
            )
        fd = stack.enter_context(_descriptor(parts[-1], os.O_RDONLY, parent=parent))
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise FileNotFoundError
        if info.st_size > limit:
            raise OverflowError
        with os.fdopen(fd, "rb", closefd=False) as file:
            data = file.read(limit + 1)
        if len(data) > limit:
            raise OverflowError
        return data


@contextmanager
def _installed(home, identifier):
    if not re.fullmatch(NAME_PATTERN, identifier):
        raise ValueError("Invalid plugin ID")
    # Prefer built-in provenance if a manually installed directory collides.
    for source, directory in (("builtin", builtin_plugins_path()), ("home", home / "plugins")):
        with ExitStack() as stack:
            try:
                parent = stack.enter_context(_descriptor(directory, os.O_RDONLY | os.O_DIRECTORY))
                root = stack.enter_context(
                    _descriptor(identifier, os.O_RDONLY | os.O_DIRECTORY, parent=parent)
                )
                manifest = os.stat(".plugin.yaml", dir_fd=root, follow_symlinks=False)
                if not stat.S_ISREG(manifest.st_mode):
                    continue
            except OSError:
                continue
            yield source, root
            return
    raise FileNotFoundError


def _files(root):
    for directory, dirs, names, fd in os.fwalk(".", dir_fd=root, follow_symlinks=False):
        dirs[:] = sorted(name for name in dirs if name != "__pycache__")
        for name in sorted(names):
            path = (directory + "/" + name).removeprefix("./")
            try:
                _parts(path)
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except (OSError, ValueError):
                continue
            if stat.S_ISREG(info.st_mode):
                yield path


def _require_descriptor_support():
    if not hasattr(os, "fwalk") or os.open not in os.supports_dir_fd:
        raise NotImplementedError("Safe plugin browsing requires filesystem descriptors")


def authoring_plugin_tree(home, identifier=None, *, include_files=True):
    """List paths separately from contents so opening a workspace stays cheap."""
    _require_descriptor_support()
    identifiers = {identifier} if identifier is not None else set()
    if identifier is None:
        for directory in (builtin_plugins_path(), home / "plugins"):
            try:
                with _descriptor(directory, os.O_RDONLY | os.O_DIRECTORY) as root:
                    identifiers.update(
                        name for name in os.listdir(root) if re.fullmatch(NAME_PATTERN, name)
                    )
            except OSError:
                continue
    entries = []
    for key in sorted(identifiers):
        try:
            with _installed(home, key) as (source, root):
                entry = {"id": key, "source": source}
                if include_files:
                    entry["paths"] = sorted(_files(root))
                entries.append(entry)
        except FileNotFoundError:
            continue
    return {"plugins": entries}


def read_authoring_plugin_file(home, identifier, path):
    _require_descriptor_support()
    parts = _parts(path)
    with _installed(home, identifier) as (source, root):
        payload = _read(root, parts, _MAX_PREVIEW_BYTES)
    result = {"source": source}
    try:
        if b"\0" in payload:
            raise ValueError
        result["content"] = payload.decode("utf-8")
    except ValueError:
        result.update(content=base64.b64encode(payload).decode("ascii"), encoding="base64")
    return result
