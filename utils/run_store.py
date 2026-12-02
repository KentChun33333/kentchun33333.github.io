"""
Persistent run storage, source preview rendering, human labeling, and golden-eval export.

Layout under `<runs_dir>/<run_id>/`:
  manifest.json                  # Run metadata + per-file status summary
  files/<file_id>/
    source.<ext>                 # Original input document bytes (immutable)
    extracted.json               # Immutable raw ExtractionResult + unit text previews
    extracted.csv                # Immutable raw model CSV
    labels.json                  # Human review status, file labels, and row edits/additions
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import fitz  # PyMuPDF
from openpyxl import load_workbook

from utils import PROJECT_ROOT
from utils.image_utils import normalize_image_bytes, normalize_image_frames
from utils.models import (
    ExtractedRecord,
    ExtractionResult,
    PageUnit,
    deduplicate_and_number,
    normalize_doc_type,
    parse_numeric_value,
    records_to_csv,
)

VALID_LABEL_STATUSES = ("pending", "approved", "needs_fix", "rejected")
DEFAULT_ISSUE_TAGS = (
    "missed_row",
    "hallucination",
    "wrong_value",
    "wrong_currency",
    "wrong_doc_type",
    "triage_missed_page",
    "ocr_typo",
    "duplicate_row",
)

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _atomic_write_json(path: Path, data: Any) -> None:
    _atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False))


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def resolve_runs_dir(cfg: Any = None, runs_dir: Optional[Path] = None) -> Path:
    if runs_dir is not None:
        return Path(runs_dir).resolve()
    rel = "runs"
    if cfg is not None and "runs" in cfg and "dir" in cfg["runs"]:
        rel = str(cfg["runs"]["dir"])
    p = Path(rel)
    return (p if p.is_absolute() else PROJECT_ROOT / p).resolve()


def _safe_run_dir(runs_dir: Path, run_id: str) -> Path:
    if not _SAFE_ID_RE.fullmatch(run_id or ""):
        raise ValueError(f"Invalid run_id: {run_id!r}")
    root = runs_dir.resolve()
    target = (root / run_id).resolve()
    if not target.is_relative_to(root) or target == root:
        raise ValueError(f"Unsafe run path: {run_id!r}")
    return target


def _safe_file_dir(runs_dir: Path, run_id: str, file_id: str) -> Path:
    run_dir = _safe_run_dir(runs_dir, run_id)
    if not _SAFE_ID_RE.fullmatch(file_id or ""):
        raise ValueError(f"Invalid file_id: {file_id!r}")
    files_root = (run_dir / "files").resolve()
    target = (files_root / file_id).resolve()
    if not target.is_relative_to(files_root) or target == files_root:
        raise ValueError(f"Unsafe file path: {file_id!r}")
    return target


def _make_file_id(filename: str, existing_ids: set[str]) -> str:
    stem = _SLUG_RE.sub("-", Path(filename).stem).strip("-.").lower()[:48] or "file"
    cand = stem
    idx = 2
    while cand in existing_ids:
        cand = f"{stem}-{idx}"
        idx += 1
    return cand


def _default_labels(detected_doc_types: List[str]) -> Dict[str, Any]:
    return {
        "status": "pending",
        "ground_truth_document_types": list(detected_doc_types),
        "issue_tags": [],
        "reviewer_note": "",
        "row_edits": {},          # str(record_id) -> {field: new_val}
        "deleted_record_ids": [], # [int, ...]
        "added_rows": [],         # [{...record fields...}, ...]
        "updated_at": None,
    }


def create_run(
    runs_dir: Path,
    *,
    source: str = "ui",
    client_name: str = "Client",
    label: str = "",
    model: str = "",
    schema_hash: str = "",
    workers: int = 1,
) -> str:
    """Initialize a new persistent run directory and return its `run_id`."""
    ts = time.strftime("%Y%m%d-%H%M%S")
    run_id = f"{ts}-{uuid.uuid4().hex[:6]}"
    run_dir = _safe_run_dir(runs_dir, run_id)
    (run_dir / "files").mkdir(parents=True, exist_ok=True)
    manifest = {
        "run_id": run_id,
        "created_at": _utc_now_iso(),
        "updated_at": _utc_now_iso(),
        "source": source,
        "client_name": client_name,
        "label": label or f"{source.upper()} · {client_name}",
        "model": model,
        "schema_hash": schema_hash,
        "workers": workers,
        "total_elapsed_sec": 0.0,
        "files": [],
    }
    _atomic_write_json(run_dir / "manifest.json", manifest)
    return run_id


def save_file_result(
    runs_dir: Path,
    run_id: str,
    *,
    filename: str,
    file_bytes: Optional[bytes],
    result: Optional[ExtractionResult],
    csv_text: str = "",
    units: Optional[List[PageUnit]] = None,
    error: Optional[str] = None,
    replace_existing: bool = False,
) -> Dict[str, Any]:
    """Persist one file's source bytes, raw extraction result, and initial empty labels."""
    run_dir = _safe_run_dir(runs_dir, run_id)
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Run not found: {run_id}")
    manifest = _read_json(manifest_path)

    manifest_files = manifest.setdefault("files", [])
    replace_idx: Optional[int] = None
    if replace_existing:
        for idx, existing in enumerate(manifest_files):
            if existing.get("filename") == filename:
                replace_idx = idx
                break

    if replace_idx is not None:
        file_id = manifest_files[replace_idx]["file_id"]
    else:
        existing_ids = {f["file_id"] for f in manifest_files}
        file_id = _make_file_id(filename, existing_ids)
    fdir = _safe_file_dir(runs_dir, run_id, file_id)
    fdir.mkdir(parents=True, exist_ok=True)

    ext = Path(filename).suffix.lower() or ".bin"
    source_name = f"source{ext}"
    file_sha256 = ""
    file_size = 0
    if file_bytes is not None:
        (fdir / source_name).write_bytes(file_bytes)
        file_sha256 = hashlib.sha256(file_bytes).hexdigest()
        file_size = len(file_bytes)

    unit_previews: List[Dict[str, Any]] = []
    if units:
        for u in units:
            unit_previews.append(
                {
                    "unit_id": u.unit_id,
                    "page_number": u.page_number,
                    "section_or_sheet": u.section_or_sheet,
                    "ocr_used": u.ocr_used,
                    "parse_tier": u.parse_tier,
                    "signal_score": round(float(u.signal_score or 0.0), 2),
                    "matched_signals": list(u.matched_signals or []),
                    "text": (u.text or "")[:12000],
                }
            )

    detected_types = list(result.detected_document_types) if result else []
    stats_dump = result.stats.model_dump() if result else {}
    extracted_payload = {
        "file_id": file_id,
        "filename": filename,
        "source_name": source_name if file_bytes is not None else "",
        "file_sha256": file_sha256,
        "file_size": file_size,
        "status": "ok" if (result is not None and not error) else "error",
        "error": error,
        "result": result.model_dump() if result is not None else None,
        "units": unit_previews,
    }
    _atomic_write_json(fdir / "extracted.json", extracted_payload)
    if csv_text:
        _atomic_write_text(fdir / "extracted.csv", csv_text)

    labels = _default_labels(detected_types)
    _atomic_write_json(fdir / "labels.json", labels)

    verification = stats_dump.get("verification") or {}
    entry = {
        "file_id": file_id,
        "filename": filename,
        "file_kind": stats_dump.get("file_kind", Path(filename).suffix.lower().lstrip(".") or "unknown"),
        "file_sha256": file_sha256[:16],
        "file_size": file_size,
        "extract_status": extracted_payload["status"],
        "error": error,
        "records_count": int(stats_dump.get("records_extracted", 0)),
        "total_units": int(stats_dump.get("total_pages_or_sheets", 0)),
        "selected_units": len(stats_dump.get("selected_pages_or_sheets") or []),
        "elapsed_sec": float(stats_dump.get("elapsed_sec", 0.0)),
        "within_sla": bool(stats_dump.get("within_sla", True)),
        "detected_document_types": detected_types,
        "ungrounded_count": int(verification.get("ungrounded_count", 0)),
        "mismatch_count": int(verification.get("mismatch_count", 0)),
        "avg_confidence": float(verification.get("avg_confidence", 0.0)),
        "label_status": labels["status"],
        "issue_tags": [],
    }
    if replace_idx is not None:
        manifest_files[replace_idx] = entry
    else:
        manifest_files.append(entry)
    manifest["updated_at"] = _utc_now_iso()
    _atomic_write_json(manifest_path, manifest)
    return entry


