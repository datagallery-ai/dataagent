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
"""SQL dialects the semantic layer compiles for, and the engines that can run each one."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Dialect:
    """One supported ``database.dialect`` value and the names it goes by elsewhere."""

    name: str
    """The normalized configuration value, reported in replies and result-file metadata."""

    service: str
    """The value sent as the retrieve request's ``dialect``, or as the compile request's ``dataSource.dialect``."""

    sqlglot: str
    """The SQLGlot name used for tokenizing, escaping and the read-only check."""

    engine: str | None
    """The engine that runs this dialect by default; ``None`` asks the configuration to name one."""


DIALECTS: dict[str, Dialect] = {
    "sqlite": Dialect("sqlite", "SQLITE", "sqlite", "sqlite"),
    "mysql": Dialect("mysql", "MYSQL", "mysql", "mysql"),
    "postgres": Dialect("postgres", "POSTGRESQL", "postgres", "gaussvector"),
    # SQLGlot 28.1.0 has no GaussDB dialect; its string escaping follows PostgreSQL.
    "gaussdb": Dialect("gaussdb", "GAUSSDB", "postgres", "gaussvector"),
    "clickhouse": Dialect("clickhouse", "CLICKHOUSE", "clickhouse", None),
    "trino": Dialect("trino", "TRINO", "trino", None),
    "starrocks": Dialect("starrocks", "STARROCKS", "starrocks", None),
}
"""The dialects of the retrieve and compile requests, keyed by configuration name."""

DIALECT_ALIASES: dict[str, str] = {"pg": "postgres", "gauss": "gaussdb", "dws": "gaussdb"}
"""Short names the semantic layer also accepts for a dialect."""

ENGINES: dict[str, tuple[str, ...]] = {
    "sqlite": ("sqlite",),
    "mysql": ("mysql",),
    "gaussvector": ("postgres", "gaussdb"),
    # An MCP read tool receives the SQL text as-is, so it serves every dialect.
    "mcp": tuple(DIALECTS),
}
"""The Data Gateway engines this plugin uses and the dialects each one runs."""


def resolve_dialect(value: object) -> Dialect:
    """Return the dialect named by ``value``, accepting the aliases and any letter case."""
    known = f"{sorted(DIALECTS)} (aliases: {sorted(DIALECT_ALIASES)})"
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"database.dialect is required and must be one of {known}")
    name = value.strip().lower()
    name = DIALECT_ALIASES.get(name, name)
    if name not in DIALECTS:
        raise ValueError(f"Unsupported database.dialect {value!r}; choose from {known}")
    return DIALECTS[name]
