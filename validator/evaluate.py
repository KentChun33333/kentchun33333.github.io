"""Model Performance Evaluation Script (`validator/evaluate.py`).

Compares extraction predictions (`outputs/<run-folder>/combined_financial_plan.csv`)
against ground-truth labels (`outputs/demo-label.csv` or any user-supplied CSV
such as `label-sample-ylpv2.csv`), computing precision, recall, and accuracy at
the `metric_key` level plus an `OVERALL` aggregate row.

Two-Stage Matching Architecture
-------------------------------
Stage 1 — Deterministic Normalization & Structural Alignment (fast, reproducible):
  1. Drops blank label rows (`metric_value` empty) by default (`--keep-empty-labels`
     to disable).
  2. Splits Excel sheet-suffixed label filenames (e.g., `Portfolio.xlsx_assets` ->
     `portfolio.xlsx` + `sheet_hint="assets"`).
  3. Canonicalizes 16+ label `document_type` sub-categories -> 10 YLP v2 categories
     and punctuation/composite `metric_key` aliases (e.g., `Bank/ insurer name` ->
     `bank_or_insurer_name`, `(Rental Income, Amount/month)` -> `rental_income_monthly`,
     singular `Property` loans -> `liabilities`).
  4. Order-independent 1-to-1 matching within each `(file_name, canonical_key)` group
     so column-melted / unaligned label files (e.g., `15. MooMoo.webp`) match cleanly
     without Cartesian row explosion.
  5. Cross-column field projection for attributes stored as dedicated CSV columns in
     predictions:
       - `currency` -> prediction `currency` column
       - `account_name` / `investment_name` / `plan_name` / `loan_name` ->
         prediction `entity_or_ticker` column
       - `bank_or_insurer_name` / `bank_or_organisation` / `coverage` /
         `is_recurring_investment` / `interest_rate` / `projected_growth_rate` ->
         prediction `notes` column

Stage 2 — Optional File-by-File LLM Semantic Judge (`--use-llm`):
  - Runs ONLY on files that still have `missed` or `wrong_value` label rows after
    Stage 1, reusing `config.yaml` / `QwenClient` (local Qwen3.8 or coordinator).
  - Resolves cross-key / cross-document_type matches, abbreviations (`OA` <->
    `CPF Ordinary Account (OA)`), truncated strings, and label OCR typos.
  - Preserves original prediction `notes` and appends concise high-level mapping
    explanations (`<orig_notes> | [Mapping: ...]`).

Metric Definitions (per `metric_key` and `OVERALL`)
---------------------------------------------------
Each evaluated label row is classified into exactly one state:
  - `correct`     : matched prediction AND values match (Stage 1 or Stage 2 LLM)
  - `wrong_value` : matched prediction, BUT values differ
  - `missed`      : no matching prediction (`predicted_value = ""`)

Derived metrics:
  - `matched`   = `correct + wrong_value`
  - `recall`    = `correct / total_labels`
  - `precision` = `correct / (correct + wrong_value)`
                  (Default per spec: wrong-value extractions count against
                   precision, while missed rows affect recall/accuracy. Pass
                   `--precision-includes-missed` to include missed rows in the
                   precision denominator.)
  - `accuracy`  = `correct / total_labels` (per-key and `OVERALL`)

Extra predictions (rows in `combined_financial_plan.csv` not paired with any
label row) are excluded from metrics and exported to `extra_pred.csv`.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pandas as pd

# Allow running both `python -m validator.evaluate` and `python validator/evaluate.py`
_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from validator.llm_judge import LLMFileJudge, LLMFileJudgeFn, run_llm_judging_by_file
from validator.normalize import (
    canonicalize_doc_type_and_key,
    is_empty_value,
    is_unscoreable_remark,
    normalize_metric_key,
    normalize_text,
    normalize_value,
    split_file_and_sheet,
    value_in_notes,
    values_match,
)

DEFAULT_LABEL_FILE = Path("outputs/demo-label.csv")
PREDICTIONS_FILENAME = "combined_financial_plan.csv"

FILE_COL_ALIASES = ("file_name", "source_file", "filename", "file")
KEY_COL_ALIASES = ("metric_key", "key", "field", "metric")
GT_VALUE_COL_ALIASES = (
    "ground_truth_value",
    "metric_value",
    "ground_truth",
    "label_value",
    "expected_value",
    "target_value",
    "value_raw",
    "value",
)
PRED_VALUE_COL_ALIASES = ("predicted_value", "value_raw", "value", "value_numeric")
ENTITY_COL_ALIASES = ("entity_or_ticker", "entity", "ticker")
DOC_TYPE_COL_ALIASES = ("document_type", "doc_type", "category")
REMARK_COL_ALIASES = ("remarks in label file", "remarks", "remark")

_ENTITY_NAME_KEYS = {
    "account_name",
    "investment_name",
    "plan_name",
    "loan_name",
    "investment_income_name",
    "insurance_payout_name",
}
_NOTES_FALLBACK_KEYS = {
    "bank_or_insurer_name",
    "bank_or_organisation",
    "coverage",
    "is_recurring_investment",
    "projected_growth_rate",
    "interest_rate",
}


@dataclass
class EvaluationOutput:
    """In-memory and on-disk results produced by `evaluate_run`."""

    merge_pred: pd.DataFrame
    performance: pd.DataFrame
    extra_pred: pd.DataFrame
    output_dir: Path
    merge_pred_path: Path
    performance_path: Path
    extra_pred_path: Path
    skipped_blank_labels: int = 0
    skipped_unscoreable_labels: int = 0
    llm_used: bool = False
    llm_files_checked: int = 0


@dataclass
class _MatchRecord:
    pred_idx: Optional[int]
    is_match: bool
    status: str  # "correct" | "wrong_value" | "missed"
    match_source: str  # "rule_exact" | "rule_key_alias" | "rule_field_projection" | "llm_semantic" | "unmatched"
    predicted_value_override: Optional[str] = None
    mapping_note: str = ""


def _resolve_column(df: pd.DataFrame, aliases: Sequence[str], role: str, path: Path) -> str:
    lower_map = {str(col).strip().lower(): str(col) for col in df.columns}
    for alias in aliases:
        if alias.lower() in lower_map:
            return lower_map[alias.lower()]
    raise ValueError(
        f"Missing required {role} column in {path}. "
        f"Expected one of {list(aliases)}, found {list(df.columns)}."
    )


def _find_optional_column(df: pd.DataFrame, aliases: Sequence[str]) -> Optional[str]:
    lower_map = {str(col).strip().lower(): str(col) for col in df.columns}
    for alias in aliases:
        if alias.lower() in lower_map:
            return lower_map[alias.lower()]
    return None


def _clean_cell(val: object) -> str:
    if is_empty_value(val):
        return ""
    return str(val).strip()


def _append_mapping_note(orig_notes: str, mapping_note: str) -> str:
    """Preserve original prediction notes and append concise high-level mapping context."""
    orig = orig_notes.strip()
    m = mapping_note.strip()
    if not m:
        return orig
    tag = f"[Mapping: {m}]"
    if not orig:
        return tag
    if tag in orig:
        return orig
    return f"{orig} | {tag}"


def load_predictions(run_folder: Path | str) -> Tuple[pd.DataFrame, Path]:
    """Load `combined_financial_plan.csv` from `run_folder` (or a direct CSV path)."""
    target = Path(run_folder)
    pred_path = target if target.is_file() else target / PREDICTIONS_FILENAME
    if not pred_path.is_file():
        raise FileNotFoundError(
            f"Predictions CSV not found at {pred_path}. "
            f"Pass --run-folder pointing to a run directory containing {PREDICTIONS_FILENAME}."
        )
    df = pd.read_csv(pred_path, dtype=str, keep_default_na=False)
    return df, pred_path


def load_labels(label_file: Path | str) -> pd.DataFrame:
    """Load ground-truth label CSV."""
    path = Path(label_file)
    if not path.is_file():
        raise FileNotFoundError(f"Label CSV not found at {path}.")
    return pd.read_csv(path, dtype=str, keep_default_na=False)


def _sheet_matches(sheet_hint: str, section_or_sheet: str) -> bool:
    if not sheet_hint:
        return True
    sec = normalize_text(section_or_sheet)
    if not sec:
        return False
    return sheet_hint == sec or sheet_hint in sec or sec in sheet_hint


def _match_labels_and_predictions(
    labels_df: pd.DataFrame,
    preds_df: pd.DataFrame,
    *,
    label_file_col: str,
    label_key_col: str,
    label_val_col: str,
    label_dt_col: Optional[str],
    label_entity_col: Optional[str],
    pred_file_col: str,
    pred_key_col: str,
    pred_val_col: str,
    pred_dt_col: Optional[str],
    pred_entity_col: Optional[str],
    join_on: str = "file_metric",
    numeric_abs_tol: float = 0.01,
    numeric_rel_tol: float = 1e-4,
    fuzzy_threshold: Optional[float] = None,
    llm_judge_fn: Optional[LLMFileJudgeFn] = None,
) -> Tuple[pd.DataFrame, pd.DataFrame, int]:
    """Align ground-truth labels with predictions via Stage 1 rules + optional Stage 2 LLM.

    Returns `(merge_pred_df, extra_pred_df, llm_files_checked)`.
    """
    pred_cols = list(preds_df.columns)
    has_currency_col = "currency" in preds_df.columns
    has_section_col = "section_or_sheet" in preds_df.columns
    has_notes_col = "notes" in preds_df.columns

    # Precompute normalized prediction metadata
    pred_meta: Dict[int, Dict[str, str]] = {}
    preds_by_group: Dict[Tuple[str, ...], List[int]] = defaultdict(list)
    preds_by_file: Dict[str, List[int]] = defaultdict(list)

    for p_idx, p_row in preds_df.iterrows():
        pi = int(p_idx)
        p_file, p_sheet_from_name = split_file_and_sheet(p_row[pred_file_col])
        p_dt_raw = p_row[pred_dt_col] if pred_dt_col else ""
        p_dt, p_key, _ = canonicalize_doc_type_and_key(p_dt_raw, p_row[pred_key_col])
        p_sec = _clean_cell(p_row["section_or_sheet"]) if has_section_col else p_sheet_from_name
        p_ent = _clean_cell(p_row[pred_entity_col]) if pred_entity_col else ""
        p_cur = _clean_cell(p_row["currency"]) if has_currency_col else ""
        p_notes = _clean_cell(p_row["notes"]) if has_notes_col else ""
        pred_meta[pi] = {
            "file": p_file,
            "doc_type": p_dt,
            "key": p_key,
            "val": _clean_cell(p_row[pred_val_col]),
            "section": p_sec,
            "entity": p_ent,
            "entity_norm": normalize_text(p_ent),
            "currency": p_cur,
            "notes": p_notes,
        }
        jk = (p_key,) if join_on == "metric_only" else (p_file, p_key)
        preds_by_group[jk].append(pi)
        preds_by_file[p_file].append(pi)

    # Precompute normalized label metadata
    label_meta: Dict[int, Dict[str, str]] = {}
    labels_by_group: Dict[Tuple[str, ...], List[int]] = defaultdict(list)
    for l_idx, l_row in labels_df.iterrows():
        li = int(l_idx)
        l_file, l_sheet_hint = split_file_and_sheet(l_row[label_file_col])
        l_dt_raw = _clean_cell(l_row[label_dt_col]) if label_dt_col else ""
        l_key_raw = _clean_cell(l_row[label_key_col])
        l_dt, l_key, alias_reason = canonicalize_doc_type_and_key(l_dt_raw, l_key_raw)
        l_ent = _clean_cell(l_row[label_entity_col]) if label_entity_col else ""
        label_meta[li] = {
            "file": l_file,
            "sheet_hint": l_sheet_hint,
            "raw_doc_type": l_dt_raw,
            "raw_key": l_key_raw,
            "doc_type": l_dt,
            "key": l_key,
            "alias_reason": alias_reason,
            "val": _clean_cell(l_row[label_val_col]),
            "entity": l_ent,
            "entity_norm": normalize_text(l_ent),
        }
        jk = (l_key,) if join_on == "metric_only" else (l_file, l_key)
        labels_by_group[jk].append(li)

    assignments: Dict[int, _MatchRecord] = {}
    used_primary_preds: set[int] = set()

    # -------------------------------------------------------------------------
    # Stage 1A: Order-independent 1-to-1 primary matching on (file, canon_key)
    # -------------------------------------------------------------------------
    remaining_by_group: Dict[Tuple[str, ...], List[int]] = {}
    for jk, l_indices in labels_by_group.items():
        cand_preds = [p for p in preds_by_group.get(jk, []) if p not in used_primary_preds]
        still_unmatched: List[int] = []

        for li in l_indices:
            lm = label_meta[li]
            gt_val = lm["val"]
            l_ent = lm["entity_norm"]
            l_sheet = lm["sheet_hint"]

            def _score_cand(pi: int) -> Tuple[int, int, int]:
                pm = pred_meta[pi]
                s_sheet = 1 if (l_sheet and _sheet_matches(l_sheet, pm["section"])) else 0
                s_ent = 1 if (l_ent and pm["entity_norm"] == l_ent) else 0
                s_dt = 1 if (lm["doc_type"] and pm["doc_type"] == lm["doc_type"]) else 0
                return (s_ent, s_sheet, s_dt)

            matching_cands = [
                pi
                for pi in cand_preds
                if values_match(
                    pred_meta[pi]["val"],
                    gt_val,
                    metric_key=lm["key"],
                    numeric_abs_tol=numeric_abs_tol,
                    numeric_rel_tol=numeric_rel_tol,
                    fuzzy_threshold=fuzzy_threshold,
                )
            ]
            if matching_cands:
                chosen = max(matching_cands, key=_score_cand)
                used_primary_preds.add(chosen)
                cand_preds.remove(chosen)
                pm = pred_meta[chosen]
                is_aliased = bool(lm["alias_reason"] or lm["sheet_hint"])
                note_parts = []
                if lm["alias_reason"]:
                    note_parts.append(lm["alias_reason"])
                if lm["sheet_hint"]:
                    note_parts.append(f"sheet_split({lm['file']}#{lm['sheet_hint']})")
                assignments[li] = _MatchRecord(
                    pred_idx=chosen,
                    is_match=True,
                    status="correct",
                    match_source="rule_key_alias" if is_aliased else "rule_exact",
                    mapping_note="; ".join(note_parts),
                )
            else:
                still_unmatched.append(li)

        remaining_by_group[jk] = still_unmatched

    # -------------------------------------------------------------------------
    # Stage 1B: Cross-column field projection for unaligned / attribute labels
    #   - currency -> pred.currency (1 slot per distinct prediction row)
    #   - account_name/investment_name/plan_name/loan_name -> pred.entity_or_ticker
    #     (1 slot per distinct (section, entity) in file)
    #   - bank/insurer/coverage/recurring/rate -> pred.notes (1 slot per pred row)
    # -------------------------------------------------------------------------
    used_currency_slots: set[int] = set()
    used_entity_slots: set[Tuple[str, str, str]] = set()
    used_notes_slots: set[Tuple[int, str]] = set()

    for jk, l_indices in list(remaining_by_group.items()):
        next_unmatched: List[int] = []
        for li in l_indices:
            lm = label_meta[li]
            gt_val = lm["val"]
            canon_key = lm["key"]
            file_preds = (
                list(pred_meta.keys())
                if join_on == "metric_only"
                else preds_by_file.get(lm["file"], [])
            )
            if not file_preds or not gt_val:
                next_unmatched.append(li)
                continue

            matched_rec: Optional[_MatchRecord] = None

            # 1B-i: Currency column projection
            if canon_key == "currency" and has_currency_col:
                cands = [
                    pi
                    for pi in file_preds
                    if pi not in used_currency_slots
                    and pred_meta[pi]["currency"]
                    and values_match(
                        pred_meta[pi]["currency"],
                        gt_val,
                        numeric_abs_tol=numeric_abs_tol,
                        numeric_rel_tol=numeric_rel_tol,
                        fuzzy_threshold=fuzzy_threshold,
                    )
                ]
                if cands:
                    chosen = max(
                        cands,
                        key=lambda pi: (
                            1 if (lm["doc_type"] and pred_meta[pi]["doc_type"] == lm["doc_type"]) else 0,
                            1 if (lm["sheet_hint"] and _sheet_matches(lm["sheet_hint"], pred_meta[pi]["section"])) else 0,
                        ),
                    )
                    used_currency_slots.add(chosen)
                    pm = pred_meta[chosen]
                    matched_rec = _MatchRecord(
                        pred_idx=chosen,
                        is_match=True,
                        status="correct",
                        match_source="rule_field_projection",
                        predicted_value_override=pm["currency"],
                        mapping_note=(
                            f"label({lm['raw_doc_type'] or lm['doc_type']}/{lm['raw_key']}) "
                            f"-> pred.currency ({pm['doc_type']}/{pm['key']})"
                        ),
                    )

            # 1B-ii: Entity name column projection (pred.entity_or_ticker, plus pred.section_or_sheet for account_name)
            elif canon_key in _ENTITY_NAME_KEYS and (pred_entity_col or has_section_col):
                cands = []
                if pred_entity_col:
                    for pi in file_preds:
                        pm = pred_meta[pi]
                        if not pm["entity"]:
                            continue
                        ent_slot = (pm["file"], normalize_text(pm["section"]), pm["entity_norm"])
                        if ent_slot in used_entity_slots:
                            continue
                        if values_match(
                            pm["entity"],
                            gt_val,
                            metric_key=canon_key,
                            numeric_abs_tol=numeric_abs_tol,
                            numeric_rel_tol=numeric_rel_tol,
                            fuzzy_threshold=fuzzy_threshold,
                        ):
                            cands.append((pi, ent_slot, "entity_or_ticker", pm["entity"]))
                # Fallback for account_name (e.g. label "Checking" / "Savings" matching pred.section_or_sheet "Checking Account Statement")
                if not cands and canon_key == "account_name" and has_section_col:
                    for pi in file_preds:
                        pm = pred_meta[pi]
                        if not pm["section"]:
                            continue
                        sec_norm = normalize_text(pm["section"])
                        ent_slot = (pm["file"], sec_norm, "__section__")
                        if ent_slot in used_entity_slots:
                            continue
                        if values_match(
                            pm["section"],
                            gt_val,
                            metric_key=canon_key,
                            numeric_abs_tol=numeric_abs_tol,
                            numeric_rel_tol=numeric_rel_tol,
                            fuzzy_threshold=fuzzy_threshold,
                        ):
                            cands.append((pi, ent_slot, "section_or_sheet", pm["section"]))
                if cands:
                    chosen, chosen_slot, matched_field, matched_text = max(
                        cands,
                        key=lambda item: (
                            1 if (lm["doc_type"] and pred_meta[item[0]]["doc_type"] == lm["doc_type"]) else 0,
                            1 if (lm["sheet_hint"] and _sheet_matches(lm["sheet_hint"], pred_meta[item[0]]["section"])) else 0,
                        ),
                    )
                    used_entity_slots.add(chosen_slot)
                    pm = pred_meta[chosen]
                    matched_rec = _MatchRecord(
                        pred_idx=chosen,
                        is_match=True,
                        status="correct",
                        match_source="rule_field_projection",
                        predicted_value_override=matched_text,
                        mapping_note=(
                            f"label({lm['raw_doc_type'] or lm['doc_type']}/{lm['raw_key']}) "
                            f"-> pred.{matched_field} ({pm['doc_type']}/{pm['key']})"
                        ),
                    )

            # 1B-iii: Metadata embedded in prediction notes (bank/insurer/coverage/recurring/rate)
            elif canon_key in _NOTES_FALLBACK_KEYS and has_notes_col:
                cands = [
                    pi
                    for pi in file_preds
                    if (pi, canon_key) not in used_notes_slots
                    and value_in_notes(gt_val, pred_meta[pi]["notes"], canonical_key=canon_key)
                ]
                if cands:
                    chosen = max(
                        cands,
                        key=lambda pi: (
                            1 if (lm["doc_type"] and pred_meta[pi]["doc_type"] == lm["doc_type"]) else 0,
                            1 if (lm["sheet_hint"] and _sheet_matches(lm["sheet_hint"], pred_meta[pi]["section"])) else 0,
                        ),
                    )
                    used_notes_slots.add((chosen, canon_key))
                    pm = pred_meta[chosen]
                    matched_rec = _MatchRecord(
                        pred_idx=chosen,
                        is_match=True,
                        status="correct",
                        match_source="rule_field_projection",
                        predicted_value_override=gt_val,
                        mapping_note=(
                            f"label({lm['raw_doc_type'] or lm['doc_type']}/{lm['raw_key']}) "
                            f"-> found in pred.notes ({pm['doc_type']}/{pm['key']})"
                        ),
                    )

            if matched_rec is not None:
                assignments[li] = matched_rec
            else:
                next_unmatched.append(li)
        remaining_by_group[jk] = next_unmatched

    # -------------------------------------------------------------------------
    # Stage 1C: Pair remaining unmatched labels in same (file, canon_key) group
    #           as wrong_value (or missed if no unused predictions remain)
    # -------------------------------------------------------------------------
    for jk, l_indices in remaining_by_group.items():
        avail_preds = [p for p in preds_by_group.get(jk, []) if p not in used_primary_preds]
        # Prefer same-entity wrong-value pairings first
        unpaired_labels: List[int] = []
        for li in l_indices:
            lm = label_meta[li]
            l_ent = lm["entity_norm"]
            chosen: Optional[int] = None
            if l_ent and avail_preds:
                for pi in avail_preds:
                    if pred_meta[pi]["entity_norm"] == l_ent:
                        chosen = pi
                        break
            if chosen is not None:
                used_primary_preds.add(chosen)
                avail_preds.remove(chosen)
                assignments[li] = _MatchRecord(
                    pred_idx=chosen,
                    is_match=False,
                    status="wrong_value",
                    match_source="rule_key_alias" if lm["alias_reason"] else "rule_exact",
                    mapping_note=lm["alias_reason"],
                )
            else:
                unpaired_labels.append(li)

        for li in unpaired_labels:
            lm = label_meta[li]
            if avail_preds:
                chosen = avail_preds.pop(0)
                used_primary_preds.add(chosen)
                assignments[li] = _MatchRecord(
                    pred_idx=chosen,
                    is_match=False,
                    status="wrong_value",
                    match_source="rule_key_alias" if lm["alias_reason"] else "rule_exact",
                    mapping_note=lm["alias_reason"],
                )
            elif lm["key"] == "currency" and has_currency_col:
                # If prediction rows in the same file carry a different `currency` column value,
                # classify as `wrong_value` (showing the predicted currency) instead of blank `missed`.
                file_preds = (
                    list(pred_meta.keys())
                    if join_on == "metric_only"
                    else preds_by_file.get(lm["file"], [])
                )
                cur_cands = [
                    pi
                    for pi in file_preds
                    if pi not in used_currency_slots and pred_meta[pi]["currency"]
                ]
                if cur_cands:
                    chosen = max(
                        cur_cands,
                        key=lambda pi: (
                            1 if (lm["doc_type"] and pred_meta[pi]["doc_type"] == lm["doc_type"]) else 0,
                            1 if (lm["sheet_hint"] and _sheet_matches(lm["sheet_hint"], pred_meta[pi]["section"])) else 0,
                        ),
                    )
                    used_currency_slots.add(chosen)
                    pm = pred_meta[chosen]
                    assignments[li] = _MatchRecord(
                        pred_idx=chosen,
                        is_match=False,
                        status="wrong_value",
                        match_source="rule_field_projection",
                        predicted_value_override=pm["currency"],
                        mapping_note=(
                            f"label({lm['raw_doc_type'] or lm['doc_type']}/{lm['raw_key']}='{lm['val']}') "
                            f"vs pred.currency='{pm['currency']}' mismatch"
                        ),
                    )
                else:
                    assignments[li] = _MatchRecord(
                        pred_idx=None,
                        is_match=False,
                        status="missed",
                        match_source="unmatched",
                    )
            else:
                assignments[li] = _MatchRecord(
                    pred_idx=None,
                    is_match=False,
                    status="missed",
                    match_source="unmatched",
                )

    # -------------------------------------------------------------------------
    # Stage 2: Optional File-by-File LLM Semantic Evaluation on unresolved rows
    # -------------------------------------------------------------------------
    llm_files_checked = 0
    if llm_judge_fn is not None:
        unresolved_by_file: Dict[str, List[int]] = defaultdict(list)
        for li, rec in assignments.items():
            if rec.status in {"missed", "wrong_value"}:
                fname = label_meta[li]["file"]
                if preds_by_file.get(fname):
                    unresolved_by_file[fname].append(li)

        file_jobs: List[Tuple[str, List[Dict[str, Any]], List[Dict[str, Any]]]] = []
        for fname, l_idxs in sorted(unresolved_by_file.items()):
            p_idxs = preds_by_file.get(fname, [])
            if not p_idxs:
                continue
            label_payload = [
                {
                    "l": li,
                    "doc_type": label_meta[li]["raw_doc_type"] or label_meta[li]["doc_type"],
                    "metric_key": label_meta[li]["raw_key"] or label_meta[li]["key"],
                    "value": label_meta[li]["val"],
                    "sheet_hint": label_meta[li]["sheet_hint"],
                }
                for li in l_idxs
            ]
            pred_payload = [
                {
                    "p": pi,
                    "doc_type": pred_meta[pi]["doc_type"],
                    "sheet": pred_meta[pi]["section"],
                    "entity": pred_meta[pi]["entity"],
                    "metric_key": pred_meta[pi]["key"],
                    "value": pred_meta[pi]["val"],
                    "currency": pred_meta[pi]["currency"],
                    "notes": pred_meta[pi]["notes"],
                }
                for pi in p_idxs
            ]
            file_jobs.append((fname, label_payload, pred_payload))

        if file_jobs:
            llm_files_checked = len(file_jobs)
            decisions = asyncio.run(run_llm_judging_by_file(file_jobs, llm_judge_fn))
            for li, dec in decisions.items():
                if li not in assignments:
                    continue
                if dec.status == "correct" and dec.pred_index is not None:
                    pm = pred_meta[dec.pred_index]
                    used_primary_preds.add(dec.pred_index)
                    note_txt = dec.mapping_note or (
                        f"label({label_meta[li]['raw_doc_type']}/{label_meta[li]['raw_key']}) "
                        f"-> pred({pm['doc_type']}/{pm['key']})"
                    )
                    assignments[li] = _MatchRecord(
                        pred_idx=dec.pred_index,
                        is_match=True,
                        status="correct",
                        match_source="llm_semantic",
                        predicted_value_override=dec.matched_value or pm["val"],
                        mapping_note=f"LLM: {note_txt}",
                    )
                elif dec.status == "wrong_value" and dec.pred_index is not None:
                    pm = pred_meta[dec.pred_index]
                    used_primary_preds.add(dec.pred_index)
                    note_txt = dec.mapping_note or (
                        f"label({label_meta[li]['raw_doc_type']}/{label_meta[li]['raw_key']}) "
                        f"-> pred({pm['doc_type']}/{pm['key']}) value mismatch"
                    )
                    assignments[li] = _MatchRecord(
                        pred_idx=dec.pred_index,
                        is_match=False,
                        status="wrong_value",
                        match_source="llm_semantic",
                        predicted_value_override=dec.matched_value or pm["val"],
                        mapping_note=f"LLM: {note_txt}",
                    )
                elif dec.status == "missed" and dec.mapping_note and assignments[li].status == "missed":
                    assignments[li].mapping_note = f"LLM: {dec.mapping_note}"

    # -------------------------------------------------------------------------
    # Assemble merge_pred.csv (preserving original prediction notes + mapping)
    # -------------------------------------------------------------------------
    lead_pred_skip = {pred_file_col, pred_key_col, pred_val_col, "document_type", "notes"}
    extra_pred_meta_cols = [c for c in pred_cols if c not in lead_pred_skip]

    merged_rows: List[Dict[str, object]] = []
    for l_idx, l_row in labels_df.iterrows():
        li = int(l_idx)
        rec = assignments[li]
        lm = label_meta[li]
        p_row = preds_df.loc[rec.pred_idx] if rec.pred_idx is not None else None

        doc_type = ""
        if p_row is not None and pred_dt_col:
            doc_type = normalize_metric_key(p_row[pred_dt_col])
        elif lm["doc_type"]:
            doc_type = lm["doc_type"]

        orig_notes = ""
        if p_row is not None and has_notes_col:
            orig_notes = _clean_cell(p_row["notes"])
        elif "notes" in labels_df.columns:
            orig_notes = _clean_cell(l_row["notes"])
        combined_notes = _append_mapping_note(orig_notes, rec.mapping_note)

        if rec.predicted_value_override is not None:
            pred_val_clean = _clean_cell(rec.predicted_value_override)
        elif p_row is not None:
            pred_val_clean = _clean_cell(p_row[pred_val_col])
        else:
            pred_val_clean = ""

        gt_val_clean = lm["val"]
        out_row: Dict[str, object] = {
            "file_name": _clean_cell(l_row[label_file_col]),
            "metric_key": lm["key"],
            "predicted_value": pred_val_clean,
            "ground_truth_value": gt_val_clean,
            "is_match": bool(rec.is_match),
            "document_type": doc_type,
            "notes": combined_notes,
        }
        for col in extra_pred_meta_cols:
            out_row[col] = _clean_cell(p_row[col]) if p_row is not None else ""
        out_row["predicted_value_normalized"] = normalize_value(pred_val_clean)
        out_row["ground_truth_value_normalized"] = normalize_value(gt_val_clean)
        out_row["match_source"] = rec.match_source
        out_row["match_status"] = rec.status
        merged_rows.append(out_row)

    merge_columns = [
        "file_name",
        "metric_key",
        "predicted_value",
        "ground_truth_value",
        "is_match",
        "document_type",
        "notes",
        *extra_pred_meta_cols,
        "predicted_value_normalized",
        "ground_truth_value_normalized",
        "match_source",
        "match_status",
    ]
    merge_pred_df = pd.DataFrame(merged_rows, columns=merge_columns)

    # Extra predictions: rows in combined_financial_plan.csv not paired on primary value
    extra_mask = [int(idx) not in used_primary_preds for idx in preds_df.index]
    extra_pred_df = preds_df.loc[extra_mask, pred_cols].reset_index(drop=True)

    return merge_pred_df, extra_pred_df, llm_files_checked


def compute_performance_table(
    merge_pred_df: pd.DataFrame,
    *,
    precision_includes_missed: bool = False,
) -> pd.DataFrame:
    """Compute per-`metric_key` and `OVERALL` precision, recall, and accuracy."""
    columns = [
        "metric_key",
        "total_labels",
        "matched",
        "correct",
        "missed",
        "wrong_value",
        "precision",
        "recall",
        "accuracy",
    ]
    if merge_pred_df.empty:
        overall = {
            "metric_key": "OVERALL",
            "total_labels": 0,
            "matched": 0,
            "correct": 0,
            "missed": 0,
            "wrong_value": 0,
            "precision": 0.0,
            "recall": 0.0,
            "accuracy": 0.0,
        }
        return pd.DataFrame([overall], columns=columns)

    def _summarize(key_name: str, frame: pd.DataFrame) -> Dict[str, object]:
        total = int(len(frame))
        correct = int((frame["match_status"] == "correct").sum())
        wrong_value = int((frame["match_status"] == "wrong_value").sum())
        missed = int((frame["match_status"] == "missed").sum())
        matched = correct + wrong_value

        prec_denom = total if precision_includes_missed else matched
        precision = round(correct / prec_denom, 4) if prec_denom > 0 else 0.0
        recall = round(correct / total, 4) if total > 0 else 0.0
        accuracy = round(correct / total, 4) if total > 0 else 0.0

        return {
            "metric_key": key_name,
            "total_labels": total,
            "matched": matched,
            "correct": correct,
            "missed": missed,
            "wrong_value": wrong_value,
            "precision": precision,
            "recall": recall,
            "accuracy": accuracy,
        }

    work = merge_pred_df.copy()
    work["_norm_key"] = work["metric_key"].map(normalize_metric_key)

    rows: List[Dict[str, object]] = []
    for norm_key in sorted(work["_norm_key"].unique()):
        sub = work.loc[work["_norm_key"] == norm_key]
        rows.append(_summarize(norm_key, sub))

    rows.append(_summarize("OVERALL", work))
    return pd.DataFrame(rows, columns=columns)


def evaluate_run(
    run_folder: Path | str,
    label_file: Path | str = DEFAULT_LABEL_FILE,
    *,
    output_dir: Optional[Path | str] = None,
    join_on: str = "file_metric",
    drop_empty_labels: bool = True,
    skip_unscoreable_remarks: bool = True,
    numeric_abs_tol: float = 0.01,
    numeric_rel_tol: float = 1e-4,
    fuzzy_threshold: Optional[float] = None,
    precision_includes_missed: bool = False,
    use_llm: bool = False,
    config_path: Optional[Path | str] = None,
    llm_max_concurrent: int = 2,
    llm_judge_fn: Optional[LLMFileJudgeFn] = None,
) -> EvaluationOutput:
    """Run full 2-stage validation for a model output folder against ground-truth labels."""
    if join_on not in {"file_metric", "metric_only"}:
        raise ValueError(f"join_on must be 'file_metric' or 'metric_only', got {join_on!r}")

    run_path = Path(run_folder)
    label_path = Path(label_file)

    preds_df, pred_path = load_predictions(run_path)
    labels_df = load_labels(label_path)

    pred_file_col = _resolve_column(preds_df, FILE_COL_ALIASES, "prediction file_name", pred_path)
    pred_key_col = _resolve_column(preds_df, KEY_COL_ALIASES, "prediction metric_key", pred_path)
    pred_val_col = _resolve_column(preds_df, PRED_VALUE_COL_ALIASES, "prediction value", pred_path)
    pred_dt_col = _find_optional_column(preds_df, DOC_TYPE_COL_ALIASES)
    pred_entity_col = _find_optional_column(preds_df, ENTITY_COL_ALIASES)

    label_file_col = _resolve_column(labels_df, FILE_COL_ALIASES, "label file_name", label_path)
    label_key_col = _resolve_column(labels_df, KEY_COL_ALIASES, "label metric_key", label_path)
    label_val_col = _resolve_column(labels_df, GT_VALUE_COL_ALIASES, "label ground_truth_value", label_path)
    label_dt_col = _find_optional_column(labels_df, DOC_TYPE_COL_ALIASES)
    label_entity_col = _find_optional_column(labels_df, ENTITY_COL_ALIASES)
    label_remark_col = _find_optional_column(labels_df, REMARK_COL_ALIASES)

    skipped_blank = 0
    if drop_empty_labels:
        non_empty_mask = ~labels_df[label_val_col].map(is_empty_value)
        skipped_blank = int((~non_empty_mask).sum())
        labels_df = labels_df.loc[non_empty_mask].reset_index(drop=True)

    skipped_unscoreable = 0
    if skip_unscoreable_remarks and label_remark_col is not None and not labels_df.empty:
        scoreable_mask = ~labels_df[label_remark_col].map(is_unscoreable_remark)
        skipped_unscoreable = int((~scoreable_mask).sum())
        labels_df = labels_df.loc[scoreable_mask].reset_index(drop=True)

    active_judge_fn = llm_judge_fn
    if use_llm and active_judge_fn is None:
        judge = LLMFileJudge(config_path=config_path, max_concurrent=llm_max_concurrent)
        active_judge_fn = judge.judge_file

    merge_pred_df, extra_pred_df, llm_files_checked = _match_labels_and_predictions(
        labels_df,
        preds_df,
        label_file_col=label_file_col,
        label_key_col=label_key_col,
        label_val_col=label_val_col,
        label_dt_col=label_dt_col,
        label_entity_col=label_entity_col,
        pred_file_col=pred_file_col,
        pred_key_col=pred_key_col,
        pred_val_col=pred_val_col,
        pred_dt_col=pred_dt_col,
        pred_entity_col=pred_entity_col,
        join_on=join_on,
        numeric_abs_tol=numeric_abs_tol,
        numeric_rel_tol=numeric_rel_tol,
        fuzzy_threshold=fuzzy_threshold,
        llm_judge_fn=active_judge_fn,
    )

    performance_df = compute_performance_table(
        merge_pred_df,
        precision_includes_missed=precision_includes_missed,
    )

    out_dir = Path(output_dir) if output_dir else (pred_path.parent / "performance")
    out_dir.mkdir(parents=True, exist_ok=True)

    merge_pred_path = out_dir / "merge_pred.csv"
    performance_path = out_dir / "performance.csv"
    extra_pred_path = out_dir / "extra_pred.csv"

    merge_pred_df.to_csv(merge_pred_path, index=False)
    performance_df.to_csv(performance_path, index=False)
    extra_pred_df.to_csv(extra_pred_path, index=False)

    return EvaluationOutput(
        merge_pred=merge_pred_df,
        performance=performance_df,
        extra_pred=extra_pred_df,
        output_dir=out_dir,
        merge_pred_path=merge_pred_path,
        performance_path=performance_path,
        extra_pred_path=extra_pred_path,
        skipped_blank_labels=skipped_blank,
        skipped_unscoreable_labels=skipped_unscoreable,
        llm_used=active_judge_fn is not None,
        llm_files_checked=llm_files_checked,
    )


def format_summary(result: EvaluationOutput) -> str:
    """Build a concise human-readable stdout summary of evaluation counts & metrics."""
    overall = result.performance.loc[result.performance["metric_key"] == "OVERALL"].iloc[0]
    skip_bits = []
    if result.skipped_blank_labels:
        skip_bits.append(f"{result.skipped_blank_labels} blank")
    if result.skipped_unscoreable_labels:
        skip_bits.append(f"{result.skipped_unscoreable_labels} unscoreable remark")
    skip_suffix = f" (skipped {', '.join(skip_bits)} rows)" if skip_bits else ""
    lines = [
        "=== Model Performance Evaluation Summary ===",
        f"Evaluated labels  : {int(overall['total_labels'])}{skip_suffix}",
        f"  Correct (TP)    : {int(overall['correct'])}",
        f"  Wrong value     : {int(overall['wrong_value'])}",
        f"  Missed (FN)     : {int(overall['missed'])}",
        f"Extra predictions : {len(result.extra_pred)} (exported to {result.extra_pred_path.name}, excluded from metrics)",
        f"OVERALL Precision : {float(overall['precision']):.4f}",
        f"OVERALL Recall    : {float(overall['recall']):.4f}",
        f"OVERALL Accuracy  : {float(overall['accuracy']):.4f}",
    ]
    if result.llm_used:
        lines.append(f"LLM Judge         : enabled ({result.llm_files_checked} files reviewed)")

    if not result.merge_pred.empty and "match_source" in result.merge_pred.columns:
        src_counts = result.merge_pred["match_source"].value_counts().to_dict()
        src_str = ", ".join(f"{k}={v}" for k, v in sorted(src_counts.items()))
        lines.append(f"Match sources     : {src_str}")

    if not result.merge_pred.empty and "document_type" in result.merge_pred.columns:
        cat_df = result.merge_pred.copy()
        cat_df["_cat"] = cat_df["document_type"].replace("", "(unmatched)")
        lines.append("")
        lines.append("Counts by document_type:")
        for cat, grp in cat_df.groupby("_cat", sort=True):
            c_ok = int((grp["match_status"] == "correct").sum())
            c_bad = int((grp["match_status"] == "wrong_value").sum())
            c_miss = int((grp["match_status"] == "missed").sum())
            lines.append(
                f"  - {cat:<16s} total={len(grp):<4d} correct={c_ok:<4d} wrong_value={c_bad:<4d} missed={c_miss:<4d}"
            )

    lines.extend(
        [
            "",
            f"Outputs saved under: {result.output_dir}",
            f"  - {result.merge_pred_path}",
            f"  - {result.performance_path}",
            f"  - {result.extra_pred_path}",
        ]
    )
    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Evaluate financial extraction predictions against ground-truth labels."
    )
    parser.add_argument(
        "--run-folder",
        required=True,
        help="Path to outputs/<run-folder> directory (or a predictions CSV file).",
    )
    parser.add_argument(
        "--label-file",
        default=str(DEFAULT_LABEL_FILE),
        help="Path to ground-truth label CSV (default: outputs/demo-label.csv).",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Optional output directory (default: <run-folder>/performance).",
    )
    parser.add_argument(
        "--join-on",
        choices=("file_metric", "metric_only"),
        default="file_metric",
        help="Join key mode: 'file_metric' = (file_name, metric_key) [default], or 'metric_only'.",
    )
    parser.add_argument(
        "--keep-empty-labels",
        action="store_true",
        help="Include label rows with blank values (by default blank label rows are skipped).",
    )
    parser.add_argument(
        "--include-unscoreable-remarks",
        action="store_true",
        help="Include label rows marked blurry/NA or moved tab in remarks (default: skipped).",
    )
    parser.add_argument(
        "--fuzzy-threshold",
        type=float,
        default=None,
        help="Optional SequenceMatcher threshold (0.0-1.0) for text fuzzy alignment (default: disabled).",
    )
    parser.add_argument(
        "--precision-includes-missed",
        action="store_true",
        help="If set, missed rows also count in the precision denominator (default: False).",
    )
    parser.add_argument(
        "--use-llm",
        action="store_true",
        help="Enable Stage 2 file-by-file LLM semantic evaluation for unresolved labels.",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Optional path to config.yaml for LLM settings (default: repo config.yaml + config.local.yaml).",
    )
    parser.add_argument(
        "--llm-workers",
        type=int,
        default=2,
        help="Max concurrent file-by-file LLM evaluation calls when --use-llm is enabled (default: 2).",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    result = evaluate_run(
        run_folder=args.run_folder,
        label_file=args.label_file,
        output_dir=args.output_dir,
        join_on=args.join_on,
        drop_empty_labels=not args.keep_empty_labels,
        skip_unscoreable_remarks=not args.include_unscoreable_remarks,
        fuzzy_threshold=args.fuzzy_threshold,
        precision_includes_missed=args.precision_includes_missed,
        use_llm=args.use_llm,
        config_path=args.config,
        llm_max_concurrent=args.llm_workers,
    )
    print(format_summary(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
