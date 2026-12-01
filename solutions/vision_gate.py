"""
Confidence-Gated Vision (Lever #2) for image & multi-frame media uploads.

Runs fast local PaddleOCR (~0.15s/frame) first and evaluates deterministic OCR quality
and visual-chart signals before deciding whether Qwen3.8 needs the raw image tokens:
  - High-confidence, dense OCR screenshots -> text-only fast path (saves ~500-1,000 visual tokens/frame)
  - Blurry/angled photos, handwriting, low OCR confidence, sparse text, or visual charts -> VLM vision
  - Post-extraction safety net -> retries only flagged fast-path frames with VLM vision if verification fails
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from solutions.qwen_client import count_numeric_tokens
from utils.models import ExtractedRecord, PageUnit

_CHART_HINT_RE = re.compile(
    r"\b(?:allocation|asset\s+mix|breakdown|distribution|pie\s+chart|bar\s+chart|"
    r"trend|performance\s+chart|net\s+worth\s+over\s+time|portfolio\s+mix)\b",
    re.IGNORECASE,
)


@dataclass
class VisionGateDecision:
    """Transparent routing decision for a single image/frame PageUnit."""

    need_vision: bool
    reason: str
    metrics: Dict[str, Any] = field(default_factory=dict)


def _orphan_token_ratio(text: str) -> float:
    """Fraction of whitespace-separated tokens that are isolated 1-char non-digit noise fragments."""
    tokens = [t for t in re.split(r"[\s|]+", text or "") if t]
    if not tokens:
        return 1.0
    orphans = sum(
        1
        for t in tokens
        if len(t) == 1 and not t.isdigit() and t not in ("$", "%", "€", "£", "¥", "-", "+", "/")
    )
    return orphans / len(tokens)


def evaluate_image_vision_gate(
    unit: PageUnit,
    ocr_meta: Optional[Dict[str, Any]] = None,
    gate_cfg: Optional[Dict[str, Any]] = None,
) -> VisionGateDecision:
    """
    Evaluate whether an image/frame PageUnit requires VLM vision tokens or can safely
    use the OCR text-only fast path.
    """
    cfg = gate_cfg or {}
    meta = ocr_meta or {}

    min_avg_score = float(cfg.get("min_avg_score", 0.88))
    max_low_conf_ratio = float(cfg.get("max_low_conf_ratio", 0.15))
    min_chars = int(cfg.get("min_chars", 120))
    min_numeric_tokens = int(cfg.get("min_numeric_tokens", 2))
    min_text_area_ratio = float(cfg.get("min_text_area_ratio", 0.02))
    max_orphan_ratio = float(cfg.get("max_orphan_token_ratio", 0.35))

    text = (unit.text or "").strip()
    char_count = len(text)
    line_count = int(meta.get("line_count") or len([ln for ln in text.splitlines() if ln.strip()]))
    num_tokens = count_numeric_tokens(text)
    has_scores = bool(meta.get("has_scores", False))
    avg_score = float(meta.get("avg_score", 0.0))
    p10_score = float(meta.get("p10_score", 0.0))
    low_conf_ratio = float(meta.get("low_conf_ratio", 0.0))
    text_area_ratio = float(meta.get("text_area_ratio", 0.0))
    orphan_ratio = round(_orphan_token_ratio(text), 4)
    has_chart_cue = bool(_CHART_HINT_RE.search(text))

    metrics = {
        "char_count": char_count,
        "line_count": line_count,
        "numeric_tokens": num_tokens,
        "has_scores": has_scores,
        "avg_score": round(avg_score, 4),
        "p10_score": round(p10_score, 4),
        "low_conf_ratio": round(low_conf_ratio, 4),
        "text_area_ratio": round(text_area_ratio, 4),
        "orphan_ratio": orphan_ratio,
        "has_chart_cue": has_chart_cue,
    }

    # Gate 1: Empty OCR or low PaddleOCR recognition confidence
    if not text:
        return VisionGateDecision(True, "empty_ocr", metrics)
    if has_scores and avg_score < min_avg_score:
        return VisionGateDecision(True, f"low_avg_conf:{avg_score:.2f}<{min_avg_score:.2f}", metrics)
    if has_scores and low_conf_ratio > max_low_conf_ratio:
        return VisionGateDecision(True, f"low_conf_ratio:{low_conf_ratio:.2f}>{max_low_conf_ratio:.2f}", metrics)

    # Gate 2: Sparse text, weak numeric yield, suspected visual chart, or garbled OCR
    if char_count < min_chars:
        return VisionGateDecision(True, f"sparse_text:{char_count}<{min_chars}", metrics)
    if num_tokens < min_numeric_tokens:
        return VisionGateDecision(True, f"low_numeric_yield:{num_tokens}<{min_numeric_tokens}", metrics)
    if (
        has_scores
        and 0.0 < text_area_ratio < min_text_area_ratio
        and ("%" in text or has_chart_cue)
    ):
        return VisionGateDecision(True, f"suspected_chart_low_area:{text_area_ratio:.4f}", metrics)
    if has_chart_cue and line_count < 8:
        return VisionGateDecision(True, "suspected_chart_sparse_lines", metrics)
    if orphan_ratio > max_orphan_ratio:
        return VisionGateDecision(True, f"noisy_ocr:{orphan_ratio:.2f}>{max_orphan_ratio:.2f}", metrics)

    return VisionGateDecision(False, "ocr_high_confidence", metrics)


def find_units_needing_vision_retry(
    fastpath_units: Sequence[PageUnit],
    records: Sequence[ExtractedRecord],
    verification: Optional[Dict[str, Any]] = None,
    max_ungrounded_ratio: float = 0.30,
) -> List[PageUnit]:
    """
    Gate 3 post-extraction safety net: identify OCR-fastpath image units that should be
    retried with VLM vision attached (zero records, math mismatch, or high ungrounded ratio).
    """
    if not fastpath_units:
        return []

    records_by_page: Dict[int, List[ExtractedRecord]] = {}
    for rec in records:
        pno = int(rec.page_number or 1)
        records_by_page.setdefault(pno, []).append(rec)

    ver = verification or {}
    ungrounded_ids = set(ver.get("ungrounded_record_ids") or [])
    has_math_mismatch = any(
        chk.get("status") == "mismatch" for chk in (ver.get("checks") or [])
    )

    flagged: List[PageUnit] = []
    for unit in fastpath_units:
        if not unit.image_jpeg_bytes:
            continue
        pno = int(unit.page_number or 1)
        page_recs = records_by_page.get(pno, [])

        # Condition A: fastpath frame yielded 0 records
        if not page_recs:
            flagged.append(unit)
            continue

        # Condition B: high NUMERIC ungrounded ratio on this frame
        # (Ignore categorical/enum text values like "Stocks"/"Private Equity" that aren't verbatim substrings)
        if ungrounded_ids:
            numeric_recs = [r for r in page_recs if r.value_numeric is not None]
            if numeric_recs:
                ungrounded_here = sum(1 for r in numeric_recs if r.record_id in ungrounded_ids)
                if (ungrounded_here / len(numeric_recs)) > max_ungrounded_ratio:
                    flagged.append(unit)
                    continue

        # Condition C: global math mismatch and this single-frame doc only had 1 fastpath unit
        if has_math_mismatch and len(fastpath_units) == 1:
            flagged.append(unit)
            continue

    return flagged
