"""Pure-function building blocks for the HITL auto resolver.

The hook layer keeps the model call, budgeting and denial wiring in
``hitl_auto_resolver``; this package holds the host-independent pieces: golden
SQL traits, per-action prompts, programmatic replies and the vet chain.
"""

from .classification import classify_question, is_column_enumeration_ask
from .golden_traits import (
    count_key_and_feature_columns,
    count_output_columns,
    extract_list_prefix_n,
    extract_output_select_aliases,
    extract_output_select_block,
    extract_seq_agg_mode,
    extract_seq_delimiter,
    infer_traits,
)
from .multipart import ensure_subask_coverage, missing_subasks, split_subasks
from .programmatic import (
    expected_columns,
    format_expected_columns_clause,
    programmatic_answer,
)
from .prompts import action_directive, build_prompt
from .tables import (
    read_confirmed,
    read_rejected,
    record_confirmed,
    record_rejected,
    rejected_reflow_hint,
)
from .vets import vet, vet_chain

__all__ = [
    "action_directive",
    "build_prompt",
    "classify_question",
    "count_key_and_feature_columns",
    "count_output_columns",
    "ensure_subask_coverage",
    "expected_columns",
    "extract_list_prefix_n",
    "extract_output_select_aliases",
    "extract_output_select_block",
    "extract_seq_agg_mode",
    "extract_seq_delimiter",
    "format_expected_columns_clause",
    "infer_traits",
    "is_column_enumeration_ask",
    "missing_subasks",
    "programmatic_answer",
    "read_confirmed",
    "read_rejected",
    "record_confirmed",
    "record_rejected",
    "rejected_reflow_hint",
    "split_subasks",
    "vet",
    "vet_chain",
]
