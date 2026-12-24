"""PyMuPDF-first, OCR-second, VLM-last Confidence-Gated Vision for hybrid document parsing.

Routes clean, high-confidence text/OCR units to the fast text-only LLM path,
escalating to raw VLM image tokens ONLY when:
  - the prompt explicitly asks about visual elements (charts, diagrams, signatures, etc.),
  - extracted text is sparse, empty, or corrupted (broken font map / replacement chars),
  - OCR confidence is below threshold or has excessive 1-char noise fragments (orphan tokens),
  - PyMuPDF structural analysis detects non-table vector charts (curves, diagonals, multi-color fills), or
  - non-repeating embedded raster images remain unresolved after local OCR / HSV graphic checks.
"""

from __future__ import annotations

import contextlib
import io
import re
import threading
from dataclasses import dataclass
from typing import Any

import pymupdf

_VISUAL_PROMPT_RE = re.compile(
    r"\b(?:chart|graph|diagram|figure|plot|pie\s*chart|bar\s*chart|logo|signature|stamp|"
    r"handwrit\w*|screenshot|layout|color|visual|image|photo)\b"
    r"|圖表|圓餅圖|長條圖|折線圖|簽名|印章|手寫|截圖|排版|圖片",
    re.IGNORECASE,
)

_CID_RE = re.compile(r"\(cid:\d+\)")
_TABLE_IMPORT_LOCK = threading.Lock()
_TABLE_IMPORTED = False

BBox = tuple[float, float, float, float]


@dataclass(frozen=True)
class VisionDecision:
    need_vision: bool
    reason: str


@dataclass(frozen=True)
class PageStructure:
    """Structural visual telemetry extracted from a PDF page via PyMuPDF (<2ms, zero LLM tokens)."""
    table_bboxes: tuple[BBox, ...] = ()
    raster_bboxes: tuple[BBox, ...] = ()
    vector_chart_bbox: BBox | None = None
    non_axis_drawings: int = 0
    colorful_fills: int = 0

    @property
    def has_vector_chart(self) -> bool:
        return self.vector_chart_bbox is not None

    @property
    def has_raster_figures(self) -> bool:
        return bool(self.raster_bboxes)


def text_corruption_ratio(text: str) -> float:
    """Estimate fraction of text affected by broken PDF font maps (U+FFFD, PUA, `(cid:N)`)."""
    raw = (text or "").strip()
    non_ws = [c for c in raw if not c.isspace()]
    if len(non_ws) < 20:
        return 0.0
    cid_matches = _CID_RE.findall(raw)
    cid_chars = sum(len(m) for m in cid_matches)
    bad_chars = sum(1 for c in non_ws if c == "\ufffd" or 0xE000 <= ord(c) <= 0xF8FF)
    return min(1.0, (bad_chars + cid_chars) / len(non_ws))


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


def collect_repeated_image_xrefs(doc: pymupdf.Document, min_pages: int = 3) -> set[int]:
    """Identify image xrefs repeated across >= `min_pages` pages (headers, footers, logos, watermarks)."""
    if doc.page_count < min_pages:
        return set()
    counts: dict[int, int] = {}
    for pg in doc:
        seen_on_page: set[int] = set()
        for img in pg.get_images(full=False):
            xref = img[0]
            if xref not in seen_on_page:
                seen_on_page.add(xref)
                counts[xref] = counts.get(xref, 0) + 1
    return {xref for xref, cnt in counts.items() if cnt >= min_pages}


def _find_table_bboxes(page: pymupdf.Page) -> tuple[BBox, ...]:
    """Locate bordered tables via PyMuPDF so table gridlines are not mistaken for charts."""
    global _TABLE_IMPORTED
    if not _TABLE_IMPORTED:
        with _TABLE_IMPORT_LOCK:
            if not _TABLE_IMPORTED:
                # PyMuPDF prints a one-time stdout hint when importing pymupdf.table without pymupdf_layout.
                with contextlib.redirect_stdout(io.StringIO()):
                    import pymupdf.table  # noqa: F401
                _TABLE_IMPORTED = True
    try:
        finder = page.find_tables()
        tables = getattr(finder, "tables", None) or []
        return tuple(
            (float(t.bbox[0]), float(t.bbox[1]), float(t.bbox[2]), float(t.bbox[3]))
            for t in tables
            if getattr(t, "bbox", None)
        )
    except Exception:
        return ()


def _bbox_inside_any(rect: pymupdf.Rect, boxes: tuple[BBox, ...], pad: float = 4.0) -> bool:
    for bx0, by0, bx1, by1 in boxes:
        if (
            rect.x0 >= bx0 - pad
            and rect.y0 >= by0 - pad
            and rect.x1 <= bx1 + pad
            and rect.y1 <= by1 + pad
        ):
            return True
    return False


def _is_colorful_rgb(color: Any) -> bool:
    if not isinstance(color, (tuple, list)) or len(color) != 3:
        return False
    r, g, b = float(color[0]), float(color[1]), float(color[2])
    return (max(r, g, b) - min(r, g, b)) > 0.12


def _union_bboxes(rects: list[BBox]) -> BBox | None:
    if not rects:
        return None
    return (
        min(r[0] for r in rects),
        min(r[1] for r in rects),
        max(r[2] for r in rects),
        max(r[3] for r in rects),
    )


