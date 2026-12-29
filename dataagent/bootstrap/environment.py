"""Effective environment: non-empty process variables over one selected dotenv file.

``load_env`` still merges every path it is given, lowest first. Startup and
``refresh_extensions`` pass exactly one file from ``selected_env_path``.
Values are returned, never written back to ``os.environ``, so concurrent SDK
callers cannot pollute each other.
"""

import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path
from types import MappingProxyType

from dotenv import dotenv_values
from dotenv.parser import parse_stream

from dataagent.bootstrap.paths import absolute

RESERVED_ENV = frozenset({"DATAAGENT_HOME", "DATAAGENT_INSTANCE_ID", "DATAAGENT_SANDBOX_ENABLED"})
"""Values that cannot be redefined by a configuration layer."""


@dataclass(frozen=True)
class Environment:
    values: Mapping[str, str] = field(repr=False)
    files: tuple[Path, ...] = ()


def selected_env_path(home: Path, env_file: Path | None) -> Path:
    """``--env-file`` replaces Home ``.env``. ``--config`` does not choose a dotenv."""
    return env_file if env_file is not None else home / ".env"


def read_env_file(path: Path) -> dict[str, str | None]:
    """Parse a required dotenv file without installing its values in the process."""
    if not path.exists():
        raise ValueError(f"Environment file does not exist: {path}")
    if not path.is_file():
        raise ValueError(f"Expected an environment file: {path}")
    content = path.read_text(encoding="utf-8")
    for binding in parse_stream(StringIO(content)):
        if binding.error:
            raise ValueError(f"Invalid environment file {path}, line {binding.original.line}")
    return dotenv_values(stream=StringIO(content))


def _matches_process_home(value: str | None) -> bool:
    selected = os.environ.get("DATAAGENT_HOME")
    if not value or not value.strip() or not selected or not selected.strip():
        return False
    if value == selected:
        return True
    try:
        cwd = Path.cwd()
        # The managed launcher can resolve a relative Home before changing directories.
        launch_cwd = Path(os.environ.get("DATAAGENT_LAUNCH_CWD") or cwd)
        file_home = absolute(value, launch_cwd, expand_home=True).resolve()
        return file_home == absolute(selected, cwd, expand_home=True).resolve()
    except (OSError, RuntimeError, ValueError):
        return False


def load_env(paths: tuple[Path, ...], env_file: Path | None = None) -> Environment:
    """Merge the given files lowest-first, then the explicit file, then the process.

    Missing automatic files are skipped. The explicit file must exist.
    Empty values are ignored and never shadow another value.
    """
    candidates = [*paths, *([env_file] if env_file else [])]
    # A repeated real file keeps its highest-priority position.
    resolved = [path.resolve() for path in candidates]
    values, loaded = {}, []
    for index, path in enumerate(candidates):
        if resolved[index] in resolved[index + 1 :]:
            continue
        if path != env_file and not path.exists() and not path.is_symlink():
            continue
        for name, value in read_env_file(path).items():
            if name in RESERVED_ENV:
                if name == "DATAAGENT_HOME" and _matches_process_home(value):
                    continue  # The CLI has already selected this Home for startup.
                safe_path = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", str(path))
                print(f"Ignoring process-only variable {name} in {safe_path}", file=sys.stderr)
            elif value:  # Empty values mean "undefined" and never shadow a lower layer.
                values[name] = value
        loaded.append(path)
    values.update({key: value for key, value in os.environ.items() if value})
    return Environment(MappingProxyType(values), tuple(loaded))
