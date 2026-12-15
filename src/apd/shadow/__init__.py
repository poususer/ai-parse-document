"""Wave 3 W31 shadow evaluation, TEDS/IoU layout scoring, and paired bootstrap CI."""

from apd.shadow.bootstrap import compute_company_clustered_paired_ci
from apd.shadow.layout import compute_bbox_iou, score_layout_metrics
from apd.shadow.sampling import (
    assert_non_sensitive_shadow_sources,
    build_shadow_sample_audit_summary,
    compute_batch_hash_bucket,
    sample_shadow_batch,
)
from apd.shadow.service import (
    LocalShadowEvalService,
    ShadowSampleOutcome,
    aggregate_shadow_results,
)
from apd.shadow.teds import (
    align_page_tables,
    compute_hard_case_cer_wer,
    compute_table_teds_pair,
    compute_tree_edit_distance,
    extract_table_cell_map,
    levenshtein_distance,
    make_metric_value,
    normalize_eval_text,
    not_applicable_metric,
    parse_canonical_table_tree,
    score_tables_teds,
)

__all__ = [
    "LocalShadowEvalService",
    "ShadowSampleOutcome",
    "aggregate_shadow_results",
    "align_page_tables",
    "assert_non_sensitive_shadow_sources",
    "build_shadow_sample_audit_summary",
    "compute_batch_hash_bucket",
    "compute_bbox_iou",
    "compute_company_clustered_paired_ci",
    "compute_hard_case_cer_wer",
    "compute_table_teds_pair",
    "compute_tree_edit_distance",
    "extract_table_cell_map",
    "levenshtein_distance",
    "make_metric_value",
    "normalize_eval_text",
    "not_applicable_metric",
    "parse_canonical_table_tree",
    "sample_shadow_batch",
    "score_layout_metrics",
    "score_tables_teds",
]
