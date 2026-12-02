"""
Synchronous Financial Document Key-Value Extraction API (<60s SLA) + Review & Labeling UI.

Endpoints:
  GET  /                                      - Redirects to /ui
  GET  /ui                                    - Minimalist 3-pane Review & Labeling Workbench
  GET  /health                                - Service & local dependency status (Qwen3.8 + PaddleOCR)
  GET  /schema                                - Active YAML extraction schema
  GET  /prompts                               - Live compiled Qwen3.8 prompt preview
  POST /extract                               - Upload (name, file, optional document_type) -> CSV (or JSON via ?format=json)
  POST /extract/json                          - Same upload, always returns JSON payload including `csv`, `records`, `stats`
  GET  /api/runs                              - List persisted runs with review progress
  GET  /api/runs/{run_id}                     - Run manifest + file queue
  POST /api/runs/upload                       - Upload 1..N files to run extraction & save to a new (or existing) run
  GET  /api/runs/{run_id}/files/{file_id}     - Raw extraction + human labels + effective rows + preview metadata
  PUT  /api/runs/{run_id}/files/{file_id}/labels - Save file-level verdict, ground-truth types, tags, notes & row edits
  GET  /api/runs/{run_id}/files/{file_id}/source - Serve raw source document
  GET  /api/runs/{run_id}/files/{file_id}/preview - Render PDF page PNG, normalized image JPEG, or Excel JSON tables
  GET  /api/runs/{run_id}/export/csv          - Export verified/effective CSV (?approved_only=true|false)
  GET  /api/runs/{run_id}/export/golden       - Export Golden Eval JSONL (?approved_only=true|false)
  DELETE /api/runs/{run_id}                   - Delete a persisted run

Run:
  .venv/bin/python app.py
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
import os
import time
from pathlib import Path
from typing import Any, List, Literal, Optional

import uvicorn
from fastapi import Body, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from solutions.ocr_client import PaddleOCRClient
from solutions.pipeline import process_document_with_units
from solutions.qwen_client import QwenClient, build_system_prompt
from utils import (
    PROJECT_ROOT,
    active_llm_model,
    active_schema_version,
    list_schema_versions,
    load_config,
    load_extraction_schema,
    resolve_schema_path,
)
from utils.models import VALID_DOC_TYPES
from utils.output_report import (
    RUN_META_FILENAME,
    get_output_folder_report,
    list_feedback_entries,
    list_output_folders,
    resolve_output_folder,
    resolve_outputs_root,
    save_feedback_entry,
)
from utils.run_store import (
    DEFAULT_ISSUE_TAGS,
    VALID_LABEL_STATUSES,
    create_run,
    delete_run,
    export_golden_jsonl,
    export_run_csv,
    finalize_run,
    get_file_detail,
    get_run,
    get_source_file_path,
    list_runs,
    render_excel_preview,
    render_image_preview_jpeg,
    render_pdf_page_png,
    resolve_runs_dir,
    save_file_labels,
    save_file_result,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("financial_plan_api")

cfg = load_config()
# Shared global semaphore capping simultaneous Qwen3.8 calls across requests
GLOBAL_LLM_SEMAPHORE = asyncio.Semaphore(cfg.llm.max_concurrent_calls)
UI_INDEX_PATH = PROJECT_ROOT / "ui" / "index.html"
UI_ASSETS_DIR = PROJECT_ROOT / "ui" / "assets"


class NoCacheStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope):
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "no-store"
        return resp


app = FastAPI(
    title="your-finanical-plan Extraction API & Labeling UI",
    description=(
        "Synchronous financial key-value extraction backend powered exclusively by local Qwen3.8 "
        "and self-hosted local PaddleOCR, with built-in run persistence, deterministic verification, "
        "and a 3-pane human review & labeling UI."
    ),
    version="1.1.0",
)

if UI_ASSETS_DIR.is_dir():
    app.mount("/ui/assets", NoCacheStaticFiles(directory=str(UI_ASSETS_DIR)), name="ui-assets")


def _runs_dir() -> Path:
    return resolve_runs_dir(cfg)


def _outputs_root() -> Path:
    return resolve_outputs_root(cfg)


def _schema_hash(schema_version: Optional[str] = None) -> str:
    return hashlib.sha256(
        json.dumps(load_extraction_schema(cfg, schema_version=schema_version), sort_keys=True).encode("utf-8")
    ).hexdigest()[:12]


def _resolve_proxy_prefix(request: Request) -> str:
    """Resolve optional reverse-proxy subpath prefix from X-Forwarded-Prefix or ASGI root_path."""
    raw = (
        request.headers.get("x-forwarded-prefix")
        or request.scope.get("root_path")
        or os.environ.get("ROOT_PATH", "")
        or ""
    ).strip()
    if not raw or raw == "/":
        return ""
    if not raw.startswith("/"):
        raw = "/" + raw
    return raw.rstrip("/")


def _render_ui_html(request: Request) -> HTMLResponse:
    if not UI_INDEX_PATH.is_file():
        raise HTTPException(status_code=404, detail="UI bundle ui/index.html not found.")
    html = UI_INDEX_PATH.read_text(encoding="utf-8")
    prefix = _resolve_proxy_prefix(request)
    if prefix:
        # Inject explicit app-base meta & prefix static assets when behind a subpath proxy forwarding X-Forwarded-Prefix
        html = html.replace(
            "<head>",
            f'<head>\n  <meta name="app-base" content="{prefix}" />',
            1,
        )
        html = html.replace('href="ui/assets/', f'href="{prefix}/ui/assets/')
        html = html.replace('src="ui/assets/', f'src="{prefix}/ui/assets/')
    return HTMLResponse(content=html, headers={"Cache-Control": "no-store"})


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def serve_root_ui(request: Request):
    """Serve UI directly at `/` so subpath reverse proxies (e.g. proxy.sh) never lose their prefix on redirect."""
    return _render_ui_html(request)


@app.get("/ui", response_class=HTMLResponse, include_in_schema=False)
async def serve_ui(request: Request):
    return _render_ui_html(request)


@app.get("/ui/", include_in_schema=False)
async def serve_ui_trailing_slash():
    """Normalize `/ui/` -> `../ui` relatively so relative `ui/assets/...` paths never double."""
    return RedirectResponse(url="../ui")


@app.get("/health")
async def health() -> dict:
    qwen_client = QwenClient(cfg.llm, semaphore=GLOBAL_LLM_SEMAPHORE)
    ocr_client = PaddleOCRClient(cfg.paddle_ocr)
    qwen_status: dict = {
        "provider": qwen_client.provider,
        "url": qwen_client.base_url,
        "model": qwen_client.model,
        "ok": False,
    }
    ocr_status: dict = {
        "provider": ocr_client.provider,
        "url": ocr_client.coordinator_ocr_url if ocr_client.provider == "coordinator" and ocr_client.base_url else ocr_client.base_url,
        "ok": False,
    }

    try:
        models = await qwen_client.health()
        qwen_status["ok"] = True
        qwen_status["loaded_models"] = [m.get("id") for m in models.get("data", [])]
    except Exception as exc:
        qwen_status["error"] = str(exc)

    try:
        ocr_info = await ocr_client.health()
        ocr_status["ok"] = True
        ocr_status["engine"] = ocr_info.get("engine")
    except Exception as exc:
        ocr_status["error"] = str(exc)

    return {
        "status": "ok" if (qwen_status["ok"] and ocr_status["ok"]) else "degraded",
        "sla_timeout_sec": cfg.server.sla_timeout_sec,
        "schema_version": active_schema_version(cfg),
        "schema_versions": list_schema_versions(cfg),
        "constraints": {
            "large_pdf_page_threshold": cfg.pdf.large_pdf_page_threshold,
            "triage_mode": str(cfg.pdf.get("triage_mode", "hybrid_llm")),
            "pages_per_llm_call": cfg.llm.pages_per_call,
            "max_image_dimension": cfg.image.max_dimension,
            "max_concurrent_llm_calls": cfg.llm.max_concurrent_calls,
        },
        "dependencies": {
            "qwen3_8": qwen_status,
            "paddle_ocr": ocr_status,
        },
    }


async def _handle_extract(
    name: str,
    file: UploadFile,
    document_type: Optional[str],
    persist: Optional[bool] = None,
    schema_version: Optional[str] = None,
    triage_mode: Optional[str] = None,
):
    clean_name = name.strip()
    if not clean_name:
        raise HTTPException(status_code=422, detail="'name' must not be empty.")

    filename = file.filename or "uploaded_document"
    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    max_bytes = cfg.server.max_upload_mb * 1024 * 1024
    if len(raw_bytes) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"File exceeds {cfg.server.max_upload_mb} MB limit.",
        )

    doc_type_clean = document_type.strip() if document_type and document_type.strip() else None
    schema_ver_clean = schema_version.strip() if schema_version and schema_version.strip() else None
    triage_mode_clean = triage_mode.strip().lower() if triage_mode and triage_mode.strip() else None
    if triage_mode_clean and triage_mode_clean not in ("hybrid_llm", "rule"):
        raise HTTPException(status_code=400, detail="triage_mode must be 'hybrid_llm' or 'rule'.")

    try:
        result, csv_text, units = await process_document_with_units(
            file_bytes=raw_bytes,
            filename=filename,
            client_name=clean_name,
            cfg=cfg,
            document_type=doc_type_clean,
            content_type=file.content_type,
            llm_semaphore=GLOBAL_LLM_SEMAPHORE,
            schema_version=schema_ver_clean,
            triage_mode=triage_mode_clean,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Extraction failed for %s", filename)
        raise HTTPException(status_code=500, detail=f"Extraction failed: {exc}") from exc

    should_persist = (
        bool(cfg.get("runs", {}).get("persist_api_extracts", True))
        if persist is None
        else persist
    )
    run_id = ""
    file_id = ""
    if should_persist:
        runs_dir = _runs_dir()
        run_id = create_run(
            runs_dir,
            source="api",
            client_name=clean_name,
            label=f"API · {filename}",
            model=active_llm_model(cfg),
            schema_hash=_schema_hash(schema_ver_clean),
            workers=1,
        )
        entry = save_file_result(
            runs_dir,
            run_id,
            filename=filename,
            file_bytes=raw_bytes,
            result=result,
            csv_text=csv_text,
            units=units,
        )
        file_id = entry["file_id"]
        finalize_run(runs_dir, run_id, total_elapsed_sec=result.stats.elapsed_sec, workers=1)

    return result, csv_text, run_id, file_id


@app.get("/schema")
async def get_schema(
    schema_version: Optional[str] = Query(
        default=None,
        description="Optional schema version key (e.g. 'v1_standard' or 'v2_ylp_target')",
    ),
) -> dict:
    """Return the active (or requested) YAML extraction schema."""
    try:
        return load_extraction_schema(cfg, schema_version=schema_version)
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/prompts")
async def get_compiled_prompts(
    document_type: Optional[str] = Query(
        default=None,
        description="Optional document_type hint to preview the prioritized system prompt",
    ),
    schema_version: Optional[str] = Query(
        default=None,
        description="Optional schema version key (e.g. 'v1_standard' or 'v2_ylp_target')",
    ),
) -> dict:
    """Preview the live compiled LLM system prompt and all 4 per-solution prompt preambles."""
    try:
        ver_key = active_schema_version(cfg, schema_version=schema_version)
        schema_path = resolve_schema_path(cfg, schema_version=schema_version)
        schema = load_extraction_schema(cfg, schema_version=schema_version)
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "schema_version": ver_key,
        "schema_file": schema_path.name,
        "available_schema_versions": list_schema_versions(cfg),
        "document_type_hint": document_type,
        "system_prompt": build_system_prompt(schema, doc_type_hint=document_type),
        "solution_contexts": schema.get("prompt_settings", {}).get("solution_contexts", {}),
        "document_types": list((schema.get("document_types") or {}).keys()),
        "domain_glossary_terms": [g.get("term") for g in (schema.get("domain_glossary") or [])],
    }


@app.post("/extract")
async def extract_document(
    name: str = Form(..., description="Client or owner name"),
    file: UploadFile = File(..., description="Financial document (PDF, JPG/PNG/HEIC/WEBP/WEBM/TIFF, or XLSX)"),
    document_type: Optional[str] = Form(
        default=None,
        description="Optional hint: auto-detected if omitted",
    ),
    schema_version: Optional[str] = Form(
        default=None,
        description="Optional schema version override (e.g. 'v1_standard' or 'v2_ylp_target')",
    ),
    triage_mode: Optional[str] = Form(
        default=None,
        description="Optional large-PDF triage mode override: 'hybrid_llm' or 'rule'",
    ),
    output_format: Literal["csv", "json"] = Query(
        default="csv",
        alias="format",
        description="Return raw CSV (default) or JSON envelope containing records + csv + stats",
    ),
):
    result, csv_text, run_id, file_id = await _handle_extract(
        name=name,
        file=file,
        document_type=document_type,
        schema_version=schema_version,
        triage_mode=triage_mode,
    )
    stats = result.stats

    headers = {
        "X-Elapsed-Sec": f"{stats.elapsed_sec:.3f}",
        "X-Within-SLA": str(stats.within_sla).lower(),
        "X-Partial-Due-To-SLA": str(stats.partial_due_to_sla).lower(),
        "X-Records-Count": str(stats.records_extracted),
        "X-Total-Units": str(stats.total_pages_or_sheets),
        "X-Large-PDF-Triage": str(stats.used_large_pdf_triage).lower(),
        "X-OCR-Pages": str(stats.ocr_pages_count),
        "X-LLM-Calls": str(stats.llm_calls_count),
        "X-Table-Tiers": ",".join(f"{k}:{v}" for k, v in sorted(stats.table_tiers.items())),
        "X-Detected-Types": ",".join(result.detected_document_types),
    }
    if run_id:
        headers["X-Run-Id"] = run_id
        headers["X-File-Id"] = file_id

    if output_format == "json":
        return JSONResponse(
            content={
                "run_id": run_id or None,
                "file_id": file_id or None,
                "result": result.model_dump(),
                "csv": csv_text,
            },
            headers=headers,
        )

    out_stem = Path(result.source_file).stem or "extracted"
    headers["Content-Disposition"] = f'attachment; filename="{out_stem}_extracted.csv"'
    return Response(content=csv_text, media_type="text/csv; charset=utf-8", headers=headers)


@app.post("/extract/json")
async def extract_document_json(
    name: str = Form(..., description="Client or owner name"),
    file: UploadFile = File(..., description="Financial document (PDF, JPG/PNG/HEIC/WEBP/WEBM/TIFF, or XLSX)"),
    document_type: Optional[str] = Form(default=None, description="Optional document type hint"),
    schema_version: Optional[str] = Form(default=None, description="Optional schema version override"),
    triage_mode: Optional[str] = Form(default=None, description="Optional large-PDF triage mode: 'hybrid_llm' or 'rule'"),
):
    return await extract_document(
        name=name,
        file=file,
        document_type=document_type,
        schema_version=schema_version,
        triage_mode=triage_mode,
        output_format="json",
    )


# =============================================================================
# Review & Labeling Workbench API (/api/runs/*)
# =============================================================================

@app.get("/api/meta")
async def api_meta(
    schema_version: Optional[str] = Query(
        default=None,
        description="Optional schema version key (e.g. 'v1_standard' or 'v2_ylp_target')",
    ),
) -> dict:
    """Return UI taxonomy metadata (valid doc types, label statuses, issue tags, schema keys)."""
    try:
        ver_key = active_schema_version(cfg, schema_version=schema_version)
        schema = load_extraction_schema(cfg, schema_version=schema_version)
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    doc_types = list((schema.get("document_types") or {}).keys())
    for dt in sorted(VALID_DOC_TYPES):
        if dt not in doc_types:
            doc_types.append(dt)
    keys_by_type = {
        dt: list((spec.get("keys") or {}).keys())
        for dt, spec in (schema.get("document_types") or {}).items()
        if isinstance(spec, dict)
    }
    return {
        "document_types": doc_types,
        "keys_by_type": keys_by_type,
        "schema_version": ver_key,
        "schema_versions": list_schema_versions(cfg),
        "label_statuses": list(VALID_LABEL_STATUSES),
        "issue_tags": list(DEFAULT_ISSUE_TAGS),
        "model": active_llm_model(cfg),
        "sla_timeout_sec": float(cfg.server.sla_timeout_sec),
    }


@app.get("/api/runs")
async def api_list_runs() -> dict:
    runs = await asyncio.to_thread(list_runs, _runs_dir())
    return {"runs": runs}


@app.get("/api/runs/{run_id}")
async def api_get_run(run_id: str) -> dict:
    try:
        return await asyncio.to_thread(get_run, _runs_dir(), run_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.delete("/api/runs/{run_id}")
async def api_delete_run(run_id: str) -> dict:
    try:
        await asyncio.to_thread(delete_run, _runs_dir(), run_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"ok": True, "deleted_run_id": run_id}


@app.post("/api/runs/upload")
async def api_upload_run(
    files: List[UploadFile] = File(..., description="One or more financial documents"),
    name: str = Form(default="Client", description="Client or owner name"),
    label: str = Form(default="", description="Optional custom label for this run"),
    document_type: Optional[str] = Form(default=None, description="Optional document_type hint"),
    schema_version: Optional[str] = Form(
        default=None,
        description="Optional schema version override (e.g. 'v1_standard' or 'v2_ylp_target')",
    ),
    run_id: Optional[str] = Form(default=None, description="Optional existing run_id to append files to"),
) -> dict:
    """Extract one or more uploaded files and save them into a persistent reviewable run."""
    clean_name = (name or "").strip() or "Client"
    doc_type_clean = document_type.strip() if document_type and document_type.strip() else None
    schema_ver_clean = schema_version.strip() if schema_version and schema_version.strip() else None
    if not files:
        raise HTTPException(status_code=400, detail="At least one file is required.")

    runs_dir = _runs_dir()
    if run_id and run_id.strip():
        target_run_id = run_id.strip()
        try:
            get_run(runs_dir, target_run_id)
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
    else:
        run_label = label.strip() or f"UI ({len(files)} file{'s' if len(files) != 1 else ''}) · {clean_name}"
        try:
            schema_digest = _schema_hash(schema_version=schema_ver_clean)
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        target_run_id = create_run(
            runs_dir,
            source="ui",
            client_name=clean_name,
            label=run_label,
            model=active_llm_model(cfg),
            schema_hash=schema_digest,
            workers=int(cfg.llm.max_concurrent_calls),
        )

    max_bytes = cfg.server.max_upload_mb * 1024 * 1024
    t0 = time.monotonic()
    entries = []
    for upload in files:
        filename = upload.filename or "uploaded_document"
        raw_bytes = await upload.read()
        if not raw_bytes:
            entries.append(
                save_file_result(
                    runs_dir,
                    target_run_id,
                    filename=filename,
                    file_bytes=b"",
                    result=None,
                    error="Uploaded file is empty.",
                )
            )
            continue
        if len(raw_bytes) > max_bytes:
            entries.append(
                save_file_result(
                    runs_dir,
                    target_run_id,
                    filename=filename,
                    file_bytes=None,
                    result=None,
                    error=f"File exceeds {cfg.server.max_upload_mb} MB limit.",
                )
            )
            continue
        try:
            result, csv_text, units = await process_document_with_units(
                file_bytes=raw_bytes,
                filename=filename,
                client_name=clean_name,
                cfg=cfg,
                document_type=doc_type_clean,
                content_type=upload.content_type,
                llm_semaphore=GLOBAL_LLM_SEMAPHORE,
                schema_version=schema_ver_clean,
            )
            entries.append(
                save_file_result(
                    runs_dir,
                    target_run_id,
                    filename=filename,
                    file_bytes=raw_bytes,
                    result=result,
                    csv_text=csv_text,
                    units=units,
                )
            )
        except Exception as exc:
            logger.exception("UI upload extraction failed for %s", filename)
            entries.append(
                save_file_result(
                    runs_dir,
                    target_run_id,
                    filename=filename,
                    file_bytes=raw_bytes,
                    result=None,
                    error=str(exc),
                )
            )

    run_summary = finalize_run(
        runs_dir,
        target_run_id,
        total_elapsed_sec=round(time.monotonic() - t0, 3),
    )
    return {"run_id": target_run_id, "run": run_summary, "uploaded": entries}


@app.get("/api/runs/{run_id}/files/{file_id}")
async def api_get_file_detail(run_id: str, file_id: str) -> dict:
    try:
        return await asyncio.to_thread(get_file_detail, _runs_dir(), run_id, file_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.put("/api/runs/{run_id}/files/{file_id}/labels")
async def api_save_file_labels(
    run_id: str,
    file_id: str,
    payload: dict[str, Any] = Body(...),
) -> dict:
    try:
        return await asyncio.to_thread(save_file_labels, _runs_dir(), run_id, file_id, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/runs/{run_id}/files/{file_id}/source")
async def api_get_file_source(run_id: str, file_id: str):
    try:
        source_path, filename = await asyncio.to_thread(get_source_file_path, _runs_dir(), run_id, file_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    media_type, _ = mimetypes.guess_type(filename)
    return FileResponse(
        path=source_path,
        media_type=media_type or "application/octet-stream",
        headers={"Content-Disposition": f'inline; filename="{Path(filename).name}"'},
    )


@app.get("/api/runs/{run_id}/files/{file_id}/preview")
async def api_get_file_preview(
    run_id: str,
    file_id: str,
    page: int = Query(default=1, ge=1, description="1-based page index for PDF files"),
):
    try:
        source_path, filename = await asyncio.to_thread(get_source_file_path, _runs_dir(), run_id, file_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    ext = source_path.suffix.lower()
    if ext == ".pdf":
        try:
            png_bytes = await asyncio.to_thread(render_pdf_page_png, source_path, page)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return Response(
            content=png_bytes,
            media_type="image/png",
            headers={"Cache-Control": "private, max-age=3600"},
        )

    if ext in (".xlsx", ".xlsm"):
        tables = await asyncio.to_thread(render_excel_preview, source_path)
        return JSONResponse(content=tables)

    try:
        jpeg_bytes = await asyncio.to_thread(render_image_preview_jpeg, source_path, filename, 1400, page)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Preview render failed: {exc}") from exc
    return Response(
        content=jpeg_bytes,
        media_type="image/jpeg",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@app.get("/api/runs/{run_id}/export/csv")
async def api_export_run_csv(
    run_id: str,
    approved_only: bool = Query(default=False, description="Only include files labeled as approved"),
):
    try:
        csv_text = await asyncio.to_thread(
            export_run_csv,
            _runs_dir(),
            run_id,
            columns=list(cfg.csv.columns),
            approved_only=approved_only,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    suffix = "approved" if approved_only else "all"
    return Response(
        content=csv_text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{run_id}_{suffix}.csv"'},
    )


@app.get("/api/runs/{run_id}/export/golden")
async def api_export_run_golden(
    run_id: str,
    approved_only: bool = Query(default=False, description="Only include files labeled as approved"),
):
    try:
        jsonl_text = await asyncio.to_thread(
            export_golden_jsonl,
            _runs_dir(),
            run_id,
            approved_only=approved_only,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    suffix = "approved" if approved_only else "all"
    return Response(
        content=jsonl_text,
        media_type="application/x-ndjson; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{run_id}_golden_{suffix}.jsonl"'},
    )


# =============================================================================
# Batch Output Folder Live Report API (/api/outputs/*)
# =============================================================================

@app.get("/api/outputs")
async def api_list_outputs() -> dict:
    """List available batch output folders under `batch.output_dir` for the live report UI."""
    folders = await asyncio.to_thread(list_output_folders, _outputs_root(), _runs_dir())
    return {"root": str(_outputs_root()), "folders": folders}


@app.get("/api/outputs/report")
async def api_get_output_report(
    folder: str = Query(..., description="Output folder name under outputs/ or workspace-relative path"),
) -> dict:
    """Return live status, per-step latency table, and scatter chart data for an output folder."""
    try:
        return await asyncio.to_thread(get_output_folder_report, _outputs_root(), folder, _runs_dir())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/outputs/meta-csv")
async def api_download_output_meta_csv(
    folder: str = Query(..., description="Output folder name under outputs/ or workspace-relative path"),
):
    """Download the live `run_meta.csv` for a selected batch output folder."""
    try:
        fdir = await asyncio.to_thread(resolve_output_folder, _outputs_root(), folder)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    meta_path = fdir / RUN_META_FILENAME
    if not meta_path.is_file():
        raise HTTPException(status_code=404, detail=f"{RUN_META_FILENAME} not found in {folder}")
    return Response(
        content=meta_path.read_text(encoding="utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{fdir.name}_{RUN_META_FILENAME}"'},
    )


@app.post("/api/feedback")
async def api_save_feedback(payload: dict[str, Any] = Body(...)) -> dict:
    """Save a timestamped user finding into `outputs/feedback/`."""
    try:
        entry = await asyncio.to_thread(
            save_feedback_entry,
            _outputs_root(),
            feedback=str(payload.get("feedback") or ""),
            filename=str(payload.get("filename") or ""),
            run_id=str(payload.get("run_id") or ""),
            file_id=str(payload.get("file_id") or ""),
            page_number=payload.get("page_number"),
            has_output_on_page=payload.get("has_output_on_page"),
            page_rows_count=int(payload.get("page_rows_count") or 0),
            total_rows_count=int(payload.get("total_rows_count") or 0),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "entry": entry}


@app.get("/api/feedback")
async def api_list_feedback(
    filename: Optional[str] = Query(default=None),
    run_id: Optional[str] = Query(default=None),
) -> dict:
    """List saved feedback entries from `outputs/feedback/`."""
    items = await asyncio.to_thread(
        list_feedback_entries,
        _outputs_root(),
        filename=filename,
        run_id=run_id,
    )
    return {"items": items}


def resolve_server_bind() -> tuple[str, int, str]:
    """
    Resolve `(host, port, root_path)` for both local dev and Cloudera Machine Learning (CML).
    When `CML_HOSTED=1`, strictly requires a valid `CDSW_APP_PORT` and defaults host to `127.0.0.1`.
    """
    hosted = os.environ.get("CML_HOSTED") == "1"
    assigned_port = (os.environ.get("CDSW_APP_PORT") or "").strip()
    if hosted and not assigned_port:
        raise SystemExit("CML_HOSTED=1 requires CDSW_APP_PORT")

    raw_port = (
        assigned_port
        or os.environ.get("API_PORT")
        or os.environ.get("PORT")
        or str(cfg.server.port)
    )
    try:
        port = int(str(raw_port).strip())
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        raise SystemExit(f"Expected a TCP port between 1 and 65535, got {raw_port!r}") from None

    host = (
        os.environ.get("API_HOST")
        or ("127.0.0.1" if hosted else str(cfg.server.host))
        or "127.0.0.1"
    ).strip()
    root_path = os.environ.get("ROOT_PATH", "").strip()
    return host, port, root_path


def main() -> None:
    host, port, root_path = resolve_server_bind()
    uvicorn.run(
        app,
        host=host,
        port=port,
        root_path=root_path,
        proxy_headers=True,
        forwarded_allow_ips="*",
        log_level="info",
    )


if __name__ == "__main__":
    main()