def finalize_run(
    runs_dir: Path,
    run_id: str,
    *,
    total_elapsed_sec: Optional[float] = None,
    workers: Optional[int] = None,
) -> Dict[str, Any]:
    run_dir = _safe_run_dir(runs_dir, run_id)
    manifest_path = run_dir / "manifest.json"
    manifest = _read_json(manifest_path)
    if total_elapsed_sec is not None:
        manifest["total_elapsed_sec"] = round(float(total_elapsed_sec), 3)
    if workers is not None:
        manifest["workers"] = int(workers)
    manifest["updated_at"] = _utc_now_iso()
    _atomic_write_json(manifest_path, manifest)
    return _enrich_manifest(run_dir, manifest)


def _enrich_manifest(run_dir: Path, manifest: Dict[str, Any]) -> Dict[str, Any]:
    """Attach live label counts computed from per-file labels.json."""
    counts = {s: 0 for s in VALID_LABEL_STATUSES}
    total_records = 0
    total_flagged = 0
    enriched_files = []
    for f in manifest.get("files", []):
        fcopy = dict(f)
        lbl_path = run_dir / "files" / f["file_id"] / "labels.json"
        if lbl_path.is_file():
            try:
                lbl = _read_json(lbl_path)
                fcopy["label_status"] = lbl.get("status", "pending")
                fcopy["issue_tags"] = lbl.get("issue_tags", [])
                fcopy["ground_truth_document_types"] = lbl.get(
                    "ground_truth_document_types", f.get("detected_document_types", [])
                )
                fcopy["edits_count"] = (
                    len(lbl.get("row_edits") or {})
                    + len(lbl.get("deleted_record_ids") or [])
                    + len(lbl.get("added_rows") or [])
                )
            except Exception:
                pass
        st = fcopy.get("label_status", "pending")
        if st not in counts:
            st = "pending"
        counts[st] += 1
        total_records += int(fcopy.get("records_count", 0))
        if fcopy.get("ungrounded_count", 0) > 0 or fcopy.get("mismatch_count", 0) > 0:
            total_flagged += 1
        enriched_files.append(fcopy)

    out = dict(manifest)
    out["files"] = enriched_files
    out["file_count"] = len(enriched_files)
    out["total_records"] = total_records
    out["flagged_files"] = total_flagged
    out["label_counts"] = counts
    out["reviewed_count"] = len(enriched_files) - counts["pending"]
    return out


