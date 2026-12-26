"""Thin REST client for the semantic-service metadata APIs.

The plugin runs this client inside a stdio MCP server, so it deliberately
depends only on ``httpx`` and the standard library.  Every failure is raised as
:class:`SemanticServiceError` carrying a machine-readable ``kind``; callers must
surface it as a service error instead of interpreting it as "table absent".
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

import httpx

DEFAULT_TABLE_LIST_LIMIT = 25
DEFAULT_TABLE_COLUMNS_LIMIT = 25
DEFAULT_JOINABLE_TABLES_LIMIT = 2000


class SemanticServiceError(RuntimeError):
    """A semantic-service call failed; ``kind`` distinguishes recoverable causes."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def normalize_semantic_base_url(raw_url: str) -> str:
    """Normalize a semantic-service host or API URL to ``/api/semantic/v1``."""
    base = str(raw_url).strip().rstrip("/")
    if not base:
        raise ValueError("Set SEMANTIC_BASE_URL before accessing the semantic service")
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


class SemanticServiceClient:
    """Synchronous client for the metadata endpoints used by the plugin."""

    def __init__(
        self,
        base_url: str,
        *,
        auth: tuple[str, str] | None = None,
        timeout: float = 15.0,
        verify: bool = False,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = normalize_semantic_base_url(base_url)
        self.timeout = timeout
        self.auth = auth
        self._transport = transport
        self._verify = verify

    def __enter__(self) -> "SemanticServiceClient":
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def close(self) -> None:
        """Release the connection pool."""
        self._transport = None

    def get(self, path: str, *, params: Any = None) -> Any:
        return self._request("GET", path, params=params)

    def post(self, path: str, *, json: dict[str, Any]) -> Any:
        return self._request("POST", path, json=json)

    def _request(self, method: str, path: str, **kwargs) -> Any:
        # The shared semantic service can be slow under concurrent recall; one
        # retry turns a transient timeout into a successful recall.
        for attempt in range(2):
            try:
                return self._request_once(method, path, **kwargs)
            except SemanticServiceError as err:
                if err.kind not in {"timeout", "connection"} or attempt == 1:
                    raise
        raise AssertionError("unreachable")

    def _request_once(self, method: str, path: str, **kwargs) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}"
        try:
            with httpx.Client(
                timeout=self.timeout,
                auth=self.auth,
                verify=self._verify,
                transport=self._transport,
                headers={"Accept": "application/json"},
                # The semantic service is an internal address.  Windows system
                # proxies would otherwise intercept it and return a 504 proxy
                # page instead of reaching the service.
                trust_env=False,
            ) as client:
                response = client.request(method, url, **kwargs)
                response.raise_for_status()
                content_type = str(response.headers.get("Content-Type", "")).lower()
                if content_type and "json" not in content_type and "javascript" not in content_type:
                    raise SemanticServiceError(
                        "invalid_response",
                        f"semantic service returned {content_type or 'unknown'} instead of JSON",
                    )
                try:
                    payload = response.json()
                except ValueError as err:
                    raise SemanticServiceError(
                        "invalid_response",
                        f"semantic service response is not valid JSON: {method} {path}",
                    ) from err
        except httpx.TimeoutException as err:
            raise SemanticServiceError(
                "timeout", f"semantic service timed out: {method} {path}"
            ) from err
        except httpx.HTTPStatusError as err:
            status = err.response.status_code if err.response is not None else "unknown"
            raise SemanticServiceError(
                "http", f"semantic service returned HTTP {status}: {method} {path}"
            ) from err
        except httpx.RequestError as err:
            raise SemanticServiceError(
                "connection", f"semantic service is unreachable: {method} {path}"
            ) from err

        if payload is not None and not isinstance(payload, (dict, list)):
            raise SemanticServiceError(
                "invalid_response",
                f"semantic service returned a bare scalar: {method} {path}",
            )
        return payload

    # -- metadata endpoints -------------------------------------------------

    def get_table_list(self, database_name: str, *, limit: int = DEFAULT_TABLE_LIST_LIMIT) -> list:
        """List tables under a semantic database."""
        return self.get(
            "advanced-search/table-list",
            params={"databaseName": database_name, "limit": limit},
        )

    def get_table_columns_info(
        self, table_name: str, *, limit: int = DEFAULT_TABLE_COLUMNS_LIMIT
    ) -> dict:
        """Get column metadata for a fully qualified ``db.table``."""
        return self.get(
            "advanced-search/table-columns-info",
            params={"tableName": table_name, "limit": limit},
        )

    def get_joinable_tables(
        self, table_names: list[str], *, limit: int = DEFAULT_JOINABLE_TABLES_LIMIT
    ) -> list:
        """Get joinable table relationships for the given tables."""
        normalized = [str(name or "").strip() for name in table_names]
        normalized = [name for name in normalized if name]
        if not normalized:
            return []
        params: list[tuple[str, Any]] = [("dbTableNames", name) for name in normalized]
        params.append(("limit", limit))
        return self.get("advanced-search/joinable-tables", params=params)

    def semantic_retrieve(self, query: str) -> dict:
        """Retrieve the semantic bundle relevant to one natural-language query.

        The backend endpoint is unreliable (observed to hang), so callers must
        apply a short timeout and degrade instead of blocking the main flow.
        """
        return self.post("semantic/retrieve", json={"query": query})

    def search_basic(self, payload: dict[str, Any]) -> dict:
        """Run semantic-service basic search."""
        return self.post("search/basic", json=payload)

    def search_entities(
        self, type_name: str, *, limit: int = 200, offset: int = 0
    ) -> list[dict[str, Any]]:
        """Enumerate entities via GET ``search/basic`` (paging for the corpus)."""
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

    def search_dsl(self, query: str) -> dict:
        """Run semantic-service DSL search."""
        return self.get("search/dsl", params={"query": query})

    def get_entity_by_unique_attribute(
        self, type_name: str, attr_name: str, attr_value: str
    ) -> dict:
        """Get an entity by a unique attribute value."""
        path = f"entity/uniqueAttribute/type/{quote(type_name, safe='')}"
        return self.get(path, params={f"attr:{attr_name}": attr_value})

    def get_entity_by_guid(self, guid: str) -> dict:
        """Get an entity by GUID."""
        return self.get(f"entity/guid/{quote(guid, safe='')}")
