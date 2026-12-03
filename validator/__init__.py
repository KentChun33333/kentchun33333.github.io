"""Model performance validation package for comparing extraction outputs against ground-truth labels."""

from validator.evaluate import (
    EvaluationOutput,
    compute_performance_table,
    evaluate_run,
    format_summary,
    load_labels,
    load_predictions,
)
from validator.llm_judge import (
    LLMFileJudge,
    LLMJudgeDecision,
    parse_llm_judge_response,
    run_llm_judging_by_file,
)
from validator.normalize import (
    canonicalize_doc_type_and_key,
    is_unscoreable_remark,
    normalize_date,
    normalize_file_name,
    normalize_metric_key,
    normalize_text,
    normalize_value,
    parse_numeric,
    split_file_and_sheet,
    value_in_notes,
    values_match,
)

__all__ = [
    "EvaluationOutput",
    "LLMFileJudge",
    "LLMJudgeDecision",
    "canonicalize_doc_type_and_key",
    "compute_performance_table",
    "evaluate_run",
    "format_summary",
    "load_labels",
    "load_predictions",
    "normalize_date",
    "normalize_file_name",
    "normalize_metric_key",
    "normalize_text",
    "normalize_value",
    "parse_llm_judge_response",
    "parse_numeric",
    "run_llm_judging_by_file",
    "split_file_and_sheet",
    "value_in_notes",
    "values_match",
]
