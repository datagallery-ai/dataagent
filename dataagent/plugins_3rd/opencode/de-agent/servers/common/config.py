"""Plugin configuration loading with environment overrides.

The plugin keeps non-sensitive defaults in ``config.json`` at the plugin root.
Secrets and machine-specific values are supplied through environment variables
so they never land in git.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def plugin_root() -> Path:
    """Return the plugin root, honouring the CodeAgent runtime variable."""
    configured = os.environ.get("CODEAGENT3_PLUGIN_ROOT")
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(__file__).resolve().parents[2]


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


_UNRESOLVED = re.compile(r"^\$\{[^}]+\}$")


def _env(name: str) -> str | None:
    """Read an env var, treating an unexpanded ``${VAR}`` as unset.

    CodeAgent copies ``${VAR}`` literally into an MCP server's environment when
    the variable is not defined.  Without this guard the literal would override
    the ``config.json`` default and every metadata request would fail.
    """
    value = os.environ.get(name)
    if value in (None, ""):
        return None
    return None if _UNRESOLVED.match(value.strip()) else value


def _env_bool(name: str, default: bool) -> bool:
    return _as_bool(_env(name), default)


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _home_dir() -> Path:
    """Best-effort home directory, tolerant of stripped Windows environments."""
    for name in ("HOME", "USERPROFILE"):
        value = os.environ.get(name)
        if value:
            path = Path(value)
            # On Windows, git-bash may expose HOME as ``/c/Users/...``, which
            # is not an absolute Windows path; fall through to USERPROFILE.
            if path.is_absolute():
                return path
    try:
        return Path.home()
    except RuntimeError:
        return Path.cwd()


def default_history_sql_corpus() -> Path:
    """Shared, user-writable corpus location (not inside the installed plugin)."""
    return (_home_dir() / ".cac" / "de-agent" / "history_sql").resolve()


def _path_or_none(value: Any, root: Path | None = None) -> Path | None:
    text = str(value or "").strip()
    if not text:
        return None
    path = Path(text).expanduser()
    if root is not None and not path.is_absolute():
        path = root / path
    return path


@dataclass(frozen=True)
class SemanticConfig:
    base_url: str
    username: str | None
    password: str | None
    timeout: float
    recall_timeout: float
    verify_tls: bool

    @property
    def auth(self) -> tuple[str, str] | None:
        if self.username is not None and self.password is not None:
            return (self.username, self.password)
        return None


DEFAULT_QUALITY_CHECKS = ("null_rate", "single_value_ratio", "outlier_ratio", "row_count")
DEFAULT_CORRECTNESS_CHECKS = ("pk_duplicate_rate", "negative_count")
DEFAULT_EXCLUDE_FIELDS = (
    "pt_d",
    "pt",
    "pt_h",
    "create_time",
    "update_time",
    "modify_time",
    "id",
    "uuid",
    "udid",
    "guid",
    "row_key",
)
DEFAULT_RATIO_FIELD_PATTERNS = ("ratio",)
DEFAULT_COUNT_FIELD_PATTERNS = ("cnt", "count", "_num", "times", "_times")
DEFAULT_NEGATIVE_EXCLUDE_PATTERNS = ("diff", "delta", "change", "chg")


@dataclass(frozen=True)
class DataOpsQualityConfig:
    """Quality-check settings, mirroring ``.plugin.yaml``'s ``quality_check``."""

    enabled: bool = True
    checks: tuple[str, ...] = DEFAULT_QUALITY_CHECKS
    correctness_checks: tuple[str, ...] = DEFAULT_CORRECTNESS_CHECKS
    sample_size: int = 10000
    partition_col: str = "pt_d"
    thresholds: dict[str, float] = field(default_factory=dict)
    exclude_fields: tuple[str, ...] = DEFAULT_EXCLUDE_FIELDS
    ratio_fields: frozenset[str] = frozenset()
    ratio_field_patterns: tuple[str, ...] = DEFAULT_RATIO_FIELD_PATTERNS
    primary_key_columns: tuple[str, ...] = ()
    count_fields: frozenset[str] = frozenset()
    count_field_patterns: tuple[str, ...] = DEFAULT_COUNT_FIELD_PATTERNS
    negative_exclude_patterns: tuple[str, ...] = DEFAULT_NEGATIVE_EXCLUDE_PATTERNS
    common_sense_sample_size: int = 20
    reconcile_sample_size: int = 3
    relative_tolerance: float = 1e-6
    absolute_tolerance: float = 1e-9
    self_correct_enabled: bool = True
    self_correct_max_rounds: int = 3


