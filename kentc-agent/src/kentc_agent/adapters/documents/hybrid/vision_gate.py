"""Confidence-Gated Vision for hybrid document parsing.

Routes clean, high-confidence text/OCR units to the fast text-only LLM path,
escalating to raw VLM image tokens ONLY when:
  - the prompt explicitly asks about visual elements (charts, diagrams, signatures, etc.),
  - extracted text is sparse or empty,
  - OCR confidence is below threshold,
  - OCR output has excessive 1-char noise fragments (orphan tokens), or
  - fast HSV color-block detection flags an embedded chart/graphic (when Pillow/NumPy are available).
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass

_VISUAL_PROMPT_RE = re.compile(
    r"\b(?:chart|graph|diagram|figure|plot|pie\s*chart|bar\s*chart|logo|signature|stamp|"
    r"handwrit\w*|screenshot|layout|color|visual|image|photo)\b"
    r"|圖表|圓餅圖|長條圖|折線圖|簽名|印章|手寫|截圖|排版|圖片",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class VisionDecision:
    need_vision: bool
    reason: str


def orphan_token_ratio(text: str) -> float:
    """Fraction of whitespace-separated tokens that are isolated 1-char non-digit noise."""
    tokens = [t for t in re.split(r"[\s|]+", text or "") if t]
    if not tokens:
        return 1.0
    orphans = sum(
        1 for t in tokens
        if len(t) == 1 and not t.isdigit() and t not in ("$", "%", "€", "£", "¥", "-", "+", "/", ".")
    )
    return orphans / len(tokens)


def detect_colorful_graphic(image_bytes: bytes | None) -> bool:
    """Fast (<5ms) HSV color-block detector for embedded charts; fails soft if PIL/numpy unavailable."""
    if not image_bytes or len(image_bytes) < 64:
        return False
    try:
        import numpy as np
        from PIL import Image
    except ImportError:
        return False
    try:
        img = Image.open(io.BytesIO(image_bytes)).convert("HSV").resize((160, 160), Image.Resampling.BILINEAR)
        arr = np.asarray(img, dtype=np.uint8)
        body = arr[19:150, :, :]  # exclude top header & bottom footer banners
        h_ch, s_ch, v_ch = body[:, :, 0], body[:, :, 1], body[:, :, 2]
        sat_mask = (s_ch >= 65) & (v_ch >= 45) & (v_ch <= 245)
        color_ratio = float(np.mean(sat_mask))
        hue_bins = (h_ch[sat_mask].astype(np.int32) * 12) // 256
        total_body = body.shape[0] * body.shape[1]
        counts = np.bincount(hue_bins, minlength=12) if hue_bins.size else np.zeros(12, dtype=int)
        distinct_hues = int(np.sum(counts >= int(total_body * 0.012)))
        row_density = np.mean(sat_mask, axis=1)
        active_rows = float(np.mean(row_density >= 0.06))
        return (color_ratio >= 0.04 and distinct_hues >= 2 and active_rows >= 0.16) or (
            color_ratio >= 0.10 and active_rows >= 0.25
        )
    except Exception:
        return False


def evaluate_vision_gate(
    text: str,
    *,
    prompt: str | None = None,
    ocr_confidence: float | None = None,
    parse_tier: str = "native_text",
    image_bytes: bytes | None = None,
    has_visual_drawings: bool = False,
    min_chars: int = 60,
    min_confidence: float = 0.72,
    max_orphan_ratio: float = 0.28,
) -> VisionDecision:
    """Return whether a unit requires VLM vision tokens or can use the fast text-only path."""
    if prompt and _VISUAL_PROMPT_RE.search(prompt):
        return VisionDecision(True, "prompt_requests_visual")
    cleaned = (text or "").strip()
    if len(cleaned) < min_chars:
        return VisionDecision(True, f"sparse_text({len(cleaned)}<{min_chars})")
    if ocr_confidence is not None and ocr_confidence < min_confidence:
        return VisionDecision(True, f"low_ocr_conf({ocr_confidence:.2f}<{min_confidence:.2f})")
    if orphan_token_ratio(cleaned) > max_orphan_ratio:
        return VisionDecision(True, "noisy_ocr_orphans")
    if parse_tier != "native_text" and (has_visual_drawings or detect_colorful_graphic(image_bytes)):
        return VisionDecision(True, "embedded_chart_or_visual")
    return VisionDecision(False, "clean_text_fastpath")