def list_runs(runs_dir: Path) -> List[Dict[str, Any]]:
    root = runs_dir.resolve()
    if not root.is_dir():
        return []
    runs: List[Dict[str, Any]] = []
    for d in sorted(root.iterdir(), key=lambda p: p.name, reverse=True):
        mpath = d / "manifest.json"
        if not d.is_dir() or not mpath.is_file():
            continue
        try:
            manifest = _read_json(mpath)
            summary = _enrich_manifest(d, manifest)
            summary.pop("files", None)
            runs.append(summary)
        except Exception:
            continue
    return runs


def get_run(runs_dir: Path, run_id: str) -> Dict[str, Any]:
    run_dir = _safe_run_dir(runs_dir, run_id)
    mpath = run_dir / "manifest.json"
    if not mpath.is_file():
        raise FileNotFoundError(f"Run not found: {run_id}")
    return _enrich_manifest(run_dir, _read_json(mpath))


def delete_run(runs_dir: Path, run_id: str) -> None:
    run_dir = _safe_run_dir(runs_dir, run_id)
    if not run_dir.is_dir():
        raise FileNotFoundError(f"Run not found: {run_id}")
    shutil.rmtree(run_dir)


def effective_records(
    raw_records: List[Dict[str, Any]],
    labels: Dict[str, Any],
    *,
    include_deleted: bool = True,
) -> List[Dict[str, Any]]:
    """
    Merge immutable raw model records with human `labels` edits/deletions/additions.
    Each returned row carries `_state` ("unchanged" | "edited" | "deleted" | "added")
    and `_raw` (original field values before human edits, when edited).
    """
    row_edits: Dict[str, Dict[str, Any]] = labels.get("row_edits") or {}
    deleted_ids = {int(x) for x in (labels.get("deleted_record_ids") or []) if str(x).isdigit()}
    added_rows: List[Dict[str, Any]] = labels.get("added_rows") or []

    merged: List[Dict[str, Any]] = []
    for raw in raw_records:
        rid = int(raw.get("record_id", 0))
        row = dict(raw)
        if rid in deleted_ids:
            if include_deleted:
                row["_state"] = "deleted"
                row["_raw"] = dict(raw)
                merged.append(row)
            continue

        edits = row_edits.get(str(rid))
        if isinstance(edits, dict) and edits:
            orig_diff: Dict[str, Any] = {}
            for k, v in edits.items():
                if k in row and row[k] != v:
                    orig_diff[k] = row[k]
                    row[k] = v
            if "value_raw" in orig_diff and "value_numeric" not in edits:
                row["value_numeric"] = parse_numeric_value(row["value_raw"])
            if "document_type" in orig_diff:
                row["document_type"] = normalize_doc_type(str(row["document_type"]))
            row["_state"] = "edited" if orig_diff else "unchanged"
            if orig_diff:
                row["_raw"] = orig_diff
        else:
            row["_state"] = "unchanged"
        merged.append(row)

    next_id = max((int(r.get("record_id", 0)) for r in raw_records), default=0) + 1
    for idx, add in enumerate(added_rows):
        if not isinstance(add, dict):
            continue
        rec = dict(add)
        rec.setdefault("record_id", next_id + idx)
        rec["document_type"] = normalize_doc_type(str(rec.get("document_type") or "other"))
        if rec.get("value_numeric") is None and rec.get("value_raw"):
            rec["value_numeric"] = parse_numeric_value(rec["value_raw"])
        rec.setdefault("confidence", 1.0)
        rec["_state"] = "added"
        rec["_added_index"] = idx
        merged.append(rec)

    return merged


