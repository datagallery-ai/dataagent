# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# ============================================================================
"""Call DataOps MCP without registering its execution tools on the agent."""

import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any
from uuid import uuid4

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from dataagent import AgentContext, collect_model_stream

# Bound by the public tool for this invocation, isolated across concurrent sessions.
settings = ContextVar("dataops_settings", default=None)
_tool_scope = ContextVar("dataops_tool_scope", default=None)


def with_unique_execution_marker(sql: str) -> str:
    """给一次 SQL 提交追加唯一注释，避免命中 DataOps 的任务缓存。

    DataOps 按 SQL 文本复用已成功的 adHoc 任务：相同文本再次提交时直接返回
    上一次的成功结果，不会真正重跑。试算清理临时表后的复检、DROP 后的重建
    都会重复提交相同的 SQL，命中的旧结果会造成假成功、Table already exists
    或临时表残留。

    末尾追加唯一注释不改变语句语义，但让每次提交的文本都不同，强制真正执行。
    统一在传输适配层调用，覆盖 prod 与 integration 两条提交路径。
    """
    return f"{sql.rstrip()}\n-- dataops-exec-id: {uuid4().hex}"


async def call_mcp(
    name: str, arguments: dict, *, integration: bool = False, config: dict | None = None
) -> dict:
    config = (settings.get() or {}) if config is None else config
    url = config.get("integration_url") if integration else config.get("url")
    url = url or os.environ.get("DATAOPS_MCP_URL", "")
    if not url:
        return {"success": False, "error": "DataOps MCP URL is not configured"}
    auth = config.get("authorization") or os.environ.get("DATAOPS_AUTHORIZATION", "")
    timeout = float(
        config.get("request_timeout_seconds", os.environ.get("DATAOPS_MCP_TIMEOUT", "300"))
    )
    headers = {"Authorization": auth} if auth else {}
    async with httpx.AsyncClient(
        headers=headers,
        timeout=httpx.Timeout(timeout, read=timeout),
    ) as http_client:
        async with streamable_http_client(url, http_client=http_client) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(name, arguments)
    return normalize_mcp_result(result)


def normalize_mcp_result(result) -> dict[str, Any]:
    """标准化MCP调用结果(模块级公开,供 dataops_prod_adapter 复用).

    官方MCP返回格式:
    - CallToolResult with content: [TextContent(text='{"key": "value"}')]
    - 需要解析JSON字符串

    Returns:
        {
            "success": bool,
            "data": dict|Any,  # 解析后的数据
            "error": str        # 如果isError=True
        }
    """

    # 检查是否错误
    if hasattr(result, "isError") and result.isError:
        content = getattr(result, "content", None)
        error_msg = _extract_text_content(content) or "MCP工具调用失败"
        return {"success": False, "error": error_msg}

    # 尝试解析content
    content = getattr(result, "content", None)
    if content:
        text = _extract_text_content(content)
        if text:
            try:
                parsed = json.loads(text)
                return {"success": True, "data": parsed}
            except json.JSONDecodeError:
                # 非JSON格式,直接返回文本
                return {"success": True, "data": text}

    # 兜底: 尝试model_dump
    if hasattr(result, "model_dump"):
        try:
            dumped = result.model_dump()
            return {"success": True, "data": dumped}
        except Exception:
            pass

    return {"success": True, "data": str(result)}


def _extract_text_content(content) -> str | None:
    """从content中提取TextContent的文本"""
    from mcp.types import TextContent

    if not content:
        return None

    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, TextContent):
                text = getattr(item, "text", None)
                if text:
                    parts.append(str(text))
        return "\n".join(parts) if parts else None

    if isinstance(content, TextContent):
        return getattr(content, "text", None)

    return str(content) if content else None


_ENV_CONFIG = {
    "DATAOPS_ENV": "environment",
    "DATAOPS_EXEC_USER": "exec_user",
    "DATAOPS_TABLE_SUFFIX": "table_suffix",
    "DATAOPS_DISABLE_TEMP_CLEANUP": "disable_temp_cleanup",
    "DATAOPS_ENABLE_DROP_BEFORE_CREATE": "drop_before_create",
}


def getenv(name: str, default: str = "") -> str:
    """Read invocation-local plugin overrides without changing process environment."""
    value = (settings.get() or {}).get(_ENV_CONFIG.get(name, ""))
    return os.environ.get(name, default) if value is None else str(value)


async def invoke_model_text(model, messages, **kwargs) -> str:
    response = await collect_model_stream(model, messages, **kwargs)
    return response.content if isinstance(response.content, str) else response.text


class IntegrationClient:
    """Async client for the self-hosted DataOps MCP wire protocol."""

    def __init__(self, config: dict):
        url = config.get("integration_url") or os.environ.get("DATAOPS_MCP_URL", "")
        self.config = config
        self.url = url

    async def _call(self, name: str, arguments: dict) -> dict:
        result = await call_mcp(name, arguments, integration=True, config=self.config)
        if not result.get("success"):
            raise RuntimeError(result.get("error", "DataOps MCP call failed"))
        data = result.get("data")
        if not isinstance(data, dict):
            raise ValueError("DataOps MCP returned a non-object result")
        return data

    async def submit_job(self, *, resource_id, command, task_type, timeout_sec):
        return await self._call(
            "submit_job",
            {
                "envelope": {
                    "command": with_unique_execution_marker(command),
                    "task_type": task_type,
                    "timeout_sec": timeout_sec,
                },
                "allocation": {"resource_id": resource_id},
            },
        )

    async def poll(self, *, job_id):
        return await self._call("poll_job", {"job_id": job_id})

    async def collect(self, *, job_id):
        return await self._call("collect_job", {"job_id": job_id})

    async def cancel(self, *, job_id):
        return await self._call("cancel_job", {"job_id": job_id})


def table_suffix_for(context: AgentContext | None) -> str:
    """Resolve ``DATAOPS_TABLE_SUFFIX`` from the invocation's DataOps config.

    The plan side and the submit side both call this helper, so a configured
    ``dataops.table_suffix`` applies to DDL, DML, downstream references and
    cleanup alike. An explicit config key wins over the environment fallback.
    """
    options = dataops_options(context)
    if "table_suffix" in options and options.get("table_suffix") is not None:
        return str(options.get("table_suffix") or "")
    return getenv("DATAOPS_TABLE_SUFFIX", "")


def dataops_options(context: AgentContext | None) -> dict:
    """Combine shared transport with only the current caller's business settings."""
    if context is None:
        return {}
    plugin = context.get_plugin_config("de-agent")
    common = dict(plugin.get("dataops", {}))
    # The former merged business block is no longer a fallback for either tool.
    for key in ("quality_check", "enable_thinking", "model"):
        common.pop(key, None)
    scope = _tool_scope.get()
    name = scope[1] if scope is not None and scope[0] is context else "trial_compute_table"
    business = plugin.get(name, {})
    if not isinstance(business, dict):
        business = {}
    return {
        **common,
        **{
            key: business[key]
            for key in ("model", "enable_thinking", "quality_check")
            if key in business
        },
    }


@contextmanager
def dataops_settings(context: AgentContext, tool_name: str | None = None):
    """Keep caller configuration across internal trials/rechecks, isolated per task."""
    current = _tool_scope.get()
    selected = tool_name or (
        current[1] if current is not None and current[0] is context else "trial_compute_table"
    )
    scope_token = _tool_scope.set((context, selected))
    try:
        token = settings.set(dataops_options(context))
        try:
            yield context
        finally:
            settings.reset(token)
    finally:
        _tool_scope.reset(scope_token)
