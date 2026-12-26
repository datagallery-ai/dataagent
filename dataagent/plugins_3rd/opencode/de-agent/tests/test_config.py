"""Shared de-agent defaults must match with or without a packaged configuration."""

import os
from pathlib import Path
from unittest.mock import patch

from servers.common.config import load_config


def test_shared_defaults(tmp_path):
    with patch.dict(os.environ, {}, clear=True):
        for root in (Path(__file__).resolve().parents[1], tmp_path):
            cfg = load_config(root)
            assert cfg.ir_enabled and cfg.ir_hitl_enabled
            assert not cfg.history_sql_enabled
            assert cfg.hitl.enabled and cfg.hitl.ir_question.enabled
            assert not cfg.hitl.caliber_review.enabled
            assert cfg.hitl.final_confirmation.enabled
            assert not cfg.auto_resolve
            assert cfg.semantic.timeout == cfg.semantic.recall_timeout == 30
            assert cfg.dataops_enabled and not cfg.dataops_mock
            assert cfg.dataops_drop_before_create
            assert cfg.dataops_request_timeout == 300
            assert cfg.dataops_timeout_s == 3600
            assert cfg.dataops_poll_interval_ms == 30000
            assert cfg.sql_dataops_validation_enabled


def test_explicit_overrides_take_priority(tmp_path):
    (tmp_path / "config.json").write_text(
        '{"hitl":{"caliber_review":{"enabled":true}},"history_sql":{"enabled":false}}',
        encoding="utf-8",
    )
    overrides = {
        "DE_AGENT_IR_ENABLED": "false",
        "DE_AGENT_HITL_ENABLED": "false",
        "DE_AGENT_HITL_FINAL_CONFIRMATION_ENABLED": "false",
        "DE_AGENT_HISTORY_SQL_ENABLED": "true",
        "DATAOPS_ENABLED": "false",
    }
    with patch.dict(os.environ, overrides, clear=True):
        cfg = load_config(tmp_path)
        assert cfg.history_sql_enabled and cfg.hitl.caliber_review.enabled
        assert not cfg.ir_enabled and not cfg.dataops_enabled
        assert not cfg.hitl.enabled and not cfg.hitl.final_confirmation.enabled
