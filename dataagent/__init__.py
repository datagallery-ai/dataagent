"""Public SDK for preparing a runtime, creating an Agent and invoking it.

The client owns session graphs. The assembly package builds them. Bootstrap
uses config to prepare the runtime, and diagnostics handles errors and logging.
Hosts use dataagent.host and raw graph callers use dataagent.lowlevel.
Model tooling is loaded when its SDK names are first accessed.
"""

from dataagent.bootstrap import LaunchOptions, PreparedRuntime, prepare_runtime
from dataagent.bootstrap.config_files import ConfigurationLoadError
from dataagent.config.strict_yaml import read_yaml
from dataagent.diagnostics.render import safe_error

__version__ = "0.2.0"

# Public SDK: prepare a PreparedRuntime, create an Agent, call it. Host interfaces live in
# dataagent.host, raw graph assembly in dataagent.lowlevel.
__all__ = [
    "Agent",
    "ConfigurationLoadError",
    "DataAgentError",
    "LaunchOptions",
    "LoopDetectedError",
    "AgentContext",
    "HITLRecord",
    "HITLPolicyRecord",
    "HITLResumeRecord",
    "HITLAutoResolveRecord",
    "format_hitl_question",
    "AnswerRequest",
    "AnswerResult",
    "AnswerService",
    "ModelQuestion",
    "PolicyQuestion",
    "HITLContext",
    "HITLHandler",
    "HITLState",
    "InteractionRequest",
    "MCPConfig",
    "MCPInfrastructureError",
    "ResumeDecision",
    "TriggerDecision",
    "PreparedRuntime",
    "RecallError",
    "RecallOptions",
    "SemanticServiceClient",
    "SubagentServices",
    "build_sql_service",
    "check_engine_driver",
    "check_read_only_sql",
    "check_sql",
    "collect_model_stream",
    "create_agent",
    "load_mcp_tools",
    "prepare_runtime",
    "read_plugin_state",
    "read_yaml",
    "recall_database",
    "record_subagent_error",
    "reset_plugin_state",
    "safe_error",
    "update_plugin_state",
]

_LAZY = {
    "HITLRecord": ("dataagent.extensions.hitl_answers", "HITLRecord"),
    "HITLPolicyRecord": ("dataagent.extensions.hitl_answers", "HITLPolicyRecord"),
    "HITLResumeRecord": ("dataagent.extensions.hitl_answers", "HITLResumeRecord"),
    "HITLAutoResolveRecord": ("dataagent.extensions.hitl_answers", "HITLAutoResolveRecord"),
    "format_hitl_question": ("dataagent.extensions.hitl_answers", "format_hitl_question"),
    "AnswerRequest": ("dataagent.extensions.hitl_answers", "AnswerRequest"),
    "AnswerResult": ("dataagent.extensions.hitl_answers", "AnswerResult"),
    "AnswerService": ("dataagent.extensions.hitl_answers", "AnswerService"),
    "ModelQuestion": ("dataagent.extensions.hitl_answers", "ModelQuestion"),
    "PolicyQuestion": ("dataagent.extensions.hitl_answers", "PolicyQuestion"),
    "HITLContext": ("dataagent.extensions.hitl", "HITLContext"),
    "HITLHandler": ("dataagent.extensions.hitl", "HITLHandler"),
    "HITLState": ("dataagent.extensions.hitl", "HITLState"),
    "InteractionRequest": ("dataagent.extensions.hitl", "InteractionRequest"),
    "ResumeDecision": ("dataagent.extensions.hitl", "ResumeDecision"),
    "TriggerDecision": ("dataagent.extensions.hitl", "TriggerDecision"),
    "SemanticServiceClient": ("dataagent.semantic_client", "SemanticServiceClient"),
    "DataAgentError": ("dataagent.diagnostics.errors", "DataAgentError"),
    "LoopDetectedError": ("dataagent.extensions.loop_detection", "LoopDetectedError"),
    "create_agent": ("dataagent.client", "create_agent"),
    "Agent": ("dataagent.client", "Agent"),
    "AgentContext": ("dataagent.assembly.context", "AgentContext"),
    "MCPConfig": ("dataagent.data_gateway", "MCPConfig"),
    "MCPInfrastructureError": ("dataagent.data_gateway", "MCPInfrastructureError"),
    "RecallError": ("dataagent.db_explore", "RecallError"),
    "RecallOptions": ("dataagent.db_explore", "RecallOptions"),
    "SubagentServices": ("dataagent.extensions.subagents", "SubagentServices"),
    "build_sql_service": ("dataagent.data_gateway.sql_service", "build_sql_service"),
    "check_engine_driver": ("dataagent.data_gateway", "check_engine_driver"),
    "check_read_only_sql": ("dataagent.data_gateway.sql_security", "check_read_only_sql"),
    "check_sql": ("dataagent.data_gateway.sql_security", "check_sql"),
    "collect_model_stream": ("dataagent.model_stream", "collect_model_stream"),
    "find_run_record": ("dataagent.extensions.trace_records", "find_run_record"),
    "list_run_records": ("dataagent.extensions.trace_records", "list_run_records"),
    "load_mcp_tools": ("dataagent.extensions.mcp", "load_mcp_tools"),
    "read_plugin_state": ("dataagent.extensions.plugin_state", "read_plugin_state"),
    "recall_database": ("dataagent.db_explore", "recall_database"),
    "record_subagent_error": ("dataagent.extensions.tracing", "record_subagent_error"),
    "reset_plugin_state": ("dataagent.extensions.plugin_state", "reset_plugin_state"),
    "update_plugin_state": ("dataagent.extensions.plugin_state", "update_plugin_state"),
}


def __getattr__(name):
    if name in _LAZY:
        from importlib import import_module

        module, attribute = _LAZY[name]
        return getattr(import_module(module), attribute)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