@dataclass(frozen=True)
class CaliberReviewConfig:
    """``CaliberReview``: one business review before SQL generation."""

    enabled: bool = False
    max_fires: int = 1


@dataclass(frozen=True)
class IrQuestionConfig:
    """``IRQuestionGuard``: gate NL2SQL / repair on unresolved caliber."""

    enabled: bool = True
    budget: int = 8
    max_fires: int = 2
    max_same_fingerprint_asks: int = 2
    max_same_field_asks: int = 2
    blocking_fields: tuple[str, ...] = (
        "identity",
        "sources",
        "time_context",
        "output_features",
    )
    consumer_tools: tuple[str, ...] = ("nl2sql", "check-and-repair-sql")
    queue_max_items: int = 2
    max_unapplied_answer_asks: int = 2
    failure_policy: str = "best_effort"


@dataclass(frozen=True)
class FinalConfirmationConfig:
    """``HumanFeedbackGuard``: confirm the finished result before stopping."""

    enabled: bool = True
    conditions: tuple[str, ...] = ()


@dataclass(frozen=True)
class HitlConfig:
    """HITL gates, grouped by the guard that owns each parameter."""

    enabled: bool = True
    budget: int = 4
    golden_index_path: str = ""
    caliber_review: CaliberReviewConfig = field(default_factory=CaliberReviewConfig)
    ir_question: IrQuestionConfig = field(default_factory=IrQuestionConfig)
    final_confirmation: FinalConfirmationConfig = field(default_factory=FinalConfirmationConfig)


@dataclass(frozen=True)
class PluginConfig:
    root: Path
    semantic: SemanticConfig
    allowed_databases: tuple[str, ...]
    workspace: Path | None
    word_roots_csv: Path | None
    ir_policy: dict
    delivery_policy: dict
    ir_enabled: bool
    ir_require_fields: bool
    ir_hitl_enabled: bool
    dataops_enabled: bool
    dataops_mock: bool
    dataops_environment: str
    dataops_base_url: str | None
    dataops_integration_url: str | None
    dataops_authorization: str | None
    dataops_exec_user: str | None
    dataops_request_timeout: float
    dataops_temp_schema: str
    dataops_trial_row_limit: int
    dataops_partition_col: str
    dataops_partition_offset_days: int
    dataops_drop_before_create: bool
    dataops_disable_temp_cleanup: bool
    dataops_max_attempts: int
    dataops_timeout_s: float
    dataops_poll_interval_ms: int
    dataops_table_suffix: str
    dataops_quality_sample_size: int
    dataops_quality_checks: tuple[str, ...]
    dataops_quality_correctness_checks: tuple[str, ...]
    dataops_quality_primary_key_columns: tuple[str, ...]
    dataops_quality_count_fields: frozenset[str]
    dataops_common_sense_sample_size: int
    dataops_reconcile_sample_size: int
    dataops_trial_quality: DataOpsQualityConfig
    dataops_validate_quality: DataOpsQualityConfig
    history_sql_enabled: bool
    history_sql_corpus: Path
    history_sql_max_files: int
    history_sql_max_reference_chars: int
    history_sql_page_size: int
    sql_repair_max_rounds: int
    sql_repair_attempts: int
    sql_max_model_calls: int
    sql_timeout_seconds: int
    sql_disabled_rules: tuple[str, ...]
    sql_enable_thinking: bool
    sql_dataops_validation_enabled: bool
    quality_gate_required: bool
    delivery_require_dataops: bool
    read_scope_enabled: bool
    read_scope_strict: bool
    non_interactive: bool
    auto_resolve: bool
    auto_resolve_timeout_seconds: float
    auto_resolve_model: str
    auto_resolve_max_reply_chars: int
    auto_resolve_cache: bool
    auto_resolve_cache_ttl_seconds: int
    auto_resolve_cache_path: Path | None
    hitl: HitlConfig


