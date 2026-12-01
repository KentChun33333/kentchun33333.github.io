"""
Batch output folder metadata (`run_meta.csv`), folder discovery, and report aggregation
for live UI status auto-updates and latency scatter charts.
"""

from __future__ import annotations

import csv
import io
import json
import math
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from utils import PROJECT_ROOT

RUN_META_FILENAME = "run_meta.csv"
FEEDBACK_SUBDIR = "feedback"
_FEEDBACK_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")

RUN_META_COLUMNS: List[str] = [
    "filename",
    "source_dir",
    "file_kind",
    "status",
    "file_size_mb",
    "total_pages",
    "selected_pages",
    "records_count",
    "ocr_pages",
    "llm_calls",
    "parse_sec",
    "ocr_sec",
    "triage_sec",
    "llm_sec",
    "verify_sec",
    "total_latency_sec",
    "within_sla",
    "ungrounded_count",
    "mismatch_count",
    "detected_document_types",
    "updated_at",
    "error",
]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _to_float(val: Any, default: float = 0.0) -> float:
    try:
        if val in (None, ""):
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def _to_int(val: Any, default: int = 0) -> int:
    try:
        if val in (None, ""):
            return default
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _to_bool(val: Any, default: bool = True) -> bool:
    if isinstance(val, bool):
        return val
    if val in (None, ""):
        return default
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def resolve_outputs_root(cfg: Any = None, outputs_root: Optional[Path] = None) -> Path:
    if outputs_root is not None:
        return Path(outputs_root).resolve()
    rel = "outputs"
    if cfg is not None and "batch" in cfg and "output_dir" in cfg["batch"]:
        rel = str(cfg["batch"]["output_dir"])
    p = Path(rel)
    return (p if p.is_absolute() else PROJECT_ROOT / p).resolve()


def resolve_output_folder(outputs_root: Path, folder: str) -> Path:
    """Safely resolve a folder relative to `outputs_root` (or relative to `PROJECT_ROOT`)."""
    raw = (folder or "").strip()
    if not raw or raw == ".":
        return outputs_root.resolve()
    if ".." in Path(raw).parts:
        raise ValueError(f"Unsafe output folder path: {folder!r}")

    cand = Path(raw)
    if cand.is_absolute():
        resolved = cand.resolve()
        if not (resolved.is_relative_to(outputs_root.resolve()) or resolved.is_relative_to(PROJECT_ROOT.resolve())):
            raise ValueError(f"Output folder must stay inside workspace: {folder!r}")
        return resolved

    under_out = (outputs_root / cand).resolve()
    if under_out.is_relative_to(outputs_root.resolve()) and under_out.is_dir():
        return under_out

    under_proj = (PROJECT_ROOT / cand).resolve()
    if under_proj.is_relative_to(PROJECT_ROOT.resolve()) and under_proj.is_dir():
        return under_proj

    # Default location under outputs_root (caller may raise FileNotFoundError)
    if not under_out.is_relative_to(outputs_root.resolve()):
        raise ValueError(f"Unsafe output folder path: {folder!r}")
    return under_out


def load_meta_csv(output_dir: Path) -> Dict[str, Dict[str, Any]]:
    """Load `run_meta.csv` keyed by `filename`."""
    meta_path = output_dir / RUN_META_FILENAME
    if not meta_path.is_file():
        return {}
    rows: Dict[str, Dict[str, Any]] = {}
    with meta_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for raw in reader:
            fn = (raw.get("filename") or "").strip()
            if not fn:
                continue
            rows[fn] = {
                "filename": fn,
                "source_dir": (raw.get("source_dir") or "").strip(),
                "file_kind": (raw.get("file_kind") or "").strip(),
                "status": (raw.get("status") or "ok").strip(),
                "file_size_mb": round(_to_float(raw.get("file_size_mb")), 4),
                "total_pages": _to_int(raw.get("total_pages")),
                "selected_pages": _to_int(raw.get("selected_pages")),
                "records_count": _to_int(raw.get("records_count")),
                "ocr_pages": _to_int(raw.get("ocr_pages")),
                "llm_calls": _to_int(raw.get("llm_calls")),
                "parse_sec": round(_to_float(raw.get("parse_sec")), 3),
                "ocr_sec": round(_to_float(raw.get("ocr_sec")), 3),
                "triage_sec": round(_to_float(raw.get("triage_sec")), 3),
                "llm_sec": round(_to_float(raw.get("llm_sec")), 3),
                "verify_sec": round(_to_float(raw.get("verify_sec")), 3),
                "total_latency_sec": round(_to_float(raw.get("total_latency_sec")), 3),
                "within_sla": _to_bool(raw.get("within_sla"), True),
                "ungrounded_count": _to_int(raw.get("ungrounded_count")),
                "mismatch_count": _to_int(raw.get("mismatch_count")),
                "detected_document_types": (raw.get("detected_document_types") or "").strip(),
                "updated_at": (raw.get("updated_at") or "").strip(),
                "error": (raw.get("error") or "").strip(),
            }
    return rows


