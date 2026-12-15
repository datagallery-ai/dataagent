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
"""What every ask-metrics tool reads from its runtime, and how it reports a failure.

The tool entrypoints in ``tools/`` are one file each and share nothing but
this module: the plugin's parameters and the host's semantic-layer client,
read from the context of the call, and the shape of the failure a tool returns
instead of raising. An exception that escapes a tool would reach the model
without the host's redaction.
"""

from __future__ import annotations

from typing import Any

from ask_metrics.config import AskMetricsConfig
from ask_metrics.constants import COMPONENT, PLUGIN_ID
from dataagent import DataAgentError


def settings(context) -> tuple[AskMetricsConfig, Any]:
    """The plugin's parameters and the host's semantic-layer client, as every tool needs them.

    ``get_plugin_config`` returns the whole section of the plugin. Its
    ``run_hooks`` key configures the sub-agent and is not a business parameter.

    Raises:
        DataAgentError: With ``source="config"`` when the parameters are not
            valid or the Agent has no semantic service.
    """
    params = {
        key: value
        for key, value in context.get_plugin_config(PLUGIN_ID).items()
        if key != "run_hooks"
    }
    try:
        config = AskMetricsConfig(params)
    except (TypeError, ValueError) as exc:
        raise DataAgentError(
            source="config",
            component=COMPONENT,
            fact=f"ask-metrics 的插件参数无效：{exc}",
        ) from exc
    client = context.semantic_client
    if client is None:
        raise DataAgentError(
            source="config",
            component=COMPONENT,
            fact="ask-metrics 需要语义层服务：请在 Agent 配置中设置根级 semantic 段（base_url 等）",
        )
    return config, client


def raised_failure(exc: Exception) -> dict[str, str]:
    """``{error, source, component}`` for an exception a tool caught.

    The text is sanitized like a host error. An exception that is not a
    ``DataAgentError`` is reported as an internal failure of the plugin.
    """
    if not isinstance(exc, DataAgentError):
        exc = DataAgentError(
            source="internal", component=COMPONENT, fact=f"ask-metrics tool failed: {exc}"
        )
    return {"error": exc.fact, "source": exc.source, "component": exc.component}
