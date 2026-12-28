# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# ============================================================================
"""Plugin business parameters: validation of ``ask-metrics/.plugin.yaml params``.

The section comes from the Agent configuration (YAML). Host-level concerns
(the semantic service, the session output directory) are handed to the plugin
by the compiled-subagent factory, or read from the tool runtime by the
step-by-step tools; they are not plugin parameters.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import MISSING, fields
from typing import Any

from ask_metrics.constants import (
    DEFAULT_ASK_METRICS_LIMIT,
    DEFAULT_ASK_METRICS_PREVIEW_LIMIT,
    MAX_BUSINESS_CONTEXT_LENGTH,
)
from ask_metrics.dialects import ENGINES, Dialect, resolve_dialect
from dataagent import MCPConfig

_KNOWN_KEYS = frozenset({"database", "business_context", "limit", "preview_limit", "result_files"})

_RESERVED = frozenset({"db_id", "dialect", "engine"})
"""Keys of ``database`` that describe the target; every other key configures the connection."""

_MCP_REQUIRED = frozenset(
    field.name
    for field in fields(MCPConfig)
    if field.default is MISSING and field.default_factory is MISSING
)
"""Connection keys the MCP engine cannot run without."""


def _row_limit(value: object, key: str, default: int) -> int:
    """Return a row limit: ``-1`` (no limit) or a non-negative integer, never a boolean."""
    if value is None:
        return default
    if type(value) is not int or (value != -1 and value < 0):
        raise ValueError(f"{key} must be -1 or a non-negative integer, got {value!r}")
    return value


class AskMetricsConfig:
    """Validated ``ask-metrics/.plugin.yaml params`` parameters."""

    def __init__(self, data: Mapping[str, Any] | None = None) -> None:
        raw = dict(data or {})
        unknown = sorted(set(raw) - _KNOWN_KEYS)
        if unknown:
            raise ValueError(
                f"unknown ask-metrics parameter(s) {unknown}; known keys: {sorted(_KNOWN_KEYS)}"
            )

        database = raw.get("database")
        if not isinstance(database, Mapping):
            raise ValueError(
                "ask-metrics requires 'database': {db_id, dialect, engine, ...connection keys}"
            )
        for key in ("db_id", "engine"):
            if key in database and not isinstance(database.get(key), str):
                raise ValueError(f"database.{key} must be a string, got {database.get(key)!r}")

        dialect = resolve_dialect(database.get("dialect"))
        engine_name = (database.get("engine") or dialect.engine or "").strip().lower()
        if engine_name not in ENGINES:
            raise ValueError(
                f"Unsupported database engine {engine_name!r}; choose one of {sorted(ENGINES)}"
                + (
                    ""
                    if dialect.engine
                    else f" (database.engine is required for dialect {dialect.name!r})"
                )
            )
        if dialect.name not in ENGINES[engine_name]:
            raise ValueError(
                f"database.engine {engine_name!r} cannot run {dialect.name} SQL; it serves "
                f"{list(ENGINES[engine_name])}. Use engine 'mcp' or another dialect"
            )

        if engine_name == "mcp":
            connection = {key: value for key, value in database.items() if key not in _RESERVED}
            missing = sorted(_MCP_REQUIRED - connection.keys())
            if missing:
                raise ValueError(
                    "Invalid MCP database configuration: missing required "
                    + ", ".join(f"database.{key}" for key in missing)
                )
            try:
                MCPConfig(**connection)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid MCP database configuration: {exc}") from exc

        business_context = raw.get("business_context")
        if business_context is not None:
            if not isinstance(business_context, str):
                raise ValueError(f"business_context must be a string, got {business_context!r}")
            if len(business_context) > MAX_BUSINESS_CONTEXT_LENGTH:
                raise ValueError(
                    f"business_context must not exceed {MAX_BUSINESS_CONTEXT_LENGTH} characters"
                )

        result_files = raw.get("result_files", True)
        if not isinstance(result_files, bool):
            raise ValueError(f"result_files must be true or false, got {result_files!r}")

        self._database = dict(database)
        self._dialect = dialect
        self._engine = engine_name
        # A blank context carries nothing, so it is left out of the request.
        self._business_context = business_context.strip() or None if business_context else None
        self._limit = _row_limit(raw.get("limit"), "limit", DEFAULT_ASK_METRICS_LIMIT)
        self._preview_limit = _row_limit(
            raw.get("preview_limit"), "preview_limit", DEFAULT_ASK_METRICS_PREVIEW_LIMIT
        )
        self._result_files = result_files

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"AskMetricsConfig(dialect={self._dialect.name!r}, engine={self._engine!r})"

    @property
    def dialect(self) -> Dialect:
        """The resolved SQL dialect of the semantic layer's compiled SQL."""
        return self._dialect

    @property
    def engine(self) -> str:
        """The Data Gateway engine that executes the compiled SQL."""
        return self._engine

    @property
    def business_context(self) -> str | None:
        """Business terms sent with every retrieve or understand request; ``None`` sends none."""
        return self._business_context

    @property
    def limit(self) -> int:
        """The maximum number of rows fetched per query; ``-1`` fetches everything."""
        return self._limit

    @property
    def preview_limit(self) -> int:
        """The maximum number of preview rows per query; ``-1`` previews every fetched row."""
        return self._preview_limit

    @property
    def result_files(self) -> bool:
        """Whether each executed query writes its fetched rows to a session result file."""
        return self._result_files

    @property
    def db_id(self) -> str | None:
        """The configured database label, if any."""
        return self._database.get("db_id")

    def connection_config(self) -> dict[str, Any]:
        """Connection kwargs for the engine: the ``database`` section minus its reserved keys."""
        return {key: value for key, value in self._database.items() if key not in _RESERVED}
