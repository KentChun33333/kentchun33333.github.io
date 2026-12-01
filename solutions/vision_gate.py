"""
Confidence-Gated Vision (Lever #2) for image & multi-frame media uploads.

Runs fast local PaddleOCR (~0.15s/frame) first and evaluates deterministic OCR quality
and visual-chart signals before deciding whether Qwen3.8 needs the raw image tokens:
  - High-confidence, dense OCR screenshots -> text-only fast path (saves ~500-1,000 visual tokens/frame)
  - Blurry/angled photos, handwriting, low OCR confidence, sparse text, or visual charts -> VLM vision
  - Post-extraction safety net -> retries only flagged fast-path frames with VLM vision if verification fails
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

import numpy as np
from PIL import Image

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


def detect_colorful_graphic_region(
    image_jpeg_bytes: Optional[bytes],
    *,
    min_multi_hue_ratio: float = 0.04,
    min_single_hue_ratio: float = 0.10,
    min_active_rows: float = 0.16,
) -> Dict[str, Any]:
    """
    Fast (<5ms) Pillow/NumPy HSV color-block detector for embedded visual charts
    (pie/donut/bar/area charts) even when paired with a dense text table on the same page.

    Excludes top 12% header banner & bottom 6% footer bar so solid brand app navigation bars
    do not cause false positives.
    """
    empty = {"checked": False, "color_ratio": 0.0, "distinct_hues": 0, "active_rows": 0.0, "is_chart": False}
    if not image_jpeg_bytes or len(image_jpeg_bytes) < 64:
        return empty
    try:
        img = Image.open(io.BytesIO(image_jpeg_bytes)).convert("HSV").resize(
            (160, 160), Image.Resampling.BILINEAR
        )
        arr = np.asarray(img, dtype=np.uint8)
        body = arr[19:150, :, :]  # exclude top ~12% app header and bottom ~6% footer
        h_ch, s_ch, v_ch = body[:, :, 0], body[:, :, 1], body[:, :, 2]

        sat_mask = (s_ch >= 65) & (v_ch >= 45) & (v_ch <= 245)
        color_ratio = float(np.mean(sat_mask))

        hue_bins = (h_ch[sat_mask].astype(np.int32) * 12) // 256
        total_body = body.shape[0] * body.shape[1]
        counts = np.bincount(hue_bins, minlength=12) if hue_bins.size else np.zeros(12, dtype=int)
        distinct_hues = int(np.sum(counts >= int(total_body * 0.012)))

        row_density = np.mean(sat_mask, axis=1)
        active_rows = float(np.mean(row_density >= 0.06))

        is_chart = (
            color_ratio >= min_multi_hue_ratio
            and distinct_hues >= 2
            and active_rows >= min_active_rows
        ) or (
            color_ratio >= min_single_hue_ratio
            and active_rows >= max(0.25, min_active_rows)
        )
        return {
            "checked": True,
            "color_ratio": round(color_ratio, 4),
            "distinct_hues": distinct_hues,
            "active_rows": round(active_rows, 3),
            "is_chart": bool(is_chart),
        }
    except Exception:
        return empty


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
    detect_color_charts = bool(cfg.get("detect_color_charts", True))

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
    color_gfx = (
        detect_colorful_graphic_region(
            unit.image_jpeg_bytes,
            min_multi_hue_ratio=float(cfg.get("chart_min_color_ratio", 0.04)),
            min_single_hue_ratio=float(cfg.get("chart_min_single_hue_ratio", 0.10)),
            min_active_rows=float(cfg.get("chart_min_active_rows", 0.16)),
        )
        if detect_color_charts
        else {"checked": False, "color_ratio": 0.0, "distinct_hues": 0, "active_rows": 0.0, "is_chart": False}
    )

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
        "color_chart": color_gfx,
    }

    # Gate 1: Empty OCR or low PaddleOCR recognition confidence
    if not text:
        return VisionGateDecision(True, "empty_ocr", metrics)
    if has_scores and avg_score < min_avg_score:
        return VisionGateDecision(True, f"low_avg_conf:{avg_score:.2f}<{min_avg_score:.2f}", metrics)
    if has_scores and low_conf_ratio > max_low_conf_ratio:
        return VisionGateDecision(True, f"low_conf_ratio:{low_conf_ratio:.2f}>{max_low_conf_ratio:.2f}", metrics)

    # Gate 2: Sparse text, weak numeric yield, visual chart/color graphic region, or garbled OCR
    if char_count < min_chars:
        return VisionGateDecision(True, f"sparse_text:{char_count}<{min_chars}", metrics)
    if num_tokens < min_numeric_tokens:
        return VisionGateDecision(True, f"low_numeric_yield:{num_tokens}<{min_numeric_tokens}", metrics)
    if color_gfx.get("is_chart"):
        return VisionGateDecision(
            True,
            f"colorful_chart_region:ratio={color_gfx['color_ratio']:.3f},hues={color_gfx['distinct_hues']}",
            metrics,
        )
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
        numeric_recs = [r for r in page_recs if r.value_numeric is not None]
        ungrounded_numeric = (
            sum(1 for r in numeric_recs if r.record_id in ungrounded_ids)
            if ungrounded_ids and numeric_recs
            else 0
        )
        if numeric_recs and (ungrounded_numeric / len(numeric_recs)) > max_ungrounded_ratio:
            flagged.append(unit)
            continue

        # Condition C: global math mismatch ONLY when numeric grounding also has suspect numbers
        # (If 100% of numbers are verbatim-grounded in OCR text, VLM retry cannot resolve a structural subtotal mismatch)
        if has_math_mismatch and ungrounded_numeric > 0 and len(fastpath_units) == 1:
            flagged.append(unit)
            continue

    return flagged
