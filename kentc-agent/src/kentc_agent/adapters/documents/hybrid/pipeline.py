"""Hybrid File Router: Images (OCR -> Vision Gate), PDF (PyMuPDF -> OCR -> Triage -> Vision Gate),
and Excel (2D sheet split, ignoring embedded images).

Returns native `kentc_agent` `Source` / `Unit` objects so existing `map_chunks`,
`reduce_notes`, `document_digest`, and caching work seamlessly without modification.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pymupdf

from ....errors import ToolError
from ...session import image_tokens
from ...tools import ToolContext
from ..common import TEXT_RICH_CHARS, Source, Unit, cell, image_part, kind_of, load_image, render, split_text
from ..loaders import _pdf_placeholder, load_source, parse_pages, sheet_units
from .ocr import OCRClient
from .triage import triage_units
from .vision_gate import (
    BBox,
    collect_repeated_image_xrefs,
    detect_colorful_graphic,
    evaluate_vision_gate,
    inspect_pdf_page,
    orphan_token_ratio,
    text_corruption_ratio,
)


def _ocr_client(ctx: ToolContext) -> OCRClient:
    s = ctx.settings
    return OCRClient(
        url=getattr(s, "doc_ocr_url", "http://127.0.0.1:8866/ocr") or "",
        token=getattr(s, "doc_ocr_token", "") or "",
        verify_tls=bool(getattr(s, "verify_tls", True)),
        auto_start=bool(getattr(s, "doc_ocr_auto_start", True)),
        launch_cmd=getattr(s, "doc_ocr_launch_cmd", "") or "",
    )


def _render_jpeg_bytes(page: pymupdf.Page, max_px: int, *, clip: pymupdf.Rect | None = None) -> bytes:
    rect = clip if clip is not None else page.rect
    zoom = min(2.5, max_px / max(rect.width, rect.height, 1.0))
    pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=clip, alpha=False)
    return pix.tobytes("jpeg")


def _render_region(page: pymupdf.Page, clip: pymupdf.Rect, max_px: int) -> dict[str, Any]:
    zoom = min(3.0, max_px / max(clip.width, clip.height, 1.0))
    pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=clip, alpha=False)
    return image_part(pix.tobytes("png"), "image/png", image_tokens(pix.width, pix.height))


def _padded_union_clip(page: pymupdf.Page, boxes: list[BBox], *, pad_x: float = 20.0, pad_y: float = 32.0) -> pymupdf.Rect:
    x0 = min(b[0] for b in boxes) - pad_x
    y0 = min(b[1] for b in boxes) - pad_y
    x1 = max(b[2] for b in boxes) + pad_x
    y1 = max(b[3] for b in boxes) + pad_y
    return pymupdf.Rect(x0, y0, x1, y1) & page.rect


def _load_hybrid_pdf(
    ctx: ToolContext,
    path: Path,
    question: str | None,
    pages: str | None,
) -> Source:
    s = ctx.settings
    vision_available = ctx.llm.info().vision
    ocr = _ocr_client(ctx)
    ocr_pages = 0
    ocr_regions = 0
    fastpath_pages = 0
    vision_pages = 0
    vision_crops = 0

    with pymupdf.open(path) as doc:
        numbers = parse_pages(pages, doc.page_count)
        src = Source(path, "pdf", f"{path.name} (PDF, {doc.page_count} pages)")
        xfa = doc.xref_get_key(doc.pdf_catalog(), "AcroForm/XFA")[0] != "null"
        if xfa:
            if s.doc_render == "never" or not vision_available:
                raise ToolError(
                    f"{path.name}: XFA content not inspected; visual inspection of static pages "
                    "requires rendering and a vision-capable model. Supply a flattened PDF "
                    "exported from an XFA-capable viewer."
                )
            src.notes.append(
                "XFA form detected: only rendered static pages are inspected; dynamic XFA data "
                "is not inspected and may be missing. Supply a flattened PDF for complete coverage."
            )
        if pages:
            src.notes.append(f"pages {pages} only")

        repeated_xrefs = set() if xfa else collect_repeated_image_xrefs(doc)

        for n in numbers:
            pg = doc[n - 1]
            native = pg.get_text("text").strip()
            if _pdf_placeholder(native):
                raise ToolError(
                    f"{path.name}, page {n}: PDF viewer placeholder detected; document content "
                    "not inspected. Rendering this page would reproduce the placeholder. "
                    "Supply a flattened PDF exported from a viewer that displays the actual form."
                )
            if xfa:
                src.units.append(Unit(f"page {n}", "", render(pg, s.doc_image_px)))
                vision_pages += 1
                continue

            # Stage 1: PyMuPDF structural analysis (tables, non-repeating rasters, non-table vector charts)
            corrupt = text_corruption_ratio(native)
            struct = inspect_pdf_page(pg, repeated_xrefs=repeated_xrefs)

            text = native
            parse_tier = "native_text"
            ocr_conf: float | None = None
            jpeg_bytes: bytes | None = None
            unresolved_rasters: list[BBox] = []

            # Stage 2A: Scanned, sparse, or font-corrupted page -> try full-page local OCR first
            if (len(native) < TEXT_RICH_CHARS or corrupt >= 0.05) and ocr.enabled:
                jpeg_bytes = _render_jpeg_bytes(pg, s.doc_image_px)
                res = ocr.ocr_image(jpeg_bytes, filename=f"{path.stem}_p{n}.jpg")
                if res.ok and (len(res.text) > len(native) or corrupt >= 0.05):
                    text = res.text
                    parse_tier = "ocr_text"
                    ocr_conf = res.confidence
                    corrupt = text_corruption_ratio(text)
                    ocr_pages += 1

            # Stage 2B: Native text-rich page with non-repeating raster figure(s) -> try region OCR first
            elif parse_tier == "native_text" and struct.raster_bboxes:
                ocr_snippets: list[str] = []
                for idx, bbox in enumerate(struct.raster_bboxes, 1):
                    clip = pymupdf.Rect(bbox) & pg.rect
                    if clip.is_empty:
                        continue
                    crop_bytes = _render_jpeg_bytes(pg, s.doc_image_px, clip=clip)
                    resolved_by_ocr = False
                    if ocr.enabled:
                        res = ocr.ocr_image(crop_bytes, filename=f"{path.stem}_p{n}_img{idx}.jpg")
                        if (
                            res.ok
                            and len(res.text.strip()) >= 60
                            and (res.confidence is None or res.confidence >= 0.72)
                            and orphan_token_ratio(res.text) <= 0.28
                            and not detect_colorful_graphic(crop_bytes)
                        ):
                            ocr_snippets.append(res.text.strip())
                            ocr_regions += 1
                            resolved_by_ocr = True
                    if not resolved_by_ocr:
                        unresolved_rasters.append(bbox)
                if ocr_snippets:
                    text = f"{text}\n\n[Embedded image OCR]\n" + "\n\n".join(ocr_snippets)

            # Stage 3: VLM Vision Gate (crop visual region on native pages when localized; else full page)
            decision_reason = "doc_render_always"
            if s.doc_render == "always":
                need_vision = True
            elif s.doc_render == "never":
                need_vision = False
                decision_reason = "doc_render_never"
            else:
                decision = evaluate_vision_gate(
                    text,
                    prompt=question,
                    ocr_confidence=ocr_conf,
                    parse_tier=parse_tier,
                    image_bytes=jpeg_bytes,
                    has_visual_drawings=struct.has_vector_chart or struct.has_raster_figures,
                    has_vector_chart=struct.has_vector_chart,
                    has_unresolved_raster=bool(unresolved_rasters),
                    corruption_ratio=corrupt,
                )
                need_vision = decision.need_vision
                decision_reason = decision.reason

            image: dict[str, Any] | None = None
            if need_vision and vision_available:
                crop_boxes: list[BBox] = []
                if parse_tier == "native_text" and decision_reason in ("vector_chart_detected", "embedded_raster_visual"):
                    if struct.vector_chart_bbox is not None:
                        crop_boxes.append(struct.vector_chart_bbox)
                    crop_boxes.extend(unresolved_rasters)
                if crop_boxes:
                    clip = _padded_union_clip(pg, crop_boxes)
                    page_area = max(pg.rect.width * pg.rect.height, 1.0)
                    if not clip.is_empty and (clip.width * clip.height) < 0.65 * page_area:
                        image = _render_region(pg, clip, s.doc_image_px)
                        vision_crops += 1
                    else:
                        image = render(pg, s.doc_image_px)
                        vision_pages += 1
                else:
                    image = render(pg, s.doc_image_px)
                    vision_pages += 1
            else:
                fastpath_pages += 1

            src.units += [
                Unit(f"page {n}", u.text, image if i == 0 else None)
                for i, u in enumerate(split_text(f"page {n}", text or "[no text layer]"))
            ]

    if ocr_pages or ocr_regions or fastpath_pages or vision_crops:
        src.notes.append(
            f"hybrid pdf: text_fastpath={fastpath_pages}, ocr={ocr_pages}, "
            f"ocr_regions={ocr_regions}, vision_crops={vision_crops}, vision={vision_pages}"
        )

    # Prompt-driven triage on large PDFs when user didn't specify explicit page range
    if question and not pages:
        triaged, note = triage_units(
            src.units,
            question,
            threshold=int(getattr(s, "doc_triage_threshold", 12)),
            top_k=int(getattr(s, "doc_triage_top_k", 10)),
        )
        src.units = triaged
        if note:
            src.notes.append(note)
    return src


def _load_hybrid_image(ctx: ToolContext, path: Path, question: str | None) -> Source:
    s = ctx.settings
    vision_available = ctx.llm.info().vision
    raw = path.read_bytes()
    ocr = _ocr_client(ctx)

    text = ""
    ocr_conf: float | None = None
    parse_tier = "vision_only"
    if ocr.enabled:
        res = ocr.ocr_image(raw, filename=path.name)
        if res.ok:
            text = res.text
            ocr_conf = res.confidence
            parse_tier = "ocr_text"

    decision = evaluate_vision_gate(
        text,
        prompt=question,
        ocr_confidence=ocr_conf,
        parse_tier=parse_tier,
        image_bytes=raw,
    )
    need_vision = decision.need_vision or not text
    if need_vision and not vision_available and not text:
        raise ToolError(
            f"{path.name}: image requires a vision-capable model or an OCR server (doc_ocr_url); "
            f"{ctx.llm.info().id} has vision disabled and no OCR text was extracted."
        )
    image = load_image(raw, path.name, s.doc_image_px) if (need_vision and vision_available) else None
    src = Source(path, "image", f"{path.name} (image)", [Unit("image", text, image)])
    src.notes.append(f"hybrid image: tier={parse_tier}, vision={image is not None} ({decision.reason})")
    return src


def _load_hybrid_xlsx(ctx: ToolContext, path: Path, question: str | None) -> Source:
    """2D sheet-table split only — intentionally ignores embedded images for speed."""
    import openpyxl

    s = ctx.settings
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    src = Source(path, "xlsx", f"{path.name} (Excel, sheets: {', '.join(wb.sheetnames)})")
    try:
        for ws in wb.worksheets:
            rows = [[cell(v) for v in r] for r in ws.iter_rows(values_only=True)]
            units, note = sheet_units(ws.title, rows)
            src.units += units
            if note:
                src.notes.append(note)
    finally:
        wb.close()
    src.notes.append("hybrid excel: 2D cell-table split (embedded images ignored)")
    if question:
        triaged, note = triage_units(
            src.units,
            question,
            threshold=int(getattr(s, "doc_triage_threshold", 12)),
            top_k=int(getattr(s, "doc_triage_top_k", 10)),
        )
        src.units = triaged
        if note:
            src.notes.append(note)
    return src


def load_hybrid_source(
    ctx: ToolContext,
    path: Path,
    *,
    question: str | None = None,
    pages: str | None = None,
) -> Source:
    """Route a document through the isolated hybrid pipeline (PyMuPDF / OCR / 2D Excel / Prompt Triage)."""
    kind = kind_of(path)
    if kind == "pdf":
        return _load_hybrid_pdf(ctx, path, question, pages)
    if kind == "image":
        return _load_hybrid_image(ctx, path, question)
    if kind == "xlsx":
        return _load_hybrid_xlsx(ctx, path, question)
    src = load_source(ctx, path, pages)
    if question:
        s = ctx.settings
        triaged, note = triage_units(
            src.units,
            question,
            threshold=int(getattr(s, "doc_triage_threshold", 12)),
            top_k=int(getattr(s, "doc_triage_top_k", 10)),
        )
        src.units = triaged
        if note:
            src.notes.append(note)
    return src
