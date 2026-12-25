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
"""Configured native models and process-local dependencies for ToolRuntime.context.

Agent supplies AgentContext through native invocation arguments, never through
messages, checkpoint state or client-supplied configuration. No global client cache.
"""

from contextlib import AbstractContextManager
from copy import deepcopy
from pathlib import Path
from threading import Lock
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, PrivateAttr

from dataagent.bootstrap import PreparedRuntime
from dataagent.bootstrap.config_files import expand_env, validate_against
from dataagent.bootstrap.environment import selected_env_path
from dataagent.bootstrap.paths import SessionPaths
from dataagent.config.declarations import HITLConfig
from dataagent.config.plugins import resolve_plugins
from dataagent.config.settings import ModelSettings
from dataagent.core.middleware.summarization import compute_summarization_defaults
from dataagent.semantic_client import SemanticServiceClient


def context_limits(model) -> dict:
    limit = (model.profile or {}).get("max_input_tokens")
    kind, value = compute_summarization_defaults(model)["trigger"]
    return {
        "maxInputTokens": limit,
        "summaryThreshold": int(limit * value) if kind == "fraction" else value,
    }


def build_model(runtime: PreparedRuntime, name: str | None = None) -> BaseChatModel:
    """Build an unbound native chat model by configured alias; never silently fall back."""
    settings = runtime.settings
    alias = settings.dataagent.model if name is None else name
    if alias not in settings.models:
        raise ValueError(f"Unknown model alias: {alias!r}")
    config = settings.models.get(alias)
    values = config.model_dump()
    values["api_key"] = config.api_key.get_secret_value()
    config = validate_against(
        ModelSettings,
        expand_env(
            values,
            runtime.model_environment,
            source=f"models.{alias}",
            home=runtime.paths.home,
            location=("models", alias),
            dotenv=selected_env_path(runtime.paths.home, runtime.report.env_file),
        ),
        f"models.{alias}",
    )
    kwargs = {}
    if config.temperature is not None:
        kwargs["temperature"] = config.temperature
    if config.max_tokens is not None:
        kwargs["max_tokens"] = config.max_tokens
    if config.extra_body:
        kwargs["extra_body"] = dict(config.extra_body)
    # langchain-openai 只在使用默认 OpenAI base URL 时自动开启 stream_usage；
    # 配置了自定义 base_url 就不会开启，流式 AIMessage 因此拿不到 usage_metadata，
    # trace 的模型 span 也就写不出 gen_ai.usage.*。需要用量上报时在模型配置里
    # 显式设置 stream_usage: true。
    model = ChatOpenAI(
        model=config.name,
        base_url=config.base_url,
        api_key=config.api_key,
        use_responses_api=False,
        stream_usage=config.stream_usage,
        max_retries=config.max_retries,
        timeout=config.timeout_seconds,
        **kwargs,
    )
    if config.max_input_tokens is not None:
        model.profile = {**(model.profile or {}), "max_input_tokens": config.max_input_tokens}
    return model


