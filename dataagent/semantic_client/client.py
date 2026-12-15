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
"""Unified REST client for semantic-service metadata APIs."""

from __future__ import annotations

import logging
import re
import ssl
import time
from base64 import b64encode
from collections.abc import Mapping
from threading import Condition
from typing import Any
from urllib.parse import quote

import httpx

from dataagent.config.settings import SemanticSettings
from dataagent.diagnostics.errors import DataAgentError
from dataagent.diagnostics.render import safe_error
from dataagent.semantic_client.tls import build_ssl_context

logger = logging.getLogger(__name__)

DEFAULT_SEMANTIC_SERVICE_TABLE_LIST_LIMIT = 25
DEFAULT_SEMANTIC_SERVICE_TABLE_COLUMNS_LIMIT = 25
DEFAULT_SEMANTIC_SERVICE_JOINABLE_TABLES_LIMIT = 2000


class SemanticServiceClient:
    """Thin client for ``/api/semantic/v1`` APIs used by semantic tools."""

    def __init__(
        self,
        base_url: str,
        *,
        auth: tuple[str, str] | None = None,
        timeout: float = 30.0,
        verify: bool | ssl.SSLContext = True,
        transport: httpx.BaseTransport | None = None,
        scenario: str | None = None,
    ) -> None:
        """Create a client for the configured semantic-service base URL.

        ``scenario`` tags outgoing requests with ``X-Semantic-Scenario`` (the
        health check is exempt). TLS verification is on by default; ``from_settings``
        applies the configured ``tls`` policy instead.
        """
        self.base_url = normalize_semantic_base_url(base_url)
        self.timeout = timeout
        self.auth = auth
        self.scenario = normalize_semantic_scenario(scenario)
        self._owner = self
        self._condition = Condition()
        self._active_requests = 0
        self._closing = False
        self.client = httpx.Client(
            timeout=timeout,
            auth=auth,
            headers={"Accept": "application/json"},
            verify=verify,
            transport=transport,
        )

    def __enter__(self) -> SemanticServiceClient:
        """Use the client as a context-managed connection pool."""
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        """Close the pool after all active requests finish."""
        self.close()

    @property
    def redaction_secrets(self) -> tuple[str, ...]:
        """Return credentials for host diagnostics without displaying their values."""
        values = [self.auth[1]] if self.auth else []
        if self.auth:
            encoded = b64encode(":".join(self.auth).encode("utf-8")).decode("ascii")
            values.append(encoded)
        return tuple(value for value in values if value)

    @classmethod
    def from_settings(cls, settings: SemanticSettings) -> SemanticServiceClient:
        """Build a client from validated settings without global environment access."""
        auth = None
        if settings.username is not None and settings.password is not None:
            auth = (settings.username, settings.password.get_secret_value())
        return cls(
            settings.base_url,
            auth=auth,
            timeout=settings.timeout_seconds,
            verify=build_ssl_context(settings.tls),
            scenario=settings.semantic_scenario,
        )

    def with_scenario(self, scenario: str) -> SemanticServiceClient:
        """Return a view of this client whose requests carry the scenario header.

        The view is a full client sharing this instance's connection pool and
        in-flight accounting: closing the view is a no-op, and the owner's
        ``close()`` keeps waiting for in-flight view requests. Wrapping a view
        again rebinds the scenario on the same underlying pool.
        """
        view = object.__new__(type(self))
        view.base_url = self.base_url
        view.timeout = self.timeout
        view.auth = self.auth
        view.scenario = normalize_semantic_scenario(scenario)
        view._owner = self._owner
        view.client = self._owner.client
        return view

    def close(self) -> None:
        """Reject new requests and close the pool once active synchronous requests finish.

        Scenario views borrow the pool; closing a view is a no-op.
        """
        if self._owner is not self:
            return
        with self._condition:
            self._closing = True
            while self._active_requests:
                self._condition.wait()
            self.client.close()

    def get_table_list(
        self, database_name: str, *, limit: int = DEFAULT_SEMANTIC_SERVICE_TABLE_LIST_LIMIT
    ) -> list:
        """Get tables under a semantic database."""
        return self.get(
            "advanced-search/table-list", params={"databaseName": database_name, "limit": limit}
        )

    def get_table_columns_info(
        self, table_name: str, *, limit: int = DEFAULT_SEMANTIC_SERVICE_TABLE_COLUMNS_LIMIT
    ) -> dict:
        """Get column metadata for a table."""
        return self.get(
            "advanced-search/table-columns-info", params={"tableName": table_name, "limit": limit}
        )

    def get_columns_sample_values(
        self,
        column_ids: list[str],
        *,
        sample_count: int = 3,
    ) -> dict[str, list[str]]:
        """Get sample values for fully qualified ``db.table.column`` identifiers."""
        if not 0 <= sample_count <= 100:
            raise ValueError("validation error: sample_count must be in [0, 100]")

        normalized: list[str] = []
        for column_id in column_ids:
            name = str(column_id or "").strip()
            parts = name.split(".", 2)
            if len(parts) != 3 or any(not part for part in parts):
                raise ValueError(
                    "validation error: column_ids must use db.table.column identifiers"
                )
            normalized.append(name)
        if not normalized:
            return {}

        params: list[tuple[str, Any]] = [("columnNames", column_id) for column_id in normalized]
        params.extend(
            [
                ("sampleValuesNumber", sample_count),
                ("limit", len(normalized)),
            ]
        )
        payload = self.get("advanced-search/column-value-info", params=params)
        if not isinstance(payload, dict):
            raise ValueError(
                "internal semantic service schema error: column-value-info expected object"
            )

        response_keys = {str(key).casefold(): str(key) for key in payload}
        result: dict[str, list[str]] = {}
        for column_id in normalized:
            response_key = response_keys.get(column_id.casefold())
            if response_key is None:
                continue
            column_info = payload.get(response_key)
            if not isinstance(column_info, dict):
                continue
            samples = column_info.get("sample_values")
            if not isinstance(samples, list):
                continue
            result[column_id] = [
                str(sample.get("value"))
                for sample in samples[:sample_count]
                if isinstance(sample, dict) and sample.get("value") is not None
            ]
        return result

    def semantic_retrieve(
        self, query: str, *, db_name: str | None = None, evidence: str | None = None
    ) -> dict:
        """Retrieve a semantic bundle, optionally scoped to a BIRD database and evidence.

        The service configuration selects its retrieval workflow. Omitting the
        optional arguments preserves the default workflow's request payload.
        """
        payload: dict[str, Any] = {"query": query}
        if db_name is not None:
            payload["db_name"] = db_name
        if evidence is not None:
            payload["evidence"] = evidence
        return self.post(
            "semantic/retrieve", json=payload, headers={"Content-Type": "application/json"}
        )

    def metric_retrieve(
        self,
        query: str,
        *,
        business_context: str | None = None,
        dialect: str | None = None,
    ) -> dict:
        """Compile a natural-language metric question into parameterized SQL.

        ``POST metrics/query/retrieve`` asks the service to split ``query`` into
        sub-questions and compile each one. The returned bundle reports the
        outcome in ``compiledQueries`` and ``missedQueries``. Omitting the
        optional arguments leaves them out of the request body, so the service
        applies its own defaults.
        """
        payload: dict[str, Any] = {"query": query}
        if business_context is not None:
            payload["business_context"] = business_context
        if dialect is not None:
            payload["dialect"] = dialect
        return self.post(
            "metrics/query/retrieve", json=payload, headers={"Content-Type": "application/json"}
        )

    def metric_understand(self, query: str, *, business_context: str | None = None) -> dict:
        """Split a natural-language metric question into QueryRequest objects.

        ``POST metrics/query/understand`` runs only the intent stage of
        ``metrics/query/retrieve``: it returns one QueryRequest per sub-question
        and compiles no SQL. The service ignores every other request field,
        ``dialect`` included. Omitting ``business_context`` leaves it out of the
        request body.
        """
        payload: dict[str, Any] = {"query": query}
        if business_context is not None:
            payload["business_context"] = business_context
        return self.post(
            "metrics/query/understand", json=payload, headers={"Content-Type": "application/json"}
        )

    def metric_compile(self, request: Mapping[str, Any]) -> dict:
        """Compile one QueryRequest into parameterized SQL.

        ``POST metrics/query/compile`` takes the QueryRequest as its body, as
        the caller supplies it. Without ``dataSource.dialect`` the service
        compiles for its own default dialect.
        """
        return self.post(
            "metrics/query/compile",
            json=dict(request),
            headers={"Content-Type": "application/json"},
        )

    def semantic_search_columns(
        self,
        database_name: str,
        keywords: list[str],
        *,
        limit: int = 10,
        search_values: bool = False,
    ) -> list:
        """Search columns by semantic keywords."""
        return self.get(
            "advanced-search/semantic-search-columns",
            params={
                "databaseName": database_name,
                "keywords": keywords,
                "topK": limit,
                "searchColumns": "true",
                "searchValues": "true" if search_values else "false",
            },
        )

    def get_table_relations_path(
        self,
        db_table1: str,
        db_table2: str,
        *,
        max_depth: int = 5,
    ) -> list:
        """Get relation paths connecting two fully qualified tables."""
        return self.get(
            "advanced-search/table-relations-path",
            params={
                "dbTable1": db_table1,
                "dbTable2": db_table2,
                "maxDepth": max_depth,
            },
        )

    def vector_search_column_value(
        self,
        database_name: str,
        table_name: str,
        keyword: str,
        *,
        limit: int = 10,
    ) -> list:
        """Search imported column values by value-vector similarity."""
        return self.get(
            "advanced-search/vector-search-column-value",
            params={
                "keyword": keyword,
                "databaseName": database_name,
                "tableName": table_name,
                "topK": limit,
            },
        )

    def sql_few_shots(self, query: str, *, limit: int = 10) -> list:
        """Search semantic-service SQL examples for an NL2SQL query."""
        return self.get(
            "advanced-search/sql-few-shots",
            params={"query": query, "topK": limit},
        )

    def vector_search_table_desc(
        self, database_name: str, keywords: list[str], *, limit: int = 10
    ) -> list:
        """Search table descriptions by vector similarity."""
        return self.get(
            "advanced-search/vector-search-table-desc",
            params={
                "databaseName": database_name,
                "keywords": keywords,
                "topK": int(limit),
            },
        )

    def get_joinable_tables(
        self, table_names: list[str], *, limit: int = DEFAULT_SEMANTIC_SERVICE_JOINABLE_TABLES_LIMIT
    ) -> list:
        """Get joinable table relationships."""
        normalized: list[str] = []
        dropped = 0
        for table_name in table_names:
            name = str(table_name or "").strip()
            if name:
                normalized.append(name)
            else:
                dropped += 1
        if dropped:
            logger.warning("joinable-tables: skipped %s empty table name(s)", dropped)
        if not normalized:
            return []

        params: list[tuple[str, Any]] = [("dbTableNames", table_name) for table_name in normalized]
        params.append(("limit", limit))
        return self.get("advanced-search/joinable-tables", params=params)

    def search_fulltext(
        self,
        query: str,
        *,
        type_name: str | None = None,
        limit: int = 25,
        offset: int = 0,
        exclude_deleted: bool = False,
    ) -> dict:
        """Run semantic-service full-text search."""
        params: dict[str, Any] = {
            "query": query,
            "limit": limit,
            "offset": offset,
            "excludeDeletedEntities": "true" if exclude_deleted else "false",
        }
        if type_name:
            params["typeName"] = type_name
        return self.get("search/fulltext", params=params)

    def search_entities(self, type_name: str, *, limit: int = 200, offset: int = 0) -> list:
        """Enumerate entities via GET search/basic (distinct from query POST)."""
        if not 1 <= limit <= 200 or offset < 0:
            raise ValueError("Entity paging requires limit in [1, 200] and offset >= 0")
        payload = self.get(
            "search/basic", params={"typeName": type_name, "limit": limit, "offset": offset}
        )
        entities = payload.get("entities") if isinstance(payload, dict) else payload
        if not isinstance(entities, list):
            raise ValueError("search/basic response must contain an entities list")
        if any(not isinstance(entity, dict) for entity in entities):
            raise ValueError("search/basic entities must be objects")
        return entities

    def search_basic(self, payload: dict[str, Any]) -> dict:
        """Run semantic-service basic search."""
        return self.post("search/basic", json=payload, headers={"Content-Type": "application/json"})

    def search_dsl(self, query: str) -> dict:
        """Run semantic-service DSL search."""
        return self.get(
            "search/dsl", params={"query": query}, headers={"Content-Type": "application/json"}
        )

    def get_entity_by_unique_attribute(
        self, type_name: str, attr_name: str, attr_value: str
    ) -> dict:
        """Get an entity by a unique attribute value."""
        path = f"entity/uniqueAttribute/type/{quote(type_name, safe='')}"
        return self.get(path, params={f"attr:{attr_name}": attr_value})

    def get_entity_by_guid(self, guid: str) -> dict:
        """Get an entity by GUID."""
        return self.get(f"entity/guid/{quote(guid, safe='')}")

    def list_retrieval_tables(self) -> dict:
        """List semantic-layer retrieval tables."""
        return self.get("retrieval/tables")

    def get_retrieval_table_schema(self, table: str) -> dict:
        """Get schema for a semantic-layer retrieval table."""
        return self.get(f"retrieval/tables/{quote(table, safe='')}/schema")

    def hybrid_table_columns(self, tables: list[str]) -> list:
        """Batch-fetch physical columns for the given tables via hybrid/table-columns."""
        normalized = [str(name).strip() for name in tables if str(name or "").strip()]
        if not normalized:
            return []
        return self.post(
            "hybrid/table-columns",
            json={"tables": normalized},
            headers={"Content-Type": "application/json"},
        )

    def get(self, path: str, *, params: Any = None, headers: dict[str, str] | None = None) -> Any:
        """Send a GET request and return JSON response."""
        return self._request("GET", path, params=params, headers=headers)

    def post(
        self,
        path: str,
        *,
        json: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> Any:
        """Send a POST request and return JSON response."""
        return self._request("POST", path, json=json, headers=headers)

    def _request(self, method: str, path: str, **kwargs) -> Any:
        """Track in-flight requests so closing never races a worker thread."""
        owner = self._owner
        with owner._condition:
            if owner._closing:
                raise RuntimeError("SemanticServiceClient is closed")
            owner._active_requests += 1
        try:
            return self._send_request(method, path, **kwargs)
        finally:
            with owner._condition:
                owner._active_requests -= 1
                owner._condition.notify_all()

    def _send_request(
        self,
        method: str,
        path: str,
        *,
        params: Any = None,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        """Send a request with JSON completeness checks and audit logging."""
        headers = _scenario_headers(self.scenario, path, headers)
        url = self._url(path)
        started = time.perf_counter()
        try:
            if method.upper() == "GET":
                response = self.client.get(
                    url,
                    params=params,
                    headers=headers,
                )
            elif method.upper() == "POST":
                response = self.client.post(
                    url,
                    json=json,
                    headers=headers,
                )
            else:
                raise ValueError(f"unsupported semantic client method: {method}")
            response.raise_for_status()
            _assert_json_content_type(response)
            try:
                payload = response.json()
            except ValueError as err:
                raise DataAgentError(
                    source="tool",
                    component="semantic-service",
                    fact=f"语义服务响应不是合法 JSON：{method} {path}",
                ) from err
            _assert_minimal_json_shape(payload, path=path)
            elapsed_ms = (time.perf_counter() - started) * 1000
            logger.info(
                "semantic.audit method=%s path=%s status=%s elapsed_ms=%.1f scenario=%s success=true",
                method,
                path,
                getattr(response, "status_code", "-"),
                elapsed_ms,
                self.scenario or "-",
            )
            return payload
        except DataAgentError:
            raise
        except httpx.TimeoutException:
            logger.error(
                "semantic.audit method=%s path=%s success=false error=timeout",
                method,
                path,
            )
            raise
        except httpx.HTTPStatusError as err:
            _log_http_status_error(err, method=method, path=path, secrets=self.redaction_secrets)
            raise
        except httpx.RequestError:
            logger.error(
                "semantic.audit method=%s path=%s success=false error=request",
                method,
                path,
            )
            raise
        except ValueError as err:
            error = DataAgentError(
                source="tool",
                component="semantic-service",
                fact=f"语义服务响应无效：{method} {path}",
            )
            logger.error(
                "semantic.audit source=%s method=%s path=%s success=false error=response_validation",
                error.source,
                method,
                path,
            )
            raise error from err

    def _url(self, path: str) -> str:
        """Build an absolute URL from a relative API path."""
        return f"{self.base_url}/{path.lstrip('/')}"


def normalize_semantic_base_url(raw_url: str) -> str:
    """Normalize semantic-service host or API URL to ``/api/semantic/v1``."""
    base = str(raw_url).strip().rstrip("/")
    if not base:
        raise ValueError("validation error: semantic service base_url must not be empty")
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", base):
        base = f"http://{base}"

    lower = base.lower()
    if lower.endswith("/api/semantic/v1"):
        return base
    if lower.endswith("/api/semantic"):
        return f"{base}/v1"
    if lower.endswith("/api"):
        return f"{base}/semantic/v1"

    return f"{base}/api/semantic/v1"


def normalize_semantic_scenario(value: Any) -> str | None:
    """Normalize a scenario header value; blank values mean no scenario."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("validation error: semantic scenario must be a string")
    return value.strip() or None


def _scenario_headers(
    scenario: str | None, path: str, headers: dict[str, str] | None
) -> dict[str, str] | None:
    """Attach ``X-Semantic-Scenario`` to every request except the health check."""
    if not scenario or path.strip("/") == "health":
        return headers
    merged = dict(headers or {})
    merged.setdefault("X-Semantic-Scenario", scenario)
    return merged


def _assert_json_content_type(response: httpx.Response) -> None:
    """JSON completeness: reject non-JSON Content-Type when the header is present."""
    raw_headers = getattr(response, "headers", None) or {}
    content_type = str(
        raw_headers.get("Content-Type") or raw_headers.get("content-type") or ""
    ).lower()
    if not content_type:
        return
    if "json" not in content_type and "javascript" not in content_type:
        raise ValueError(
            f"internal semantic service content-type error: expected json, got {content_type}"
        )


def _assert_minimal_json_shape(payload: Any, *, path: str) -> None:
    """JSON completeness: body must be object, array, or null (not a bare scalar)."""
    if payload is None or isinstance(payload, (dict, list)):
        return
    raise ValueError(f"internal semantic service schema error: path={path} expected object/array")


def _log_http_status_error(
    err: httpx.HTTPStatusError,
    *,
    method: str,
    path: str,
    secrets: tuple[str, ...] = (),
) -> None:
    """Audit an HTTP status error without wrapping it for retry classification."""
    response = err.response
    status_code = response.status_code if response is not None else None
    upstream_code: str | None = None
    upstream_message: str | None = None

    if response is not None:
        payload = _response_json(response)
        if isinstance(payload, dict):
            upstream_code = _optional_str(payload.get("errorCode") or payload.get("error_code"))
            upstream_message = _optional_str(
                payload.get("errorMessage")
                or payload.get("error_message")
                or payload.get("message")
            )
        if not upstream_message:
            text = getattr(response, "text", "") or ""
            upstream_message = _truncate(text.strip(), 200) if text else None

    if upstream_message:
        error = DataAgentError(source="tool", component="semantic-service", fact=upstream_message)
        upstream_message = safe_error(error, secrets).get("message", "")
    if upstream_code:
        error = DataAgentError(source="tool", component="semantic-service", fact=upstream_code)
        upstream_code = safe_error(error, secrets).get("message", "")
    logger.error(
        "semantic.audit upstream_code=%s upstream_message=%s method=%s path=%s status=%s success=false",
        upstream_code,
        upstream_message,
        method,
        path,
        status_code,
    )


def _response_json(response: httpx.Response) -> Any:
    """Return response JSON when possible."""
    try:
        return response.json()
    except ValueError:
        return None


def _optional_str(value: Any) -> str | None:
    """Convert a value to a non-empty string."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _truncate(text: str, max_len: int) -> str:
    """Truncate text to a maximum length."""
    return text if len(text) <= max_len else f"{text[:max_len]}..."