def _build_preview_meta(fdir: Path, extracted: Dict[str, Any]) -> Dict[str, Any]:
    source_name = extracted.get("source_name") or ""
    source_path = fdir / source_name if source_name else None
    result = extracted.get("result") or {}
    stats = result.get("stats") or {}
    file_kind = stats.get("file_kind") or ""
    units = extracted.get("units") or []

    selected_pages = {
        int(u["page_number"]): u
        for u in units
        if u.get("page_number") is not None
    }

    if file_kind == "pdf" and source_path and source_path.is_file():
        total_pages = int(stats.get("total_pages_or_sheets") or 0)
        if total_pages <= 0:
            try:
                with fitz.open(source_path) as doc:
                    total_pages = len(doc)
            except Exception:
                total_pages = len(units)
        pages_meta = []
        for pno in range(1, total_pages + 1):
            u = selected_pages.get(pno)
            pages_meta.append(
                {
                    "page_number": pno,
                    "selected": u is not None,
                    "ocr_used": bool(u["ocr_used"]) if u else False,
                    "parse_tier": u.get("parse_tier", "") if u else "",
                    "signal_score": u.get("signal_score", 0.0) if u else 0.0,
                    "matched_signals": u.get("matched_signals", []) if u else [],
                }
            )
        return {
            "kind": "pdf",
            "total_pages": total_pages,
            "pages": pages_meta,
            "has_source": True,
        }

    if file_kind == "excel" and source_path and source_path.is_file():
        return {
            "kind": "excel",
            "sheets": [u.get("section_or_sheet", "") for u in units],
            "has_source": True,
        }

    if file_kind == "image" and source_path and source_path.is_file():
        total_frames = max(1, int(stats.get("total_pages_or_sheets") or len(units) or 1))
        pages_meta = [
            {
                "page_number": pno,
                "selected": True,
                "ocr_used": bool(selected_pages.get(pno, {}).get("ocr_used", False)),
                "parse_tier": selected_pages.get(pno, {}).get("parse_tier", ""),
                "signal_score": selected_pages.get(pno, {}).get("signal_score", 0.0),
                "matched_signals": selected_pages.get(pno, {}).get("matched_signals", []),
            }
            for pno in range(1, total_frames + 1)
        ]
        return {
            "kind": "image",
            "total_pages": total_frames,
            "pages": pages_meta,
            "has_source": True,
        }

    return {"kind": file_kind or "unknown", "has_source": bool(source_path and source_path.is_file())}