class AgentContext(BaseModel):
    """Native model and semantic access shared by one Agent graph and its subagents.

    get_model() selects the product default; get_model("fast") selects models.fast.
    Clients are created lazily and reused, including concurrent sync tool calls.
    An optional model overrides only the default alias (useful for SDKs and tests).
    Dependencies are private: schema/trace serialization exposes no clients or keys.
    The semantic client is borrowed from the SDK handle or REST host that owns it.
    """

    _runtime: PreparedRuntime = PrivateAttr()
    _session: SessionPaths = PrivateAttr()
    _models: dict[str, BaseChatModel] = PrivateAttr(default_factory=dict)
    _lock: AbstractContextManager = PrivateAttr(default_factory=Lock)
    _semantic_client: SemanticServiceClient | None = PrivateAttr(default=None)
    _plugin_states: dict[str, dict[str, Any]] = PrivateAttr(default_factory=dict)
    _plugin_state_ids: frozenset[str] = PrivateAttr()
    _plugin_hitl: dict[str, HITLConfig] = PrivateAttr(default_factory=dict)

    def __init__(
        self,
        runtime: PreparedRuntime,
        *,
        model: BaseChatModel | None = None,
        semantic_client: SemanticServiceClient | None = None,
        session: SessionPaths | None = None,
    ):
        """Retain startup model settings and an optional externally owned semantic client."""
        super().__init__()
        self._runtime = runtime
        selected = resolve_plugins(runtime.settings.plugins, runtime.extensions.plugin_roots)
        self._plugin_state_ids = frozenset(
            spec.id
            for _, spec in selected
            if spec.state is not None and not runtime.settings.dataagent.entry
        )
        self._plugin_hitl = {
            spec.id: spec.hitl if "hitl" in spec.model_fields_set else HITLConfig(enabled=False)
            for _, spec in selected
        }
        self._session = session or runtime.paths.for_session("sdk")
        self._semantic_client = semantic_client
        if model is not None:
            self._models[runtime.settings.dataagent.model] = model

    @property
    def home(self) -> Path:
        """Prepared Home for plugin-managed shared, non-session resources."""
        return self._runtime.paths.home

    @property
    def session(self) -> SessionPaths:
        """Return the immutable session paths bound to this Agent handle."""
        return self._session

    def for_session(self, session: SessionPaths) -> "AgentContext":
        """Select session paths while sharing model clients, their lock and services."""
        context = self.model_copy()
        context._session = session
        if session.root.resolve() != self._session.root.resolve():
            context._plugin_states = {}
        return context

    @property
    def semantic_client(self) -> SemanticServiceClient | None:
        """Return the shared semantic client without exposing it in schemas or state."""
        return self._semantic_client

    @property
    def redaction_secrets(self) -> tuple[str, ...]:
        """Include credentials from an explicitly supplied client in host diagnostics."""
        semantic = (
            self._semantic_client.redaction_secrets if self._semantic_client is not None else ()
        )
        return (*self._runtime.redaction_secrets, *semantic)

    def get_plugin_config(self, plugin_id: str) -> dict:
        """Return isolated effective parameters for an enabled plugin."""
        if plugin_id not in self._runtime.settings.plugins.enabled:
            raise ValueError(f"Plugin {plugin_id!r} is not enabled")
        return deepcopy(self._runtime.settings.plugins.config.get(plugin_id, {}))

    def get_plugin_hitl_config(self, plugin_id: str) -> HITLConfig:
        """Return an isolated snapshot of the selected plugin's HITL declaration."""
        if plugin_id not in self._plugin_hitl:
            raise ValueError(f"Plugin {plugin_id!r} is not enabled")
        return self._plugin_hitl[plugin_id].model_copy(deep=True)

    @property
    def hitl_enabled(self) -> bool:
        return any(hitl.enabled for hitl in self._plugin_hitl.values())

    def can_resume_hitl_policy(self, policy_id: str, *, version: object, at: object) -> bool:
        """Check a pending policy against the default root Agent's plugin snapshot."""
        if not self.hitl_enabled:
            return False
        namespace, _, local_id = policy_id.partition("/")
        hitl = self._plugin_hitl.get(namespace)
        if hitl is None or not hitl.enabled:
            return False
        return any(
            spec.id == local_id and spec.matches_resume(version=version, at=at)
            for spec in hitl.policies
        )

    def can_resume_hitl_plan(self, question: dict) -> bool:
        """Check only the policies saved for replay, regardless of current priorities."""
        # Interrupts created before plan references only identify the current policy.
        plan = question.get("policy_plan", [question])
        if not isinstance(plan, list) or not plan:
            return False
        return all(
            isinstance(entry, dict)
            and isinstance(policy_id := entry.get("policy_id"), str)
            and self.can_resume_hitl_policy(
                policy_id, version=entry.get("policy_version"), at=entry.get("at")
            )
            for entry in plan
        )

    def get_plugin_state(self, plugin_id: str) -> dict[str, Any]:
        """Return private, in-memory state owned by this Agent context, never checkpointed.

        Plugins synchronize their own async operations. The host lock only protects
        initial creation, and is released before any plugin work or model calls.
        """
        if plugin_id not in self._runtime.settings.plugins.enabled:
            raise ValueError(f"Plugin {plugin_id!r} is not enabled")
        with self._lock:
            return self._plugin_states.setdefault(plugin_id, {})

    def get_model(self, name: str | None = None) -> BaseChatModel:
        """Return the configured, unbound model without changing Agent model selection."""
        alias = self._runtime.settings.dataagent.model if name is None else name
        with self._lock:
            if alias not in self._models:
                self._models[alias] = build_model(self._runtime, alias)
            return self._models.get(alias)