def save_meta_csv(output_dir: Path, rows_by_name: Dict[str, Dict[str, Any]]) -> Path:
    """Atomically write `<output_dir>/run_meta.csv` sorted by filename."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=RUN_META_COLUMNS, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for fn in sorted(rows_by_name):
        row = dict(rows_by_name[fn])
        row.setdefault("filename", fn)
        writer.writerow(row)
    meta_path = output_dir / RUN_META_FILENAME
    _atomic_write_text(meta_path, buf.getvalue())
    return meta_path


def _is_batch_folder(path: Path) -> bool:
    if not path.is_dir():
        return False
    if (path / RUN_META_FILENAME).is_file() or (path / "batch_summary.json").is_file():
        return True
    return any(path.glob("*.csv"))


def _read_json_safe(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _rows_from_legacy_summary(
    folder_dir: Path,
    summary: Dict[str, Any],
    runs_dir: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Fallback report builder for older output folders that predate `run_meta.csv`."""
    manifest_sizes: Dict[str, int] = {}
    run_id = str(summary.get("run_id") or "").strip()
    if run_id and runs_dir is not None:
        m = _read_json_safe(runs_dir / run_id / "manifest.json")
        for entry in m.get("files") or []:
            if isinstance(entry, dict) and entry.get("filename"):
                manifest_sizes[str(entry["filename"])] = int(entry.get("file_size") or 0)

    out: List[Dict[str, Any]] = []
    updated_iso = datetime.fromtimestamp(
        (folder_dir / "batch_summary.json").stat().st_mtime, tz=timezone.utc
    ).strftime("%Y-%m-%dT%H:%M:%SZ") if (folder_dir / "batch_summary.json").is_file() else utc_now_iso()

    for item in summary.get("files") or []:
        if not isinstance(item, dict) or not item.get("file"):
            continue
        fn = str(item["file"])
        st = item.get("stats") if isinstance(item.get("stats"), dict) else {}
        steps = st.get("step_latencies") if isinstance(st.get("step_latencies"), dict) else {}
        ver = st.get("verification") if isinstance(st.get("verification"), dict) else {}
        fsize = int(st.get("file_size_bytes") or manifest_sizes.get(fn) or 0)
        if fsize == 0:
            ds_cand = PROJECT_ROOT / "dataset" / fn
            if ds_cand.is_file():
                fsize = ds_cand.stat().st_size

        total_sec = round(_to_float(st.get("elapsed_sec")), 3)
        parse_s = round(_to_float(steps.get("parse_sec")), 3)
        ocr_s = round(_to_float(steps.get("ocr_sec")), 3)
        triage_s = round(_to_float(steps.get("triage_sec")), 3)
        llm_s = round(_to_float(steps.get("llm_sec")), 3)
        verify_s = round(_to_float(steps.get("verify_sec")), 3)

        out.append(
            {
                "filename": fn,
                "source_dir": "",
                "file_kind": str(st.get("file_kind") or Path(fn).suffix.lower().lstrip(".") or "unknown"),
                "status": str(item.get("status") or "ok"),
                "file_size_mb": round(fsize / (1024 * 1024), 4),
                "total_pages": _to_int(st.get("total_pages_or_sheets")),
                "selected_pages": len(st.get("selected_pages_or_sheets") or []),
                "records_count": _to_int(st.get("records_extracted")),
                "ocr_pages": _to_int(st.get("ocr_pages_count")),
                "llm_calls": _to_int(st.get("llm_calls_count")),
                "parse_sec": parse_s,
                "ocr_sec": ocr_s,
                "triage_sec": triage_s,
                "llm_sec": llm_s,
                "verify_sec": verify_s,
                "total_latency_sec": total_sec,
                "within_sla": _to_bool(st.get("within_sla"), True),
                "ungrounded_count": _to_int(ver.get("ungrounded_count")),
                "mismatch_count": _to_int(ver.get("mismatch_count")),
                "detected_document_types": ",".join(item.get("detected_document_types") or []),
                "updated_at": updated_iso,
                "error": str(item.get("error") or ""),
            }
        )
    out.sort(key=lambda r: r["filename"])
    return out