def get_file_detail(runs_dir: Path, run_id: str, file_id: str) -> Dict[str, Any]:
    fdir = _safe_file_dir(runs_dir, run_id, file_id)
    epath = fdir / "extracted.json"
    if not epath.is_file():
        raise FileNotFoundError(f"File {file_id!r} not found in run {run_id!r}")
    extracted = _read_json(epath)
    lpath = fdir / "labels.json"
    detected = (extracted.get("result") or {}).get("detected_document_types") or []
    labels = _read_json(lpath) if lpath.is_file() else _default_labels(detected)
    raw_records = (extracted.get("result") or {}).get("records") or []
    return {
        "run_id": run_id,
        "file_id": file_id,
        "filename": extracted.get("filename", file_id),
        "status": extracted.get("status", "ok"),
        "error": extracted.get("error"),
        "file_sha256": extracted.get("file_sha256", ""),
        "file_size": extracted.get("file_size", 0),
        "result": extracted.get("result"),
        "units": extracted.get("units") or [],
        "labels": labels,
        "effective_records": effective_records(raw_records, labels, include_deleted=True),
        "preview": _build_preview_meta(fdir, extracted),
    }


def save_file_labels(
    runs_dir: Path,
    run_id: str,
    file_id: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    """Validate and atomically save human review labels and row edits for one file."""
    fdir = _safe_file_dir(runs_dir, run_id, file_id)
    epath = fdir / "extracted.json"
    if not epath.is_file():
        raise FileNotFoundError(f"File {file_id!r} not found in run {run_id!r}")
    extracted = _read_json(epath)
    detected = (extracted.get("result") or {}).get("detected_document_types") or []
    lpath = fdir / "labels.json"
    current = _read_json(lpath) if lpath.is_file() else _default_labels(detected)

    status = str(payload.get("status", current.get("status", "pending"))).strip().lower()
    if status not in VALID_LABEL_STATUSES:
        raise ValueError(f"Invalid label status {status!r}; expected one of {VALID_LABEL_STATUSES}")

    gt_types = payload.get("ground_truth_document_types", current.get("ground_truth_document_types", detected))
    if not isinstance(gt_types, list):
        raise ValueError("ground_truth_document_types must be a list")
    clean_gt = sorted({normalize_doc_type(str(t)) for t in gt_types if str(t).strip()})

    issue_tags = payload.get("issue_tags", current.get("issue_tags", []))
    if not isinstance(issue_tags, list):
        raise ValueError("issue_tags must be a list")
    clean_tags = sorted({str(t).strip().lower() for t in issue_tags if str(t).strip()})

    reviewer_note = str(payload.get("reviewer_note", current.get("reviewer_note", "")) or "")[:4000]

    row_edits = payload.get("row_edits", current.get("row_edits", {}))
    if not isinstance(row_edits, dict):
        raise ValueError("row_edits must be a mapping of record_id -> field edits")

    deleted_ids = payload.get("deleted_record_ids", current.get("deleted_record_ids", []))
    if not isinstance(deleted_ids, list):
        raise ValueError("deleted_record_ids must be a list of record IDs")
    clean_deleted = sorted({int(x) for x in deleted_ids if str(x).isdigit()})

    added_rows = payload.get("added_rows", current.get("added_rows", []))
    if not isinstance(added_rows, list):
        raise ValueError("added_rows must be a list of row objects")

    updated = {
        "status": status,
        "ground_truth_document_types": clean_gt,
        "issue_tags": clean_tags,
        "reviewer_note": reviewer_note,
        "row_edits": row_edits,
        "deleted_record_ids": clean_deleted,
        "added_rows": added_rows,
        "updated_at": _utc_now_iso(),
    }
    _atomic_write_json(lpath, updated)

    # Refresh manifest timestamp & cached status
    run_dir = _safe_run_dir(runs_dir, run_id)
    mpath = run_dir / "manifest.json"
    if mpath.is_file():
        manifest = _read_json(mpath)
        for f in manifest.get("files", []):
            if f.get("file_id") == file_id:
                f["label_status"] = status
                f["issue_tags"] = clean_tags
        manifest["updated_at"] = _utc_now_iso()
        _atomic_write_json(mpath, manifest)

    return get_file_detail(runs_dir, run_id, file_id)


def get_source_file_path(runs_dir: Path, run_id: str, file_id: str) -> Tuple[Path, str]:
    fdir = _safe_file_dir(runs_dir, run_id, file_id)
    extracted = _read_json(fdir / "extracted.json")
    source_name = extracted.get("source_name") or ""
    if not source_name:
        raise FileNotFoundError(f"Source file not stored for {file_id}")
    path = (fdir / source_name).resolve()
    if not path.is_relative_to(fdir.resolve()) or not path.is_file():
        raise FileNotFoundError(f"Source file missing for {file_id}")
    return path, str(extracted.get("filename") or source_name)


def render_pdf_page_png(source_path: Path, page_number: int, max_dim: int = 1800) -> bytes:
    """Render one PDF page (1-indexed) to crisp high-DPI PNG bytes for zoomable browser preview."""
    with fitz.open(source_path) as doc:
        if page_number < 1 or page_number > len(doc):
            raise ValueError(f"Page {page_number} out of range (1..{len(doc)})")
        page = doc.load_page(page_number - 1)
        rect = page.rect
        longest = max(rect.width, rect.height, 1.0)
        scale = min(2.8, max(1.0, max_dim / longest))
        pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
        return pix.tobytes("png")


def render_image_preview_jpeg(
    source_path: Path,
    filename: str,
    max_dim: int = 1800,
    page_number: int = 1,
) -> bytes:
    """Normalize any supported image (single or multi-frame HEIC/TIFF/GIF) or WebM keyframe into browser-safe JPEG."""
    raw = source_path.read_bytes()
    if page_number <= 1:
        jpeg_bytes, _, _ = normalize_image_bytes(
            raw,
            max_dimension=max_dim,
            jpeg_quality=88,
            filename=filename,
        )
        return jpeg_bytes
    frames = normalize_image_frames(
        raw,
        max_dimension=max_dim,
        jpeg_quality=88,
        filename=filename,
        max_frames=max(8, page_number),
    )
    if page_number < 1 or page_number > len(frames):
        raise ValueError(f"Frame {page_number} out of range (1..{len(frames)})")
    return frames[page_number - 1][0]


def render_excel_preview(source_path: Path, max_rows: int = 200, max_cols: int = 24) -> Dict[str, Any]:
    """Return structured sheet tables for lightweight HTML table rendering in the UI."""
    wb = load_workbook(filename=io.BytesIO(source_path.read_bytes()), data_only=True, read_only=True)
    sheets: List[Dict[str, Any]] = []
    try:
        for name in wb.sheetnames:
            ws = wb[name]
            rows: List[List[str]] = []
            truncated = False
            for r_idx, raw_row in enumerate(ws.iter_rows(values_only=True)):
                if r_idx >= max_rows:
                    truncated = True
                    break
                cells = ["" if v is None else str(v) for v in list(raw_row)[:max_cols]]
                while cells and cells[-1] == "":
                    cells.pop()
                if cells:
                    rows.append(cells)
            max_len = max((len(r) for r in rows), default=0)
            padded = [r + [""] * (max_len - len(r)) for r in rows]
            sheets.append(
                {
                    "name": name,
                    "row_count": len(padded),
                    "col_count": max_len,
                    "truncated": truncated,
                    "rows": padded,
                }
            )
    finally:
        wb.close()
    return {"sheets": sheets}


def export_run_csv(
    runs_dir: Path,
    run_id: str,
    *,
    columns: List[str],
    approved_only: bool = False,
) -> str:
    """Export effective (human-edited + added, excluding deleted) records across a run to CSV."""
    run = get_run(runs_dir, run_id)
    collected: List[ExtractedRecord] = []
    for f in run.get("files", []):
        if approved_only and f.get("label_status") != "approved":
            continue
        detail = get_file_detail(runs_dir, run_id, f["file_id"])
        eff = effective_records(
            (detail.get("result") or {}).get("records") or [],
            detail.get("labels") or {},
            include_deleted=False,
        )
        client_name = (detail.get("result") or {}).get("client_name") or run.get("client_name") or ""
        source_file = detail.get("filename") or f["filename"]
        for row in eff:
            clean = {k: v for k, v in row.items() if not k.startswith("_")}
            clean.setdefault("client_name", client_name)
            clean.setdefault("source_file", source_file)
            collected.append(ExtractedRecord(**clean))
    deduped = deduplicate_and_number(collected)
    return records_to_csv(deduped, columns)


def export_golden_jsonl(
    runs_dir: Path,
    run_id: str,
    *,
    approved_only: bool = False,
) -> str:
    """Export labeled files as a Golden Evaluation JSONL dataset (raw vs human-verified)."""
    run = get_run(runs_dir, run_id)
    lines: List[str] = []
    for f in run.get("files", []):
        if approved_only and f.get("label_status") != "approved":
            continue
        detail = get_file_detail(runs_dir, run_id, f["file_id"])
        raw_records = (detail.get("result") or {}).get("records") or []
        labels = detail.get("labels") or {}
        verified = [
            {k: v for k, v in r.items() if not k.startswith("_")}
            for r in effective_records(raw_records, labels, include_deleted=False)
        ]
        item = {
            "run_id": run_id,
            "file_id": f["file_id"],
            "source_file": detail.get("filename"),
            "file_sha256": detail.get("file_sha256"),
            "label_status": labels.get("status", "pending"),
            "ground_truth_document_types": labels.get("ground_truth_document_types", []),
            "detected_document_types": (detail.get("result") or {}).get("detected_document_types", []),
            "issue_tags": labels.get("issue_tags", []),
            "reviewer_note": labels.get("reviewer_note", ""),
            "raw_records_count": len(raw_records),
            "verified_records_count": len(verified),
            "edits_count": len(labels.get("row_edits") or {}),
            "deleted_count": len(labels.get("deleted_record_ids") or []),
            "added_count": len(labels.get("added_rows") or []),
            "raw_records": raw_records,
            "verified_records": verified,
        }
        lines.append(json.dumps(item, ensure_ascii=False))
    return "\n".join(lines) + ("\n" if lines else "")