def load_config(root: Path | None = None) -> PluginConfig:
    """Load ``config.json`` and apply environment overrides."""
    plugin_root_path = (root or plugin_root()).resolve()
    raw = _read_json(plugin_root_path / "config.json")

    semantic_raw = raw.get("semantic") if isinstance(raw.get("semantic"), dict) else {}
    base_url = _env("SEMANTIC_BASE_URL") or str(semantic_raw.get("base_url") or "").strip()
    semantic = SemanticConfig(
        base_url=base_url,
        username=_env("SEMANTIC_USERNAME")
        or str(semantic_raw.get("username") or "").strip()
        or None,
        password=_env("SEMANTIC_PASSWORD")
        or str(semantic_raw.get("password") or "").strip()
        or None,
        timeout=_as_float(_env("SEMANTIC_TIMEOUT"), _as_float(semantic_raw.get("timeout"), 30.0)),
        recall_timeout=_as_float(
            _env("DE_AGENT_RECALL_TIMEOUT"),
            _as_float(semantic_raw.get("recall_timeout"), 30.0),
        ),
        verify_tls=_env_bool(
            "SEMANTIC_VERIFY_TLS", _as_bool(semantic_raw.get("verify_tls"), False)
        ),
    )

    allowed_raw = _env("DE_AGENT_ALLOWED_DATABASES")
    if allowed_raw is not None:
        allowed = tuple(part.strip() for part in allowed_raw.split(",") if part.strip())
    else:
        allowed = tuple(
            str(item).strip() for item in (raw.get("allowed_databases") or []) if str(item).strip()
        )

    word_roots_raw = raw.get("word_roots") if isinstance(raw.get("word_roots"), dict) else {}
    data_task_ir_raw = raw.get("data_task_ir") if isinstance(raw.get("data_task_ir"), dict) else {}
    dataops_raw = raw.get("dataops") if isinstance(raw.get("dataops"), dict) else {}
    quality_raw = raw.get("quality_gate") if isinstance(raw.get("quality_gate"), dict) else {}
    delivery_raw = raw.get("delivery") if isinstance(raw.get("delivery"), dict) else {}
    read_scope_raw = raw.get("read_scope") if isinstance(raw.get("read_scope"), dict) else {}
    interaction_raw = raw.get("interaction") if isinstance(raw.get("interaction"), dict) else {}
    hitl_raw = raw.get("hitl") if isinstance(raw.get("hitl"), dict) else {}
    if isinstance(interaction_raw.get("hitl"), dict):
        hitl_raw = {**hitl_raw, **interaction_raw["hitl"]}

    history_raw = raw.get("history_sql") if isinstance(raw.get("history_sql"), dict) else {}
    sql_checkers_raw = raw.get("sql_checkers") if isinstance(raw.get("sql_checkers"), dict) else {}
    history_corpus = (
        _path_or_none(
            _env("DE_AGENT_HISTORY_SQL_CORPUS") or history_raw.get("corpus_path"),
            plugin_root_path,
        )
        or default_history_sql_corpus()
    )

    def _str_tuple(value: Any, default: tuple[str, ...] = ()) -> tuple[str, ...]:
        items = value if isinstance(value, (list, tuple)) else ([] if value is None else [value])
        cleaned = tuple(str(item).strip() for item in items if str(item).strip())
        return cleaned or default

    def _quality_config(section: dict[str, Any]) -> DataOpsQualityConfig:
        raw_quality = (
            section.get("quality_check") if isinstance(section.get("quality_check"), dict) else {}
        )
        checks = _str_tuple(raw_quality.get("checks"), DEFAULT_QUALITY_CHECKS)
        correctness = _str_tuple(raw_quality.get("correctness_checks"), DEFAULT_CORRECTNESS_CHECKS)
        thresholds: dict[str, float] = {}
        raw_thresholds = raw_quality.get("thresholds")
        if isinstance(raw_thresholds, dict):
            for key, value in raw_thresholds.items():
                try:
                    thresholds[str(key)] = float(value)
                except (TypeError, ValueError):
                    continue
        return DataOpsQualityConfig(
            enabled=_as_bool(raw_quality.get("enabled"), True),
            checks=checks,
            correctness_checks=correctness,
            sample_size=_as_int(raw_quality.get("sample_size"), 10000),
            partition_col=str(
                raw_quality.get("partition_col") or dataops_raw.get("partition_col") or "pt_d"
            ).strip(),
            thresholds=thresholds,
            exclude_fields=_str_tuple(raw_quality.get("exclude_fields"), DEFAULT_EXCLUDE_FIELDS),
            ratio_fields=frozenset(_str_tuple(raw_quality.get("ratio_fields"))),
            ratio_field_patterns=_str_tuple(
                raw_quality.get("ratio_field_patterns"), DEFAULT_RATIO_FIELD_PATTERNS
            ),
            primary_key_columns=_str_tuple(raw_quality.get("primary_key_columns")),
            count_fields=frozenset(_str_tuple(raw_quality.get("count_fields"))),
            count_field_patterns=_str_tuple(
                raw_quality.get("count_field_patterns"), DEFAULT_COUNT_FIELD_PATTERNS
            ),
            negative_exclude_patterns=_str_tuple(
                raw_quality.get("negative_exclude_patterns"),
                DEFAULT_NEGATIVE_EXCLUDE_PATTERNS,
            ),
            common_sense_sample_size=_as_int(raw_quality.get("common_sense_sample_size"), 20),
            reconcile_sample_size=_as_int(raw_quality.get("reconcile_sample_size"), 3),
            relative_tolerance=_as_float(raw_quality.get("relative_tolerance"), 1e-6),
            absolute_tolerance=_as_float(raw_quality.get("absolute_tolerance"), 1e-9),
            self_correct_enabled=_as_bool(raw_quality.get("self_correct_enabled"), True),
            self_correct_max_rounds=_as_int(raw_quality.get("self_correct_max_rounds"), 3),
        )

    trial_raw = raw.get("trial_compute_table")
    validate_raw = raw.get("dataops_validate_data")
    trial_quality = _quality_config(trial_raw if isinstance(trial_raw, dict) else {})
    validate_quality = _quality_config(validate_raw if isinstance(validate_raw, dict) else {})
    # Flat fields remain for backward compatibility; the validate section is
    # the canonical default.
    quality_checks = validate_quality.checks
    correctness_checks = validate_quality.correctness_checks
    primary_key_columns = validate_quality.primary_key_columns
    count_fields = validate_quality.count_fields

    def _hitl_section(name: str) -> dict[str, Any]:
        value = hitl_raw.get(name)
        return value if isinstance(value, dict) else {}

    caliber_raw = _hitl_section("caliber_review")
    ir_raw = _hitl_section("ir_question")
    final_raw = _hitl_section("final_confirmation")

    hitl = HitlConfig(
        enabled=_env_bool("DE_AGENT_HITL_ENABLED", _as_bool(hitl_raw.get("enabled"), True)),
        budget=_as_int(_env("DE_AGENT_HITL_BUDGET") or hitl_raw.get("budget"), 4),
        golden_index_path=_env("DE_AGENT_HITL_GOLDEN_INDEX")
        or str(hitl_raw.get("golden_index_path") or "").strip(),
        caliber_review=CaliberReviewConfig(
            enabled=_as_bool(
                caliber_raw.get("enabled", hitl_raw.get("caliber_review_enabled")), False
            ),
            max_fires=_as_int(
                caliber_raw.get("max_fires", hitl_raw.get("caliber_review_max_fires")), 1
            ),
        ),
        ir_question=IrQuestionConfig(
            enabled=_as_bool(ir_raw.get("enabled", hitl_raw.get("ir_question_enabled")), True),
            budget=_as_int(ir_raw.get("budget", hitl_raw.get("ir_question_budget")), 8),
            max_fires=_as_int(ir_raw.get("max_fires", hitl_raw.get("ir_question_max_fires")), 2),
            max_same_fingerprint_asks=_as_int(
                ir_raw.get(
                    "max_same_fingerprint_asks",
                    hitl_raw.get("ir_max_same_fingerprint_asks"),
                ),
                2,
            ),
            max_same_field_asks=_as_int(
                ir_raw.get("max_same_field_asks", hitl_raw.get("ir_max_same_field_asks")),
                2,
            ),
            blocking_fields=_str_tuple(
                ir_raw.get("blocking_fields", hitl_raw.get("ir_blocking_fields")),
                ("identity", "sources", "time_context", "output_features"),
            ),
            consumer_tools=_str_tuple(
                ir_raw.get("consumer_tools", hitl_raw.get("ir_consumer_tools")),
                ("nl2sql", "check-and-repair-sql"),
            ),
            queue_max_items=_as_int(
                ir_raw.get("queue_max_items", hitl_raw.get("ir_queue_max_items")), 2
            ),
            max_unapplied_answer_asks=_as_int(
                ir_raw.get(
                    "max_unapplied_answer_asks",
                    hitl_raw.get("ir_max_unapplied_answer_asks"),
                ),
                2,
            ),
            failure_policy=str(
                ir_raw.get("failure_policy", hitl_raw.get("ir_failure_policy")) or "best_effort"
            ).strip(),
        ),
        final_confirmation=FinalConfirmationConfig(
            enabled=_env_bool(
                "DE_AGENT_HITL_FINAL_CONFIRMATION_ENABLED",
                _as_bool(
                    final_raw.get("enabled", hitl_raw.get("final_confirmation_enabled")), True
                ),
            ),
            conditions=_str_tuple(
                final_raw.get("conditions", hitl_raw.get("final_confirmation_conditions"))
            ),
        ),
    )

    return PluginConfig(
        root=plugin_root_path,
        semantic=semantic,
        allowed_databases=allowed,
        workspace=_path_or_none(_env("DE_AGENT_WORKSPACE") or raw.get("workspace")),
        word_roots_csv=_path_or_none(
            _env("DE_AGENT_WORD_ROOTS_CSV") or word_roots_raw.get("csv_path"),
            plugin_root_path,
        ),
        ir_policy=dict(data_task_ir_raw),
        delivery_policy=dict(delivery_raw),
        ir_enabled=_env_bool(
            "DE_AGENT_IR_ENABLED", _as_bool(data_task_ir_raw.get("enabled"), True)
        ),
        ir_require_fields=_env_bool(
            "DE_AGENT_IR_REQUIRE_FIELDS",
            _as_bool(data_task_ir_raw.get("require_fields"), False),
        ),
        ir_hitl_enabled=_env_bool(
            "DE_AGENT_IR_HITL_ENABLED",
            _as_bool(data_task_ir_raw.get("enable_hitl"), True),
        ),
        dataops_enabled=_env_bool("DATAOPS_ENABLED", _as_bool(dataops_raw.get("enabled"), True)),
        dataops_mock=_env_bool("DATAOPS_MOCK", _as_bool(dataops_raw.get("mock"), False)),
        dataops_environment=str(
            _env("DATAOPS_ENV") or dataops_raw.get("environment") or "prod"
        ).strip(),
        dataops_base_url=_env("DATAOPS_MCP_URL")
        or str(dataops_raw.get("base_url") or "").strip()
        or None,
        dataops_integration_url=_env("DATAOPS_INTEGRATION_URL")
        or str(dataops_raw.get("integration_url") or "").strip()
        or None,
        dataops_authorization=_env("DATAOPS_AUTHORIZATION")
        or str(dataops_raw.get("authorization") or "").strip()
        or None,
        dataops_exec_user=_env("DATAOPS_EXEC_USER")
        or str(dataops_raw.get("exec_user") or "").strip()
        or None,
        dataops_request_timeout=_as_float(
            _env("DATAOPS_MCP_TIMEOUT"),
            _as_float(dataops_raw.get("request_timeout_seconds"), 300.0),
        ),
        dataops_temp_schema=str(
            _env("DATAOPS_TEMP_SCHEMA") or dataops_raw.get("temp_schema") or "adhoctemp"
        ).strip(),
        dataops_trial_row_limit=_as_int(
            _env("DATAOPS_TRIAL_ROW_LIMIT"),
            _as_int(dataops_raw.get("trial_row_limit"), 10000),
        ),
        dataops_partition_col=str(
            _env("DATAOPS_PARTITION_COL") or dataops_raw.get("partition_col") or "pt_d"
        ).strip(),
        dataops_partition_offset_days=_as_int(
            _env("DATAOPS_PARTITION_OFFSET_DAYS"),
            _as_int(dataops_raw.get("partition_offset_days"), 7),
        ),
        dataops_drop_before_create=_env_bool(
            "DATAOPS_DROP_BEFORE_CREATE",
            _as_bool(dataops_raw.get("drop_before_create"), True),
        ),
        dataops_disable_temp_cleanup=_env_bool(
            "DATAOPS_DISABLE_TEMP_CLEANUP",
            _as_bool(dataops_raw.get("disable_temp_cleanup"), False),
        ),
        dataops_max_attempts=_as_int(
            _env("DATAOPS_MAX_ATTEMPTS"),
            _as_int(dataops_raw.get("max_attempts"), 5),
        ),
        dataops_timeout_s=_as_float(
            _env("DATAOPS_TIMEOUT_S"), _as_float(dataops_raw.get("timeout_s"), 3600.0)
        ),
        dataops_poll_interval_ms=_as_int(
            _env("DATAOPS_POLL_INTERVAL_MS"),
            _as_int(dataops_raw.get("poll_interval_ms"), 30000),
        ),
        dataops_table_suffix=str(dataops_raw.get("table_suffix") or "").strip(),
        dataops_quality_sample_size=validate_quality.sample_size,
        dataops_quality_checks=quality_checks,
        dataops_quality_correctness_checks=correctness_checks,
        dataops_quality_primary_key_columns=primary_key_columns,
        dataops_quality_count_fields=count_fields,
        dataops_common_sense_sample_size=validate_quality.common_sense_sample_size,
        dataops_reconcile_sample_size=validate_quality.reconcile_sample_size,
        dataops_trial_quality=trial_quality,
        dataops_validate_quality=validate_quality,
        history_sql_enabled=_env_bool(
            "DE_AGENT_HISTORY_SQL_ENABLED",
            _as_bool(history_raw.get("enabled"), False),
        ),
        history_sql_corpus=history_corpus,
        history_sql_max_files=_as_int(
            _env("DE_AGENT_HISTORY_SQL_MAX_FILES"),
            _as_int(history_raw.get("max_files"), 5),
        ),
        history_sql_max_reference_chars=_as_int(
            _env("DE_AGENT_HISTORY_SQL_MAX_REFERENCE_CHARS"),
            _as_int(history_raw.get("max_reference_chars"), 2000),
        ),
        history_sql_page_size=_as_int(
            _env("DE_AGENT_HISTORY_SQL_PAGE_SIZE"),
            _as_int(history_raw.get("page_size"), 200),
        ),
        sql_repair_max_rounds=_as_int(
            _env("DE_AGENT_SQL_REPAIR_MAX_ROUNDS"),
            _as_int(sql_checkers_raw.get("repair_max_rounds"), 6),
        ),
        sql_repair_attempts=_as_int(sql_checkers_raw.get("repair_attempts"), 2),
        sql_max_model_calls=_as_int(sql_checkers_raw.get("max_model_calls"), 6),
        sql_timeout_seconds=_as_int(sql_checkers_raw.get("timeout_seconds"), 600),
        sql_disabled_rules=tuple(
            str(item).strip()
            for item in (sql_checkers_raw.get("disabled_rules") or [])
            if str(item).strip()
        ),
        sql_enable_thinking=_as_bool(sql_checkers_raw.get("enable_thinking"), False),
        sql_dataops_validation_enabled=_env_bool(
            "DE_AGENT_SQL_DATAOPS_VALIDATION",
            _as_bool(sql_checkers_raw.get("dataops_validation_enabled"), True),
        ),
        quality_gate_required=_env_bool(
            "DE_AGENT_QUALITY_GATE_REQUIRED", _as_bool(quality_raw.get("required"), True)
        ),
        delivery_require_dataops=_env_bool(
            "DE_AGENT_DELIVERY_REQUIRE_DATAOPS",
            _as_bool(delivery_raw.get("require_dataops"), True),
        ),
        read_scope_enabled=_env_bool(
            "DE_AGENT_READ_SCOPE", _as_bool(read_scope_raw.get("enabled"), False)
        ),
        read_scope_strict=_env_bool(
            "DE_AGENT_READ_SCOPE_STRICT", _as_bool(read_scope_raw.get("strict"), False)
        ),
        non_interactive=_env_bool(
            "DE_AGENT_NON_INTERACTIVE",
            _as_bool(interaction_raw.get("non_interactive"), False),
        ),
        auto_resolve=_env_bool(
            "DE_AGENT_HITL_AUTO_RESOLVE",
            _as_bool(interaction_raw.get("auto_resolve"), False),
        ),
        auto_resolve_timeout_seconds=_as_float(
            _env("DE_AGENT_HITL_AUTO_RESOLVE_TIMEOUT"),
            _as_float(interaction_raw.get("auto_resolve_timeout_seconds"), 90.0),
        ),
        auto_resolve_model=_env("DE_AGENT_HITL_AUTO_RESOLVE_MODEL")
        or str(interaction_raw.get("auto_resolve_model") or "").strip(),
        auto_resolve_max_reply_chars=_as_int(
            _env("DE_AGENT_HITL_AUTO_RESOLVE_MAX_CHARS")
            or interaction_raw.get("auto_resolve_max_reply_chars"),
            2000,
        ),
        auto_resolve_cache=_env_bool(
            "DE_AGENT_HITL_AUTO_RESOLVE_CACHE",
            _as_bool(interaction_raw.get("auto_resolve_cache"), True),
        ),
        auto_resolve_cache_ttl_seconds=_as_int(
            _env("DE_AGENT_HITL_AUTO_RESOLVE_CACHE_TTL")
            or interaction_raw.get("auto_resolve_cache_ttl_seconds"),
            604800,
        ),
        auto_resolve_cache_path=_path_or_none(
            _env("DE_AGENT_HITL_AUTO_RESOLVE_CACHE_PATH")
            or interaction_raw.get("auto_resolve_cache_path"),
            plugin_root_path,
        ),
        hitl=hitl,
    )