def _percentile(sorted_vals: List[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(math.ceil((pct / 100.0) * len(sorted_vals))) - 1))
    return round(sorted_vals[idx], 3)


_IGNORED_SCAN_DIRS = {
    ".git",
    ".venv",
    "__pycache__",
    "node_modules",
    "runs",
    "dataset",
    "solutions",
    "utils",
    "scripts",
    "tests",
    "ui",
    "doc",
    FEEDBACK_SUBDIR,
}


def _scan_output_dirs(base: Path, max_depth: int, require_manifest: bool = False) -> List[Path]:
    found: List[Path] = []
    if not base.is_dir():
        return found

    def _walk(cur: Path, depth: int) -> None:
        if require_manifest:
            if (cur / RUN_META_FILENAME).is_file() or (cur / "batch_summary.json").is_file():
                found.append(cur)
        elif _is_batch_folder(cur):
            found.append(cur)
        if depth >= max_depth:
            return
        try:
            children = sorted(cur.iterdir())
        except OSError:
            return
        for child in children:
            if not child.is_dir() or child.name.startswith(".") or child.name in _IGNORED_SCAN_DIRS:
                continue
            _walk(child, depth + 1)

    _walk(base, 0)
    return found


def list_output_folders(outputs_root: Path, runs_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Discover all potential batch output folders under `outputs_root` (and workspace) sorted by newest first."""
    root = outputs_root.resolve()
    candidates: List[Path] = []
    seen: set[Path] = set()

    def _add(p: Path) -> None:
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            candidates.append(rp)

    for p in _scan_output_dirs(root, max_depth=3, require_manifest=False):
        _add(p)

    # Also discover sibling batch output folders elsewhere in workspace (when root lives inside PROJECT_ROOT)
    proj = PROJECT_ROOT.resolve()
    if root.is_relative_to(proj):
        for p in _scan_output_dirs(proj, max_depth=2, require_manifest=True):
            _add(p)

    folders: List[Dict[str, Any]] = []
    for fdir in candidates:
        if fdir == root:
            rel = "."
            label = f"{root.name} (root)"
        elif fdir.is_relative_to(root):
            rel = str(fdir.relative_to(root))
            label = rel
        elif fdir.is_relative_to(proj):
            rel = str(fdir.relative_to(proj))
            label = rel
        else:
            rel = str(fdir)
            label = fdir.name

        meta_path = fdir / RUN_META_FILENAME
        summary_path = fdir / "batch_summary.json"
        summary = _read_json_safe(summary_path)

        if meta_path.is_file():
            rows = list(load_meta_csv(fdir).values())
            mtime = meta_path.stat().st_mtime
        elif summary:
            rows = _rows_from_legacy_summary(fdir, summary, runs_dir=runs_dir)
            mtime = summary_path.stat().st_mtime
        else:
            csv_files = [p for p in fdir.glob("*.csv") if p.name not in ("combined_financial_plan.csv", RUN_META_FILENAME)]
            rows = [{"status": "ok"} for _ in csv_files]
            mtime = max((p.stat().st_mtime for p in csv_files), default=fdir.stat().st_mtime)

        ok_cnt = sum(1 for r in rows if r.get("status") == "ok")
        err_cnt = sum(1 for r in rows if r.get("status") == "error")
        run_cnt = sum(1 for r in rows if r.get("status") in ("running", "pending"))
        updated_at = datetime.fromtimestamp(mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        folders.append(
            {
                "folder": rel,
                "label": label,
                "abs_path": str(fdir),
                "has_meta_csv": meta_path.is_file(),
                "run_id": str(summary.get("run_id") or ""),
                "total_files": len(rows),
                "succeeded": ok_cnt,
                "failed": err_cnt,
                "running": run_cnt,
                "updated_at": updated_at,
                "_mtime": mtime,
            }
        )

    folders.sort(key=lambda x: x["_mtime"], reverse=True)
    for item in folders:
        item.pop("_mtime", None)
    return folders


def get_output_folder_report(
    outputs_root: Path,
    folder: str,
    runs_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Build live report payload for a selected batch output folder."""
    fdir = resolve_output_folder(outputs_root, folder)
    if not fdir.is_dir():
        raise FileNotFoundError(f"Output folder not found: {folder}")

    meta_path = fdir / RUN_META_FILENAME
    summary = _read_json_safe(fdir / "batch_summary.json")

    if meta_path.is_file():
        rows = sorted(load_meta_csv(fdir).values(), key=lambda r: r["filename"])
        source = "run_meta.csv"
        updated_at = datetime.fromtimestamp(meta_path.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    elif summary:
        rows = _rows_from_legacy_summary(fdir, summary, runs_dir=runs_dir)
        source = "batch_summary.json"
        updated_at = datetime.fromtimestamp((fdir / "batch_summary.json").stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        rows = []
        source = "empty"
        updated_at = utc_now_iso()

    completed = [r for r in rows if r.get("status") == "ok"]
    latencies = sorted(_to_float(r.get("total_latency_sec")) for r in completed if _to_float(r.get("total_latency_sec")) > 0)

    def _avg(field: str) -> float:
        if not completed:
            return 0.0
        return round(sum(_to_float(r.get(field)) for r in completed) / len(completed), 3)

    rel_label = folder if folder else fdir.name
    return {
        "folder": rel_label,
        "abs_path": str(fdir),
        "source": source,
        "has_meta_csv": meta_path.is_file(),
        "run_id": str(summary.get("run_id") or ""),
        "updated_at": updated_at,
        "summary": {
            "total_files": len(rows),
            "succeeded": len(completed),
            "failed": sum(1 for r in rows if r.get("status") == "error"),
            "running": sum(1 for r in rows if r.get("status") in ("running", "pending")),
            "total_records": sum(_to_int(r.get("records_count")) for r in completed),
            "avg_latency_sec": round(sum(latencies) / len(latencies), 3) if latencies else 0.0,
            "p95_latency_sec": _percentile(latencies, 95.0),
            "avg_file_size_mb": round(_avg("file_size_mb"), 4),
            "avg_total_pages": round(_avg("total_pages"), 2),
            "avg_steps": {
                "parse_sec": _avg("parse_sec"),
                "ocr_sec": _avg("ocr_sec"),
                "triage_sec": _avg("triage_sec"),
                "llm_sec": _avg("llm_sec"),
                "verify_sec": _avg("verify_sec"),
            },
        },
        "rows": rows,
    }


def save_feedback_entry(
    outputs_root: Path,
    *,
    feedback: str,
    filename: str = "",
    run_id: str = "",
    file_id: str = "",
    page_number: Optional[int] = None,
    has_output_on_page: Optional[bool] = None,
    page_rows_count: int = 0,
    total_rows_count: int = 0,
) -> Dict[str, Any]:
    """Save a reviewer finding to `<outputs_root>/feedback/<timestamp>_<stem>.json`."""
    clean_text = (feedback or "").strip()
    if not clean_text:
        raise ValueError("Feedback text must not be empty.")

    fb_dir = outputs_root.resolve() / FEEDBACK_SUBDIR
    fb_dir.mkdir(parents=True, exist_ok=True)

    ts_local = time.strftime("%Y%m%d-%H%M%S")
    stem = _FEEDBACK_SLUG_RE.sub("-", Path(filename or "general").stem).strip("-.").lower()[:48] or "general"
    out_name = f"{ts_local}_{stem}_{uuid.uuid4().hex[:4]}.json"
    out_path = fb_dir / out_name

    entry: Dict[str, Any] = {
        "id": out_path.stem,
        "timestamp": utc_now_iso(),
        "local_timestamp": ts_local,
        "run_id": (run_id or "").strip(),
        "file_id": (file_id or "").strip(),
        "filename": (filename or "").strip(),
        "page_number": page_number,
        "has_output_on_page": has_output_on_page,
        "page_rows_count": int(page_rows_count or 0),
        "total_rows_count": int(total_rows_count or 0),
        "feedback": clean_text,
        "saved_file": f"{outputs_root.name}/{FEEDBACK_SUBDIR}/{out_name}",
    }
    _atomic_write_text(out_path, json.dumps(entry, indent=2, ensure_ascii=False))
    return entry


def list_feedback_entries(
    outputs_root: Path,
    *,
    filename: Optional[str] = None,
    run_id: Optional[str] = None,
    limit: int = 30,
) -> List[Dict[str, Any]]:
    """Return saved feedback entries from `<outputs_root>/feedback/` newest-first."""
    fb_dir = outputs_root.resolve() / FEEDBACK_SUBDIR
    if not fb_dir.is_dir():
        return []
    items: List[Dict[str, Any]] = []
    for p in sorted(fb_dir.glob("*.json"), reverse=True):
        data = _read_json_safe(p)
        if not data:
            continue
        if filename and data.get("filename") != filename:
            continue
        if run_id and data.get("run_id") != run_id:
            continue
        items.append(data)
        if len(items) >= limit:
            break
    return items
