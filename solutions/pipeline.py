"""
Unified extraction pipeline orchestrating PDF, Image, and Excel financial documents
within the 50-second synchronous API SLA.
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any, List, Optional, Tuple

from solutions.excel_parser import parse_excel_to_units
from solutions.ocr_client import PaddleOCRClient
from solutions.page_triage import build_cross_chunk_pdf_context, extract_and_triage_pdf_pages
from solutions.qwen_client import QwenClient, chunk_units_for_llm
from solutions.table_fastpath import (
    build_residual_units_after_fastpath,
    commit_atomic_table_fastpath,
    emit_records_from_table_mapping,
    extract_candidate_tables,
)
from solutions.verifier import verify_extraction
from solutions.vision_gate import (
    evaluate_image_vision_gate,
    find_units_needing_vision_retry,
)
from utils import ConfigNode, load_extraction_schema
from utils.image_utils import normalize_image_frames
from utils.models import (
    DeadlineBudget,
    ExtractedRecord,
    ExtractionResult,
    PageUnit,
    ProcessingStats,
    deduplicate_and_number,
    normalize_extracted_records,
    records_to_csv,
)

logger = logging.getLogger(__name__)

PDF_EXTS = {".pdf"}
IMAGE_EXTS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".heic",
    ".heif",
    ".webm",
    ".bmp",
    ".tif",
    ".tiff",
    ".gif",
    ".avif",
}
EXCEL_EXTS = {".xlsx", ".xlsm"}


def detect_file_kind(filename: str, content_type: Optional[str] = None) -> str:
    ext = Path(filename).suffix.lower()
    ct = (content_type or "").lower()
    if ext in PDF_EXTS or "pdf" in ct:
        return "pdf"
    if ext in EXCEL_EXTS or "spreadsheet" in ct or "excel" in ct:
        return "excel"
    if ext in IMAGE_EXTS or ct.startswith("image/") or ct == "video/webm":
        return "image"
    raise ValueError(
        f"Unsupported file format '{ext or content_type}'. "
        "Supported: PDF, Images/WebM (JPG, PNG, HEIC, HEIF, WEBP, WEBM, TIFF, BMP, GIF, AVIF), XLSX/XLSM Excel."
    )


async def process_document_with_units(
    file_bytes: bytes,
    filename: str,
    client_name: str,
    cfg: ConfigNode,
    document_type: Optional[str] = None,
    content_type: Optional[str] = None,
    llm_semaphore: Optional[asyncio.Semaphore] = None,
    schema_version: Optional[str] = None,
    triage_mode: Optional[str] = None,
) -> Tuple[ExtractionResult, str, List[PageUnit]]:
    """
    End-to-end financial key-value extraction for one document, also returning
    the extracted PageUnits for run persistence & UI review.
    """
    budget = DeadlineBudget(
        hard_limit_sec=cfg.server.sla_timeout_sec,
        soft_margin_sec=cfg.server.soft_deadline_margin_sec,
    )

    file_kind = detect_file_kind(filename, content_type=content_type)
    schema = load_extraction_schema(cfg, schema_version=schema_version)
    ocr_client = PaddleOCRClient(cfg.paddle_ocr)
    qwen_client = QwenClient(cfg.llm, semaphore=llm_semaphore, schema=schema)

    units: List[PageUnit] = []
    total_units = 0
    used_large_triage = False
    ocr_pages_count = 0
    warnings: List[str] = []
    use_vision = False
    solution_mode = "small_pdf"
    step_latencies: dict[str, float] = {
        "parse_sec": 0.0,
        "ocr_sec": 0.0,
        "triage_sec": 0.0,
        "llm_sec": 0.0,
        "verify_sec": 0.0,
    }

    if file_kind == "pdf":
        pdf_timings: dict[str, Any] = {}
        units, total_units, used_large_triage, ocr_pages_count, pdf_warnings = (
            await extract_and_triage_pdf_pages(
                pdf_bytes=file_bytes,
                cfg=cfg,
                ocr_client=ocr_client,
                budget=budget,
                doc_type_hint=document_type,
                schema=schema,
                filename=filename,
                timings=pdf_timings,
                qwen_client=qwen_client,
                triage_mode=triage_mode,
            )
        )
        step_latencies["parse_sec"] = float(pdf_timings.get("parse_sec", 0.0))
        step_latencies["ocr_sec"] = float(pdf_timings.get("ocr_sec", 0.0))
        step_latencies["triage_sec"] = float(pdf_timings.get("triage_sec", 0.0))
        warnings.extend(pdf_warnings)
        use_vision = cfg.llm.prefer_vision_for_pdf
        solution_mode = "large_pdf_triage" if used_large_triage else "small_pdf"

    elif file_kind == "excel":
        # Excel: cell-only, multi-sheet, no embedded images -> local Qwen3.8 only
        t0 = time.perf_counter()
        units, total_units, xl_warnings = parse_excel_to_units(file_bytes, cfg)
        step_latencies["parse_sec"] = round(time.perf_counter() - t0, 3)
        warnings.extend(xl_warnings)
        use_vision = False
        solution_mode = "excel"

    elif file_kind == "image":
        solution_mode = "image_media"
        # Single- or multi-frame image (HEIC/HEIF, TIFF, GIF, WEBP, JPG, PNG, WebM):
        # clamp each frame <= 1024px -> concurrent PaddleOCR -> Confidence-Gated Vision routing
        t0 = time.perf_counter()
        max_frames = int(cfg.image.get("max_frames", 8))
        frames = normalize_image_frames(
            file_bytes,
            max_dimension=cfg.image.max_dimension,
            jpeg_quality=cfg.image.jpeg_quality,
            filename=filename,
            max_frames=max_frames,
        )
        step_latencies["parse_sec"] = round(time.perf_counter() - t0, 3)

        is_multi_frame = len(frames) > 1
        ocr_details: List[dict[str, Any]] = [{"text": "", "has_scores": False} for _ in frames]
        t_ocr = time.perf_counter()
        try:
            if is_multi_frame:
                batch_payload = [(f"image_{idx + 1}", jb) for idx, (jb, _, _) in enumerate(frames)]
                batch_timeout = min(cfg.paddle_ocr.timeout_sec, max(6.0, budget.remaining_soft * 0.45))
                ocr_map = await ocr_client.ocr_batch(
                    batch_payload,
                    timeout=batch_timeout,
                    chunk_size=max(4, cfg.paddle_ocr.batch_concurrency * 2),
                )
                details_map = await ocr_client.enrich_last_batch_scores(batch_payload, timeout=batch_timeout)
                ocr_details = []
                for idx in range(len(frames)):
                    uid = f"image_{idx + 1}"
                    txt = (ocr_map.get(uid) or "").strip()
                    det = dict(details_map.get(uid) or {})
                    det["text"] = txt
                    ocr_details.append(det)
                ocr_pages_count = len(frames)
            else:
                single_text = await ocr_client.ocr_image(
                    frames[0][0],
                    filename=f"{Path(filename).stem}.jpg",
                    timeout=min(cfg.paddle_ocr.timeout_sec, max(4.0, budget.remaining_soft * 0.4)),
                )
                det = dict(getattr(ocr_client, "last_image_detail", None) or {})
                det["text"] = (single_text or "").strip()
                ocr_details[0] = det
                ocr_pages_count = 1
        except Exception as exc:
            warnings.append(f"PaddleOCR unavailable for image ({exc}); falling back to Qwen3.8 vision.")
            logger.warning("PaddleOCR image OCR failed: %s", exc)
        step_latencies["ocr_sec"] = round(time.perf_counter() - t_ocr, 3)

        units = [
            PageUnit(
                unit_id=f"image_{idx + 1}",
                page_number=idx + 1,
                section_or_sheet=f"Frame {idx + 1}" if is_multi_frame else "Image",
                text=str(ocr_details[idx].get("text") or "").strip(),
                image_jpeg_bytes=jb,
                original_size=orig_sz,
                resized_size=resized_sz,
                ocr_used=bool(str(ocr_details[idx].get("text") or "").strip()),
                parse_tier="paddle_ocr" if str(ocr_details[idx].get("text") or "").strip() else "vision_only",
                signal_score=10.0,
            )
            for idx, (jb, orig_sz, resized_sz) in enumerate(frames)
        ]
        total_units = len(frames)
        use_vision = cfg.llm.vision_for_images or not all(bool(u.text) for u in units)

    all_records: List[ExtractedRecord] = []
    partial_due_to_sla = False
    llm_calls_count = 0
    fastpath_text_image_units: List[PageUnit] = []
    vision_gate_summary: Optional[dict[str, Any]] = None
    table_fastpath_summary: Optional[dict[str, Any]] = None

    t_llm_start = time.perf_counter()

    # Lever #1: Homogeneous Table Header-Mapper + Python Row Emitter (Excel & optionally digital PDFs)
    llm_input_units: List[PageUnit] = list(units)
    tf_cfg = cfg.llm.get("table_fastpath") or {}
    tf_apply_to = {str(x).strip().lower() for x in (tf_cfg.get("apply_to") or ["excel"])}
    if file_kind in tf_apply_to and not use_vision and bool(tf_cfg.get("enabled", False)) and units:
        cand_tables, rejected_tables = extract_candidate_tables(
            units,
            min_rows=int(tf_cfg.get("min_rows", 8)),
            max_tables=int(tf_cfg.get("max_tables", 12)),
        )
        accepted_tables = []
        fastpath_rec_count = 0
        llm_rejected_tables: List[str] = []
        if cand_tables and budget.has_soft_budget(min_needed_sec=5.0):
            llm_calls_count += 1
            try:
                mappings = await qwen_client.map_table_headers(
                    tables=cand_tables,
                    budget=budget,
                    doc_type_hint=document_type,
                    max_tokens=int(tf_cfg.get("max_tokens", 640)),
                    timeout_sec=float(tf_cfg.get("timeout_sec", 16.0)),
                )
            except Exception as exc:
                mappings = {}
                warnings.append(f"Table header fastpath fallback ({exc}); running full LLM extraction.")
                logger.warning("Table header mapping failed for %s: %s", filename, exc)

            emitted_by_id: dict[str, List[ExtractedRecord]] = {}
            for tb in cand_tables:
                m = mappings.get(tb.table_id)
                emitted_by_id[tb.table_id] = emit_records_from_table_mapping(
                    table=tb,
                    mapping=m or {},
                    client_name=client_name,
                    source_file=filename,
                    schema=schema,
                    doc_type_hint=document_type,
                )

            accepted_tables, committed_recs, llm_rejected_tables = commit_atomic_table_fastpath(
                cand_tables,
                emitted_by_id,
            )
            if committed_recs:
                all_records.extend(committed_recs)
                fastpath_rec_count = len(committed_recs)

            if accepted_tables:
                llm_input_units = build_residual_units_after_fastpath(units, accepted_tables)
                residual_ids = {u.unit_id for u in llm_input_units}
                for tb in accepted_tables:
                    src_u = units[tb.unit_idx]
                    src_u.parse_tier = (
                        "table_header_fastpath+llm"
                        if src_u.unit_id in residual_ids
                        else "table_header_fastpath"
                    )

        if cand_tables or rejected_tables:
            table_fastpath_summary = {
                "enabled": True,
                "candidate_tables": len(cand_tables),
                "accepted_tables": len(accepted_tables),
                "emitted_records": fastpath_rec_count,
                "llm_rejected_tables": llm_rejected_tables,
                "gate_rejected_count": len(rejected_tables),
                "residual_units_for_llm": len(llm_input_units),
            }

    # Build chunk jobs: [(chunk_units, chunk_use_vision)]
    chunk_jobs: List[Tuple[List[PageUnit], bool]] = []
    if file_kind == "image":
        raw_mode = str(cfg.llm.get("image_vision_mode", "confidence_gated")).strip().lower()
        effective_mode = "off" if not cfg.llm.vision_for_images else raw_mode
        if effective_mode not in ("confidence_gated", "always", "off"):
            effective_mode = "confidence_gated"
        gate_cfg = cfg.llm.get("vision_gate") or {}

        vision_units: List[PageUnit] = []
        frame_decisions: List[dict[str, Any]] = []
        for idx, unit in enumerate(units):
            if effective_mode == "always":
                unit.parse_tier = "paddle_ocr_vision" if unit.text else "vision_only"
                vision_units.append(unit)
                frame_decisions.append({"unit_id": unit.unit_id, "vision": True, "reason": "mode_always"})
            elif effective_mode == "off":
                if unit.text:
                    unit.parse_tier = "ocr_text_fastpath"
                    fastpath_text_image_units.append(unit)
                    frame_decisions.append({"unit_id": unit.unit_id, "vision": False, "reason": "mode_off"})
                else:
                    unit.parse_tier = "vision_only"
                    vision_units.append(unit)
                    frame_decisions.append({"unit_id": unit.unit_id, "vision": True, "reason": "empty_ocr"})
            else:
                decision = evaluate_image_vision_gate(unit, ocr_details[idx], gate_cfg=gate_cfg)
                if decision.need_vision:
                    unit.parse_tier = "paddle_ocr_vision" if unit.text else "vision_only"
                    vision_units.append(unit)
                else:
                    unit.parse_tier = "ocr_text_fastpath"
                    fastpath_text_image_units.append(unit)
                frame_decisions.append(
                    {
                        "unit_id": unit.unit_id,
                        "vision": decision.need_vision,
                        "reason": decision.reason,
                        "avg_score": decision.metrics.get("avg_score"),
                        "chars": decision.metrics.get("char_count"),
                    }
                )

        if fastpath_text_image_units:
            for ch in chunk_units_for_llm(
                fastpath_text_image_units,
                pages_per_call=cfg.llm.pages_per_call,
                max_chars_per_call=cfg.llm.max_chars_per_call,
                use_vision=False,
                sparse_max_pages_per_call=int(cfg.llm.get("sparse_max_pages_per_call", 12)),
                sparse_max_chars_per_call=int(cfg.llm.get("sparse_max_chars_per_call", 22000)),
                sparse_numeric_threshold=int(cfg.llm.get("sparse_numeric_threshold", 30)),
                max_numeric_tokens_per_call=int(cfg.llm.get("max_numeric_tokens_per_call", 300)),
            ):
                chunk_jobs.append((ch, False))
        if vision_units:
            for ch in chunk_units_for_llm(
                vision_units,
                pages_per_call=cfg.llm.pages_per_call,
                max_chars_per_call=cfg.llm.max_chars_per_call,
                use_vision=True,
                sparse_max_pages_per_call=int(cfg.llm.get("sparse_max_pages_per_call", 12)),
                sparse_max_chars_per_call=int(cfg.llm.get("sparse_max_chars_per_call", 22000)),
                sparse_numeric_threshold=int(cfg.llm.get("sparse_numeric_threshold", 30)),
                max_numeric_tokens_per_call=int(cfg.llm.get("max_numeric_tokens_per_call", 300)),
            ):
                chunk_jobs.append((ch, True))

        vision_gate_summary = {
            "mode": effective_mode,
            "fastpath_frames": len(fastpath_text_image_units),
            "vision_frames": len(vision_units),
            "fallback_retries": 0,
            "decisions": frame_decisions,
        }
    else:
        # Density-aware chunking for PDF / Excel residual units
        for ch in chunk_units_for_llm(
            llm_input_units,
            pages_per_call=cfg.llm.pages_per_call,
            max_chars_per_call=cfg.llm.max_chars_per_call,
            use_vision=use_vision,
            sparse_max_pages_per_call=int(cfg.llm.get("sparse_max_pages_per_call", 12)),
            sparse_max_chars_per_call=int(cfg.llm.get("sparse_max_chars_per_call", 22000)),
            sparse_numeric_threshold=int(cfg.llm.get("sparse_numeric_threshold", 30)),
            max_numeric_tokens_per_call=int(cfg.llm.get("max_numeric_tokens_per_call", 300)),
        ):
            chunk_jobs.append((ch, use_vision))

    async def _run_chunk(
        chunk_idx: int,
        chunk: List[PageUnit],
        chunk_vision: bool,
        carry_context: str = "",
    ) -> List[ExtractedRecord]:
        nonlocal llm_calls_count, partial_due_to_sla
        if not budget.has_soft_budget(min_needed_sec=2.0):
            partial_due_to_sla = True
            return []
        llm_calls_count += 1
        try:
            extra_kwargs = {"carry_context": carry_context} if carry_context else {}
            return await qwen_client.extract_chunk(
                chunk=chunk,
                client_name=client_name,
                source_file=filename,
                doc_type_hint=document_type,
                use_vision=chunk_vision,
                budget=budget,
                solution_mode=solution_mode,
                **extra_kwargs,
            )
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            warnings.append(f"LLM chunk {chunk_idx + 1}/{len(chunk_jobs)} error: {err_msg}")
            logger.warning("LLM chunk %d failed for %s: %s", chunk_idx + 1, filename, err_msg)
            return []

    if chunk_jobs:
        # PDF-only cross-chunk context carry-over when consecutive pages split across LLM chunks
        chunk_carries: List[str] = [""] * len(chunk_jobs)
        if file_kind == "pdf" and len(chunk_jobs) > 1:
            for c_i in range(1, len(chunk_jobs)):
                prev_ch = chunk_jobs[c_i - 1][0]
                curr_ch = chunk_jobs[c_i][0]
                if prev_ch and curr_ch:
                    chunk_carries[c_i] = build_cross_chunk_pdf_context(prev_ch[-1], curr_ch[0])

        # Execute chunks concurrently under the shared semaphore + hard SLA wait_for guard
        tasks = [
            asyncio.create_task(_run_chunk(i, ch, vis, chunk_carries[i]))
            for i, (ch, vis) in enumerate(chunk_jobs)
        ]
        wait_limit = max(2.0, budget.remaining_hard - 1.0)
        done, pending = await asyncio.wait(tasks, timeout=wait_limit)

        for t in done:
            try:
                all_records.extend(t.result())
            except Exception as exc:
                warnings.append(f"Chunk task exception: {exc}")

        if pending:
            partial_due_to_sla = True
            warnings.append(
                f"SLA deadline reached ({cfg.server.sla_timeout_sec}s): cancelled {len(pending)} pending LLM chunk(s) "
                "and returned extracted records gathered so far."
            )
            for p in pending:
                p.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
    step_latencies["llm_sec"] = round(time.perf_counter() - t_llm_start, 3)

    t_verify_start = time.perf_counter()
    deduped = deduplicate_and_number(normalize_extracted_records(all_records, schema=schema))
    deduped, verification = verify_extraction(deduped, units)

    # Lever #2 Gate 3 Safety Net: targeted VLM vision retry ONLY for flagged OCR-fastpath image frames
    gate_cfg = cfg.llm.get("vision_gate") or {}
    if (
        file_kind == "image"
        and vision_gate_summary is not None
        and vision_gate_summary.get("mode") == "confidence_gated"
        and fastpath_text_image_units
        and bool(gate_cfg.get("enable_fallback_retry", True))
        and cfg.llm.vision_for_images
        and budget.has_soft_budget(min_needed_sec=6.0)
    ):
        flagged_units = find_units_needing_vision_retry(
            fastpath_text_image_units,
            deduped,
            verification=verification,
            max_ungrounded_ratio=float(gate_cfg.get("max_ungrounded_ratio", 0.30)),
        )
        if flagged_units:
            t_retry = time.perf_counter()
            retry_chunks = chunk_units_for_llm(
                flagged_units,
                pages_per_call=cfg.llm.pages_per_call,
                max_chars_per_call=cfg.llm.max_chars_per_call,
                use_vision=True,
            )
            retry_records: List[ExtractedRecord] = []
            for r_idx, r_ch in enumerate(retry_chunks):
                if not budget.has_soft_budget(min_needed_sec=4.0):
                    break
                retry_records.extend(await _run_chunk(r_idx, r_ch, True))

            step_latencies["llm_sec"] = round(step_latencies["llm_sec"] + (time.perf_counter() - t_retry), 3)
            if retry_records:
                flagged_pages = {int(u.page_number or 1) for u in flagged_units}
                kept = [r for r in all_records if int(r.page_number or 1) not in flagged_pages]
                all_records = kept + retry_records
                for fu in flagged_units:
                    fu.parse_tier = "vision_fallback_retry"
                deduped = deduplicate_and_number(normalize_extracted_records(all_records, schema=schema))
                deduped, verification = verify_extraction(deduped, units)
                if vision_gate_summary is not None:
                    vision_gate_summary["fallback_retries"] = len(flagged_units)

    if vision_gate_summary is not None:
        verification["vision_gate"] = vision_gate_summary
    if table_fastpath_summary is not None:
        verification["table_fastpath"] = table_fastpath_summary

    for chk in verification.get("checks") or []:
        if chk.get("status") == "mismatch":
            warnings.append(f"Verification mismatch [{chk['name']}]: {chk['detail']}")
    if verification.get("ungrounded_count", 0) > 0:
        warnings.append(
            f"Verification: {verification['ungrounded_count']} record(s) not verbatim-grounded in source text."
        )

    detected_types = sorted({r.document_type for r in deduped if r.document_type})
    step_latencies["verify_sec"] = round(time.perf_counter() - t_verify_start, 3)
    elapsed = round(budget.elapsed, 3)
    step_latencies["total_sec"] = elapsed

    tier_counts: dict[str, int] = {}
    for u in units:
        if u.parse_tier:
            tier_counts[u.parse_tier] = tier_counts.get(u.parse_tier, 0) + 1

    stats = ProcessingStats(
        file_kind=file_kind,
        total_pages_or_sheets=total_units,
        selected_pages_or_sheets=[u.section_or_sheet for u in units],
        used_large_pdf_triage=used_large_triage,
        ocr_pages_count=ocr_pages_count,
        llm_calls_count=llm_calls_count,
        records_extracted=len(deduped),
        file_size_bytes=len(file_bytes),
        table_tiers=tier_counts,
        step_latencies=step_latencies,
        elapsed_sec=elapsed,
        sla_timeout_sec=cfg.server.sla_timeout_sec,
        within_sla=elapsed <= cfg.server.sla_timeout_sec,
        partial_due_to_sla=partial_due_to_sla,
        warnings=warnings,
        verification=verification,
    )

    result = ExtractionResult(
        client_name=client_name,
        source_file=filename,
        requested_document_type=document_type,
        detected_document_types=detected_types,
        records=deduped,
        stats=stats,
    )
    csv_text = records_to_csv(deduped, cfg.csv.columns)
    return result, csv_text, units


async def process_document(
    file_bytes: bytes,
    filename: str,
    client_name: str,
    cfg: ConfigNode,
    document_type: Optional[str] = None,
    content_type: Optional[str] = None,
    llm_semaphore: Optional[asyncio.Semaphore] = None,
    schema_version: Optional[str] = None,
    triage_mode: Optional[str] = None,
) -> Tuple[ExtractionResult, str]:
    """Backwards-compatible wrapper returning `(ExtractionResult, csv_text)`."""
    result, csv_text, _ = await process_document_with_units(
        file_bytes=file_bytes,
        filename=filename,
        client_name=client_name,
        cfg=cfg,
        document_type=document_type,
        content_type=content_type,
        llm_semaphore=llm_semaphore,
        schema_version=schema_version,
        triage_mode=triage_mode,
    )
    return result, csv_text