def inspect_pdf_page(
    page: pymupdf.Page,
    *,
    repeated_xrefs: set[int] | None = None,
    min_image_area_ratio: float = 0.05,
    min_vector_shapes: int = 6,
) -> PageStructure:
    """Inspect a PDF page's tables, non-repeating raster images, and non-table vector charts."""
    repeated = repeated_xrefs or set()
    page_rect = page.rect
    page_w = max(float(page_rect.width), 1.0)
    page_h = max(float(page_rect.height), 1.0)
    page_area = page_w * page_h

    # 1. Non-repeating raster images covering meaningful area (skip logos/watermarks & thin strips)
    raster_bboxes: list[BBox] = []
    for info in page.get_image_info(xrefs=True):
        xref = info.get("xref")
        if xref and xref in repeated:
            continue
        raw_bbox = info.get("bbox")
        if not raw_bbox:
            continue
        r = pymupdf.Rect(raw_bbox) & page_rect
        if r.is_empty:
            continue
        if r.width < 0.04 * page_w or r.height < 0.04 * page_h:
            continue
        if (r.width * r.height) >= min_image_area_ratio * page_area:
            raster_bboxes.append((float(r.x0), float(r.y0), float(r.x1), float(r.y1)))

    # 2. Vector drawings outside table gridlines: curves, diagonals, or multi-color filled shapes
    drawings = page.get_drawings()
    table_bboxes = _find_table_bboxes(page) if len(drawings) >= 8 else ()

    non_axis_count = 0
    colorful_fill_count = 0
    distinct_fill_colors: set[tuple[int, int, int]] = set()
    chart_rects: list[BBox] = []

    for d in drawings:
        rect = d.get("rect")
        if rect is None:
            continue
        r = pymupdf.Rect(rect) & page_rect
        if r.is_empty:
            continue
        r_area = r.width * r.height
        if r_area > 0.85 * page_area:
            continue  # page background fill / outer frame
        if _bbox_inside_any(r, table_bboxes, pad=4.0):
            continue  # table gridlines or table header shading

        is_chart_shape = False
        if not (r.width < 4.0 and r.height < 4.0):
            for item in d.get("items") or ():
                op = item[0]
                if op in ("c", "qu"):
                    non_axis_count += 1
                    is_chart_shape = True
                    break
                if op == "l" and len(item) >= 3:
                    p1, p2 = item[1], item[2]
                    if abs(p1.x - p2.x) > 3.0 and abs(p1.y - p2.y) > 3.0:
                        non_axis_count += 1
                        is_chart_shape = True
                        break

        fill = d.get("fill")
        if (
            _is_colorful_rgb(fill)
            and r.width >= 4.0
            and r.height >= 4.0
            and 0.0005 * page_area <= r_area <= 0.5 * page_area
        ):
            colorful_fill_count += 1
            distinct_fill_colors.add((int(fill[0] * 4), int(fill[1] * 4), int(fill[2] * 4)))
            is_chart_shape = True

        if is_chart_shape:
            chart_rects.append((float(r.x0), float(r.y0), float(r.x1), float(r.y1)))

    has_chart = (non_axis_count >= min_vector_shapes) or (
        colorful_fill_count >= 3 and len(distinct_fill_colors) >= 2
    )
    vector_chart_bbox = _union_bboxes(chart_rects) if has_chart else None

    return PageStructure(
        table_bboxes=table_bboxes,
        raster_bboxes=tuple(raster_bboxes),
        vector_chart_bbox=vector_chart_bbox,
        non_axis_drawings=non_axis_count,
        colorful_fills=colorful_fill_count,
    )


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
    has_vector_chart: bool = False,
    has_unresolved_raster: bool = False,
    corruption_ratio: float | None = None,
    min_chars: int = 60,
    min_confidence: float = 0.72,
    max_orphan_ratio: float = 0.28,
    max_corruption_ratio: float = 0.05,
) -> VisionDecision:
    """Return whether a unit requires VLM vision tokens or can use the fast text-only path."""
    if prompt and _VISUAL_PROMPT_RE.search(prompt):
        return VisionDecision(True, "prompt_requests_visual")
    cleaned = (text or "").strip()
    if len(cleaned) < min_chars:
        return VisionDecision(True, f"sparse_text({len(cleaned)}<{min_chars})")
    corrupt = text_corruption_ratio(cleaned) if corruption_ratio is None else corruption_ratio
    if corrupt >= max_corruption_ratio:
        return VisionDecision(True, f"corrupted_text({corrupt:.2f}>={max_corruption_ratio:.2f})")
    if ocr_confidence is not None and ocr_confidence < min_confidence:
        return VisionDecision(True, f"low_ocr_conf({ocr_confidence:.2f}<{min_confidence:.2f})")
    if orphan_token_ratio(cleaned) > max_orphan_ratio:
        return VisionDecision(True, "noisy_ocr_orphans")
    if has_vector_chart:
        return VisionDecision(True, "vector_chart_detected")
    if has_unresolved_raster:
        return VisionDecision(True, "embedded_raster_visual")
    if parse_tier != "native_text" and (has_visual_drawings or detect_colorful_graphic(image_bytes)):
        return VisionDecision(True, "embedded_chart_or_visual")
    return VisionDecision(False, "clean_text_fastpath")
