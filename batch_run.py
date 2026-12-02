"""
Batch runner for financial document key-value extraction.

Key features:
  - Multi-folder input: pass one or more dataset folders/files via
    `--input-dir dir1 dir2` (or repeat `--input-dir dir1 --input-dir dir2`).
  - Resume-by-default: pointing `--output-dir` to an existing folder skips files
    that already succeeded (`<stem>.csv` exists and not marked error), retrying
    only missing or failed files while updating `run_meta.csv`, `batch_summary.json`,
    `combined_financial_plan.csv`, and the linked `/ui` run in place.
    Pass `--overwrite` (or `--no-skip-existing`) to force re-processing all files.
  - Live telemetry (`run_meta.csv`): updated atomically after every file with
    file size (MB), total pages/sheets, and per-step latencies (parse/ocr/triage/llm/verify)
    so the UI Output Report auto-updates live.

Strict concurrency guarantee:
  `--workers` accepts 1..4 and creates ONE global asyncio.Semaphore(workers) shared
  across all files and all chunked LLM calls.

Usage:
  .venv/bin/python batch_run.py --input-dir dataset extra_docs --output-dir outputs/run1 --name "Kent Chiu" --workers 4
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import glob
import hashlib
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

from solutions.pipeline import EXCEL_EXTS, IMAGE_EXTS, PDF_EXTS, process_document_with_units
from utils import active_llm_model, active_schema_version, load_config, load_extraction_schema
from utils.models import (
    ExtractedRecord,
    deduplicate_and_number,
    parse_numeric_value,
    records_to_csv,
)
from utils.output_report import (
    RUN_META_FILENAME,
    load_meta_csv,
    save_meta_csv,
    utc_now_iso,
)
from utils.run_store import (
    create_run,
    finalize_run,
    get_run,
    resolve_runs_dir,
    save_file_result,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("batch_run")

SUPPORTED_EXTS = PDF_EXTS | IMAGE_EXTS | EXCEL_EXTS


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Batch financial key-value extractor (local Qwen3.8/PaddleOCR or prod7 coordinator)."
    )
    parser.add_argument(
        "--input-dir",
        "--input-dirs",
        dest="input_dirs",
        type=Path,
        nargs="+",
        action="extend",
        default=None,
        help="One or more input dataset directories or file paths (repeatable, e.g. --input-dir dataset extra_docs).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("outputs"),
        help="Directory to write per-document CSVs, combined CSV, run_meta.csv, and batch_summary.json.",
    )
    parser.add_argument(
        "--name",
        type=str,
        default="Client",
        help="Client name recorded in the CSV output.",
    )
    parser.add_argument(
        "--document-type",
        type=str,
        default=None,
        help="Optional document type hint (auto-detected per row if omitted).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        help="Max concurrent LLM calls (allowed range: 1 to 4).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("config.yaml"),
        help="Path to config.yaml.",
    )
    parser.add_argument(
        "--schema-version",
        type=str,
        default=None,
        help="Extraction schema version key from config.yaml (e.g. 'v1_standard' or 'v2_ylp_target').",
    )
    parser.add_argument(
        "--triage-mode",
        type=str,
        choices=["hybrid_llm", "rule"],
        default=None,
        help="Large-PDF page triage mode: 'hybrid_llm' (structural geometry + 1-shot LLM router) or 'rule' (deterministic keywords).",
    )
    parser.add_argument(
        "--pattern",
        type=str,
        default="*",
        help="Optional filename glob filter inside each input directory (applied recursively by default, e.g. '*.pdf').",
    )
    parser.add_argument(
        "--no-recursive",
        dest="recursive",
        action="store_false",
        default=True,
        help="Scan only the top level of each --input-dir instead of recursively scanning nested subfolders.",
    )
    parser.add_argument(
        "--skip-existing",
        dest="skip_existing",
        action="store_true",
        default=True,
        help="Skip files with existing valid output CSV in --output-dir and retry only missing/error files (default).",
    )
    parser.add_argument(
        "--overwrite",
        "--no-skip-existing",
        dest="skip_existing",
        action="store_false",
        help="Re-process all files even if output CSVs already exist in --output-dir.",
    )
    args = parser.parse_args(argv)
    if not args.input_dirs:
        args.input_dirs = [Path("dataset")]
    return args


def _is_ignored_path(path: Path, root: Optional[Path] = None) -> bool:
    """Skip hidden dotfiles/folders (.git, .DS_Store), macOS __MACOSX, and Office lock files (~$*)."""
    try:
        rel_parts = path.relative_to(root).parts if root is not None else (path.name,)
    except ValueError:
        rel_parts = path.parts
    for part in rel_parts:
        if part.startswith(".") or part == "__MACOSX":
            return True
    return path.name.startswith("~$")


def collect_files(
    input_paths: Union[Path, Sequence[Path]],
    pattern: str = "*",
    recursive: bool = True,
) -> List[Path]:
    """
    Collect supported financial documents from one or more input directories, files,
    or glob expressions (e.g. `dataset/*/2026` or `dataset/**/*.pdf`).

    Directories are scanned recursively (`rglob`) by default so multi-layer dataset
    folders are discovered automatically while skipping hidden/temp files.
    """
    paths = [input_paths] if isinstance(input_paths, Path) else list(input_paths)
    collected: List[Path] = []
    seen_resolved: set[Path] = set()

    def _add_file(p: Path, root: Optional[Path] = None) -> None:
        if not p.is_file() or _is_ignored_path(p, root=root):
            return
        if p.suffix.lower() not in SUPPORTED_EXTS:
            return
        res = p.resolve()
        if res not in seen_resolved:
            seen_resolved.add(res)
            collected.append(p)

    def _scan_dir(dir_path: Path) -> None:
        iterator = dir_path.rglob(pattern) if recursive else dir_path.glob(pattern)
        for p in sorted(iterator):
            _add_file(p, root=dir_path)

    for input_path in paths:
        raw_str = str(input_path)
        if glob.has_magic(raw_str):
            matched = sorted(Path(m) for m in glob.glob(raw_str, recursive=True))
            if not matched:
                raise FileNotFoundError(f"Input glob pattern matched no paths: {raw_str}")
            for entry in matched:
                if entry.is_file():
                    _add_file(entry)
                elif entry.is_dir():
                    _scan_dir(entry)
            continue

        if input_path.is_file():
            _add_file(input_path)
            continue
        if not input_path.is_dir():
            raise FileNotFoundError(f"Input path does not exist: {input_path}")
        _scan_dir(input_path)

    return collected


def _load_records_from_csv(csv_path: Path) -> List[ExtractedRecord]:
    """Reload previously extracted records from a per-file CSV when resuming a batch run."""
    records: List[ExtractedRecord] = []
    with csv_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames or "metric_key" not in reader.fieldnames:
            raise ValueError(f"Invalid cached CSV header in {csv_path}")
        for row in reader:
            raw_page = (row.get("page_number") or "").strip()
            try:
                page_num = int(raw_page) if raw_page else None
            except ValueError:
                page_num = None
            raw_num = (row.get("value_numeric") or "").strip()
            try:
                val_num = float(raw_num) if raw_num else parse_numeric_value(row.get("value_raw"))
            except ValueError:
                val_num = parse_numeric_value(row.get("value_raw"))
            raw_conf = (row.get("confidence") or "").strip()
            try:
                conf = max(0.0, min(1.0, float(raw_conf))) if raw_conf else 0.85
            except ValueError:
                conf = 0.85
            records.append(
                ExtractedRecord(
                    client_name=row.get("client_name") or "",
                    source_file=row.get("source_file") or csv_path.name,
                    document_type=row.get("document_type") or "other",
                    section_or_sheet=row.get("section_or_sheet") or "",
                    page_number=page_num,
                    entity_or_ticker=row.get("entity_or_ticker") or "",
                    metric_key=row.get("metric_key") or "",
                    value_raw=row.get("value_raw") or "",
                    value_numeric=val_num,
                    currency=row.get("currency") or "",
                    unit=row.get("unit") or "",
                    as_of_date=row.get("as_of_date") or "",
                    confidence=conf,
                    notes=row.get("notes") or "",
                )
            )
    return records


def _load_previous_batch_summary(output_dir: Path) -> Dict[str, Any]:
    summary_path = output_dir / "batch_summary.json"
    if not summary_path.is_file():
        return {}
    try:
        data = json.loads(summary_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _build_csv_stem_map(files: List[Path]) -> Dict[Path, str]:
    """
    Use `<stem>` when unique across input folders; on collision across nested multi-layer
    directories, climb ancestor folder names (`grandparent__parent__stem`) until unique.
    """
    stem_counts: Dict[str, int] = {}
    for p in files:
        stem_counts[p.stem] = stem_counts.get(p.stem, 0) + 1

    out: Dict[Path, str] = {}
    colliding: List[Path] = []
    for p in files:
        if stem_counts[p.stem] == 1:
            out[p] = p.stem
        else:
            colliding.append(p)

    if not colliding:
        return out

    # Progressively add ancestor folder names (depth 1..4) for colliding stems
    for depth in range(1, 5):
        cand_map: Dict[Path, str] = {}
        cand_counts: Dict[str, int] = {}
        for p in colliding:
            ancestors = [par.name for par in list(p.parents)[:depth] if par.name]
            ancestors.reverse()
            slug = "__".join(ancestors + [p.stem]) if ancestors else p.stem
            cand_map[p] = slug
            cand_counts[slug] = cand_counts.get(slug, 0) + 1
        still_colliding: List[Path] = []
        for p in colliding:
            slug = cand_map[p]
            if cand_counts[slug] == 1 and slug not in out.values():
                out[p] = slug
            else:
                still_colliding.append(p)
        colliding = still_colliding
        if not colliding:
            break

    # Final deterministic hash fallback if two deeply nested paths still share identical last-4 dirs
    for p in colliding:
        h = hashlib.sha1(str(p.resolve()).encode("utf-8")).hexdigest()[:6]
        parent_slug = p.parent.name or "dir"
        out[p] = f"{parent_slug}__{p.stem}__{h}"
    return out


def _file_size_mb(path: Path) -> float:
    try:
        return round(path.stat().st_size / (1024 * 1024), 4)
    except OSError:
        return 0.0


def _infer_kind(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in PDF_EXTS:
        return "pdf"
    if ext in EXCEL_EXTS:
        return "excel"
    if ext in IMAGE_EXTS:
        return "image"
    return ext.lstrip(".") or "unknown"


async def run_batch(
    files: List[Path],
    output_dir: Path,
    client_name: str,
    document_type: Optional[str],
    workers: int,
    config_path: Path,
    skip_existing: bool = True,
    schema_version: Optional[str] = None,
    triage_mode: Optional[str] = None,
) -> dict:
    cfg = load_config(config_path)
    if not (1 <= workers <= cfg.batch.max_workers):
        raise ValueError(f"--workers must be between 1 and {cfg.batch.max_workers}, got {workers}")

    # Evaluate `within_sla` against the configured document SLA (60s), while allowing
    # offline batch runs with `--workers 1..4` to finish queued files up to `per_file_timeout_sec`.
    target_sla_sec = float(cfg.server.sla_timeout_sec)
    cfg.server.sla_timeout_sec = cfg.batch.per_file_timeout_sec
    cfg.llm.request_timeout_sec = cfg.batch.per_file_timeout_sec
    if triage_mode:
        cfg.pdf.triage_mode = triage_mode.strip().lower()
    eff_triage_mode = str(cfg.pdf.get("triage_mode", "hybrid_llm")).strip().lower()

    output_dir.mkdir(parents=True, exist_ok=True)
    runs_dir = resolve_runs_dir(cfg)
    eff_schema_version = active_schema_version(cfg, schema_version=schema_version)
    schema_hash = hashlib.sha256(
        json.dumps(load_extraction_schema(cfg, schema_version=eff_schema_version), sort_keys=True).encode("utf-8")
    ).hexdigest()[:12]

    prev_summary = _load_previous_batch_summary(output_dir) if skip_existing else {}
    prev_reports_by_name: Dict[str, dict] = {
        str(r.get("file")): r
        for r in (prev_summary.get("files") or [])
        if isinstance(r, dict) and r.get("file")
    }
    meta_rows: Dict[str, Dict[str, Any]] = load_meta_csv(output_dir) if skip_existing else {}

    reusing_run = False
    prev_run_id = str(prev_summary.get("run_id") or "").strip()
    if skip_existing and prev_run_id:
        try:
            get_run(runs_dir, prev_run_id)
            run_id = prev_run_id
            reusing_run = True
            logger.info("Resuming existing run %s in %s (skip_existing=True)", run_id, output_dir)
        except (ValueError, FileNotFoundError):
            prev_run_id = ""

    if not reusing_run:
        run_id = create_run(
            runs_dir,
            source="batch",
            client_name=client_name,
            label=f"Batch ({len(files)} files) · {client_name}",
            model=active_llm_model(cfg),
            schema_hash=schema_hash,
            workers=workers,
        )

    csv_stems = _build_csv_stem_map(files)
    # Seed initial `run_meta.csv` so UI live monitor sees queued files immediately
    for p in files:
        existing_meta = meta_rows.get(p.name)
        out_csv = output_dir / f"{csv_stems[p]}.csv"
        prev_rep = prev_reports_by_name.get(p.name)
        is_cached_ok = (
            skip_existing
            and out_csv.is_file()
            and out_csv.stat().st_size > 0
            and (prev_rep is None or prev_rep.get("status") == "ok")
        )
        if not is_cached_ok or existing_meta is None:
            meta_rows[p.name] = {
                "filename": p.name,
                "source_dir": str(p.parent),
                "file_kind": _infer_kind(p),
                "status": "ok" if is_cached_ok else "pending",
                "file_size_mb": _file_size_mb(p),
                "total_pages": existing_meta.get("total_pages", 0) if existing_meta else 0,
                "selected_pages": existing_meta.get("selected_pages", 0) if existing_meta else 0,
                "records_count": existing_meta.get("records_count", 0) if existing_meta else 0,
                "ocr_pages": existing_meta.get("ocr_pages", 0) if existing_meta else 0,
                "llm_calls": existing_meta.get("llm_calls", 0) if existing_meta else 0,
                "parse_sec": existing_meta.get("parse_sec", 0.0) if existing_meta else 0.0,
                "ocr_sec": existing_meta.get("ocr_sec", 0.0) if existing_meta else 0.0,
                "triage_sec": existing_meta.get("triage_sec", 0.0) if existing_meta else 0.0,
                "llm_sec": existing_meta.get("llm_sec", 0.0) if existing_meta else 0.0,
                "verify_sec": existing_meta.get("verify_sec", 0.0) if existing_meta else 0.0,
                "total_latency_sec": existing_meta.get("total_latency_sec", 0.0) if existing_meta else 0.0,
                "within_sla": existing_meta.get("within_sla", True) if existing_meta else True,
                "ungrounded_count": existing_meta.get("ungrounded_count", 0) if existing_meta else 0,
                "mismatch_count": existing_meta.get("mismatch_count", 0) if existing_meta else 0,
                "detected_document_types": existing_meta.get("detected_document_types", "") if existing_meta else "",
                "updated_at": existing_meta.get("updated_at", utc_now_iso()) if existing_meta else utc_now_iso(),
                "error": "",
            }
    save_meta_csv(output_dir, meta_rows)

    # Global LLM concurrency cap across ALL files and ALL chunks
    global_qwen_sem = asyncio.Semaphore(workers)
    # Cap simultaneous file-level tasks as well to bound RAM for large PDFs
    file_sem = asyncio.Semaphore(workers)

    t_start = time.monotonic()
    combined_records: List[ExtractedRecord] = []
    file_reports: List[dict] = []
    skipped_count = 0

    async def _process_one(path: Path) -> None:
        nonlocal skipped_count
        out_csv = output_dir / f"{csv_stems[path]}.csv"
        prev_rep = prev_reports_by_name.get(path.name)

        if (
            skip_existing
            and out_csv.is_file()
            and out_csv.stat().st_size > 0
            and (prev_rep is None or prev_rep.get("status") == "ok")
        ):
            try:
                cached_records = _load_records_from_csv(out_csv)
                combined_records.extend(cached_records)
                skipped_count += 1
                logger.info(
                    "Skip : %s (existing CSV with %d rows -> %s)",
                    path.name,
                    len(cached_records),
                    out_csv.name,
                )
                if prev_rep:
                    report_entry = dict(prev_rep)
                    report_entry["resumed_from_existing"] = True
                else:
                    detected = sorted({r.document_type for r in cached_records if r.document_type})
                    report_entry = {
                        "file": path.name,
                        "status": "ok",
                        "csv_path": str(out_csv),
                        "detected_document_types": detected,
                        "resumed_from_existing": True,
                        "stats": {"records_extracted": len(cached_records)},
                    }
                # Ensure meta row reflects accurate size/count if resuming from a legacy folder
                mr = meta_rows.get(path.name, {})
                if not mr.get("records_count"):
                    st_prev = report_entry.get("stats") if isinstance(report_entry.get("stats"), dict) else {}
                    steps_prev = st_prev.get("step_latencies") if isinstance(st_prev.get("step_latencies"), dict) else {}
                    ver_prev = st_prev.get("verification") if isinstance(st_prev.get("verification"), dict) else {}
                    meta_rows[path.name] = {
                        "filename": path.name,
                        "source_dir": str(path.parent),
                        "file_kind": str(st_prev.get("file_kind") or _infer_kind(path)),
                        "status": "ok",
                        "file_size_mb": _file_size_mb(path),
                        "total_pages": int(st_prev.get("total_pages_or_sheets") or 0),
                        "selected_pages": len(st_prev.get("selected_pages_or_sheets") or []),
                        "records_count": len(cached_records),
                        "ocr_pages": int(st_prev.get("ocr_pages_count") or 0),
                        "llm_calls": int(st_prev.get("llm_calls_count") or 0),
                        "parse_sec": round(float(steps_prev.get("parse_sec") or 0.0), 3),
                        "ocr_sec": round(float(steps_prev.get("ocr_sec") or 0.0), 3),
                        "triage_sec": round(float(steps_prev.get("triage_sec") or 0.0), 3),
                        "llm_sec": round(float(steps_prev.get("llm_sec") or 0.0), 3),
                        "verify_sec": round(float(steps_prev.get("verify_sec") or 0.0), 3),
                        "total_latency_sec": round(float(st_prev.get("elapsed_sec") or 0.0), 3),
                        "within_sla": bool(st_prev.get("within_sla", True)),
                        "ungrounded_count": int(ver_prev.get("ungrounded_count") or 0),
                        "mismatch_count": int(ver_prev.get("mismatch_count") or 0),
                        "detected_document_types": ",".join(report_entry.get("detected_document_types") or []),
                        "updated_at": mr.get("updated_at") or utc_now_iso(),
                        "error": "",
                    }
                    save_meta_csv(output_dir, meta_rows)
                file_reports.append(report_entry)
                return
            except Exception as exc:
                logger.warning("Existing CSV %s unreadable (%s); re-running %s.", out_csv, exc, path.name)

        async with file_sem:
            logger.info("Start: %s", path.name)
            meta_rows[path.name]["status"] = "running"
            meta_rows[path.name]["error"] = ""
            meta_rows[path.name]["updated_at"] = utc_now_iso()
            save_meta_csv(output_dir, meta_rows)

            raw_bytes: Optional[bytes] = None
            t_file_start = time.perf_counter()
            try:
                raw_bytes = path.read_bytes()
                result, csv_text, units = await process_document_with_units(
                    file_bytes=raw_bytes,
                    filename=path.name,
                    client_name=client_name,
                    cfg=cfg,
                    document_type=document_type,
                    llm_semaphore=global_qwen_sem,
                    schema_version=eff_schema_version,
                    triage_mode=eff_triage_mode,
                )
                out_csv.write_text(csv_text, encoding="utf-8")
                save_file_result(
                    runs_dir,
                    run_id,
                    filename=path.name,
                    file_bytes=raw_bytes,
                    result=result,
                    csv_text=csv_text,
                    units=units,
                    replace_existing=reusing_run,
                )

                combined_records.extend(result.records)
                st = result.stats
                st.sla_timeout_sec = target_sla_sec
                st.within_sla = float(st.elapsed_sec) <= target_sla_sec
                steps = st.step_latencies or {}
                ver = st.verification or {}
                meta_rows[path.name] = {
                    "filename": path.name,
                    "source_dir": str(path.parent),
                    "file_kind": st.file_kind,
                    "status": "ok",
                    "file_size_mb": round(len(raw_bytes) / (1024 * 1024), 4),
                    "total_pages": st.total_pages_or_sheets,
                    "selected_pages": len(st.selected_pages_or_sheets),
                    "records_count": st.records_extracted,
                    "ocr_pages": st.ocr_pages_count,
                    "llm_calls": st.llm_calls_count,
                    "parse_sec": round(float(steps.get("parse_sec", 0.0)), 3),
                    "ocr_sec": round(float(steps.get("ocr_sec", 0.0)), 3),
                    "triage_sec": round(float(steps.get("triage_sec", 0.0)), 3),
                    "llm_sec": round(float(steps.get("llm_sec", 0.0)), 3),
                    "verify_sec": round(float(steps.get("verify_sec", 0.0)), 3),
                    "total_latency_sec": round(float(st.elapsed_sec), 3),
                    "within_sla": st.within_sla,
                    "ungrounded_count": int(ver.get("ungrounded_count", 0)),
                    "mismatch_count": int(ver.get("mismatch_count", 0)),
                    "detected_document_types": ",".join(result.detected_document_types),
                    "updated_at": utc_now_iso(),
                    "error": "",
                }
                save_meta_csv(output_dir, meta_rows)

                logger.info(
                    "Done : %s | kind=%s | units=%d (selected=%d) | ocr=%d | llm_calls=%d | rows=%d | %.2fs | sla=%s",
                    path.name,
                    st.file_kind,
                    st.total_pages_or_sheets,
                    len(st.selected_pages_or_sheets),
                    st.ocr_pages_count,
                    st.llm_calls_count,
                    st.records_extracted,
                    st.elapsed_sec,
                    "PASS" if st.within_sla else "OVER",
                )
                file_reports.append(
                    {
                        "file": path.name,
                        "source_dir": str(path.parent),
                        "status": "ok",
                        "csv_path": str(out_csv),
                        "detected_document_types": result.detected_document_types,
                        "stats": st.model_dump(),
                    }
                )
            except Exception as exc:
                logger.exception("Failed: %s", path.name)
                fail_sec = round(time.perf_counter() - t_file_start, 3)
                save_file_result(
                    runs_dir,
                    run_id,
                    filename=path.name,
                    file_bytes=raw_bytes,
                    result=None,
                    error=str(exc),
                    replace_existing=reusing_run,
                )
                meta_rows[path.name] = {
                    "filename": path.name,
                    "source_dir": str(path.parent),
                    "file_kind": _infer_kind(path),
                    "status": "error",
                    "file_size_mb": round(len(raw_bytes) / (1024 * 1024), 4) if raw_bytes is not None else _file_size_mb(path),
                    "total_pages": 0,
                    "selected_pages": 0,
                    "records_count": 0,
                    "ocr_pages": 0,
                    "llm_calls": 0,
                    "parse_sec": 0.0,
                    "ocr_sec": 0.0,
                    "triage_sec": 0.0,
                    "llm_sec": 0.0,
                    "verify_sec": 0.0,
                    "total_latency_sec": fail_sec,
                    "within_sla": False,
                    "ungrounded_count": 0,
                    "mismatch_count": 0,
                    "detected_document_types": "",
                    "updated_at": utc_now_iso(),
                    "error": str(exc),
                }
                save_meta_csv(output_dir, meta_rows)
                file_reports.append(
                    {
                        "file": path.name,
                        "source_dir": str(path.parent),
                        "status": "error",
                        "error": str(exc),
                    }
                )

    await asyncio.gather(*(_process_one(f) for f in files))

    # Write combined deduplicated CSV across the whole batch
    all_deduped = deduplicate_and_number(combined_records)
    combined_csv_path = output_dir / "combined_financial_plan.csv"
    combined_csv_path.write_text(records_to_csv(all_deduped, cfg.csv.columns), encoding="utf-8")
    meta_csv_path = save_meta_csv(output_dir, meta_rows)

    total_elapsed = round(time.monotonic() - t_start, 3)
    finalize_run(runs_dir, run_id, total_elapsed_sec=total_elapsed, workers=workers)
    ui_url = f"http://{cfg.server.host}:{cfg.server.port}/ui?run={run_id}"
    summary = {
        "run_id": run_id,
        "ui_url": ui_url,
        "client_name": client_name,
        "schema_version": eff_schema_version,
        "triage_mode": eff_triage_mode,
        "workers": workers,
        "skip_existing": skip_existing,
        "skipped_existing": skipped_count,
        "total_files": len(files),
        "succeeded": sum(1 for r in file_reports if r["status"] == "ok"),
        "failed": sum(1 for r in file_reports if r["status"] == "error"),
        "total_records": len(all_deduped),
        "total_elapsed_sec": total_elapsed,
        "combined_csv": str(combined_csv_path),
        "meta_csv": str(meta_csv_path),
        "files": file_reports,
    }
    summary_path = output_dir / "batch_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    logger.info(
        "Batch complete: %d/%d succeeded (%d skipped existing, %d failed), %d total rows in %.2fs -> %s (Meta: %s | Review UI: %s)",
        summary["succeeded"],
        summary["total_files"],
        skipped_count,
        summary["failed"],
        summary["total_records"],
        total_elapsed,
        combined_csv_path,
        meta_csv_path,
        ui_url,
    )
    return summary


def main() -> None:
    args = parse_args()
    cfg = load_config(args.config)
    workers = args.workers if args.workers is not None else cfg.batch.default_workers
    if not (1 <= workers <= cfg.batch.max_workers):
        logger.error("--workers must be between 1 and %d (got %d).", cfg.batch.max_workers, workers)
        sys.exit(2)

    files = collect_files(args.input_dirs, args.pattern, recursive=args.recursive)
    if not files:
        logger.error(
            "No supported financial files found in %s (pattern=%s).",
            [str(p) for p in args.input_dirs],
            args.pattern,
        )
        sys.exit(1)

    asyncio.run(
        run_batch(
            files=files,
            output_dir=args.output_dir,
            client_name=args.name,
            document_type=args.document_type,
            workers=workers,
            config_path=args.config,
            skip_existing=args.skip_existing,
            schema_version=args.schema_version,
            triage_mode=args.triage_mode,
        )
    )


if __name__ == "__main__":
    main()
