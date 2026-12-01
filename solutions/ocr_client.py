"""
Async HTTP OCR client supporting two switchable providers:
  1. "local"       -> Self-hosted local PaddleOCR microservice (/health, /ocr, /ocr/batch)
  2. "coordinator" -> Remote prod7 Coordinator centralized-ocr gateway
                      (POST <base_url>/<model_back>, e.g. centralized-ocr/v1/ocr/file)
                      supporting multipart file upload (single image OR whole PDF),
                      Bearer auth + optional Cookie, and both JSON & SSE stream responses.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import mimetypes
import re
from typing import Any, Dict, List, Optional, Tuple

import httpx

from utils import ConfigNode

logger = logging.getLogger(__name__)

_PAGE_MARKER_RE = re.compile(
    r"(?:^|\n)(?:\s*(?:---+|===+|#{1,4})\s*Page\s+(\d+)\b[^\n]*\n)",
    re.IGNORECASE,
)


def _join_url(base_url: str, path: str) -> str:
    base = (base_url or "").rstrip("/")
    rel = (path or "").lstrip("/")
    if not base:
        raise ValueError("Coordinator OCR base_url is not configured.")
    return f"{base}/{rel}" if rel else base


def _extract_text_from_item(item: Any) -> str:
    """Recursively pull OCR text/markdown content from heterogeneous JSON payloads."""
    if item is None:
        return ""
    if isinstance(item, str):
        return item
    if isinstance(item, list):
        parts = [_extract_text_from_item(x) for x in item]
        return "\n".join(p for p in parts if p)
    if isinstance(item, dict):
        # OpenAI / SSE delta style
        choices = item.get("choices")
        if isinstance(choices, list) and choices:
            parts = []
            for ch in choices:
                if not isinstance(ch, dict):
                    continue
                delta = ch.get("delta")
                if isinstance(delta, dict) and delta.get("content"):
                    parts.append(str(delta["content"]))
                msg = ch.get("message")
                if isinstance(msg, dict) and msg.get("content"):
                    parts.append(str(msg["content"]))
                elif ch.get("text"):
                    parts.append(str(ch["text"]))
            if parts:
                return "".join(parts)

        for key in ("markdown", "text", "content", "page_content", "ocr_text", "raw_text", "output"):
            val = item.get(key)
            if isinstance(val, str) and val:
                return val
            if isinstance(val, list):
                joined = _extract_text_from_item(val)
                if joined:
                    return joined

        # Nested data/result wrapper
        for wrap in ("data", "result", "response"):
            val = item.get(wrap)
            if isinstance(val, (dict, list, str)):
                extracted = _extract_text_from_item(val)
                if extracted:
                    return extracted
    return ""


def _extract_pages_from_obj(obj: Any) -> Dict[int, str]:
    """Extract 1-based `{page_number: text}` mapping if payload contains structured pages."""
    pages_map: Dict[int, str] = {}
    if not isinstance(obj, dict):
        return pages_map

    candidates = None
    for key in ("pages", "results", "page_results", "documents"):
        if isinstance(obj.get(key), list):
            candidates = obj[key]
            break
    if candidates is None and isinstance(obj.get("data"), dict):
        return _extract_pages_from_obj(obj["data"])
    if candidates is None and isinstance(obj.get("result"), dict):
        return _extract_pages_from_obj(obj["result"])
    if candidates is None:
        # Single-page chunk object: {"page": 2, "text": "..."}
        pno = obj.get("page") or obj.get("page_number") or obj.get("page_num")
        if pno is not None:
            try:
                p_int = int(pno)
                if p_int >= 1:
                    txt = _extract_text_from_item(obj)
                    if txt:
                        pages_map[p_int] = txt
            except (TypeError, ValueError):
                pass
        return pages_map

    for idx, entry in enumerate(candidates, start=1):
        if isinstance(entry, str):
            if entry.strip():
                pages_map[idx] = entry.strip()
            continue
        if not isinstance(entry, dict):
            continue
        raw_pno = entry.get("page") or entry.get("page_number") or entry.get("page_num")
        if raw_pno is None and entry.get("page_index") is not None:
            try:
                raw_pno = int(entry["page_index"]) + 1
            except (TypeError, ValueError):
                raw_pno = idx
        try:
            pno = int(raw_pno) if raw_pno is not None else idx
        except (TypeError, ValueError):
            pno = idx
        if pno < 1:
            pno = idx
        txt = _extract_text_from_item(entry).strip()
        if txt:
            pages_map[pno] = f"{pages_map[pno]}\n{txt}" if pno in pages_map else txt
    return pages_map


def _split_combined_text_to_pages(text: str) -> Dict[int, str]:
    """Best-effort split of combined OCR text into 1-based pages using form-feeds or Page N markers."""
    cleaned = (text or "").strip()
    if not cleaned:
        return {}
    if "\f" in cleaned:
        parts = cleaned.split("\f")
        return {i: p.strip() for i, p in enumerate(parts, start=1) if p.strip()}

    matches = list(_PAGE_MARKER_RE.finditer(cleaned))
    if len(matches) >= 2:
        pages: Dict[int, str] = {}
        for idx, m in enumerate(matches):
            pno = int(m.group(1))
            start = m.end()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(cleaned)
            body = cleaned[start:end].strip()
            if body:
                pages[pno] = body
        return pages
    return {}


def parse_coordinator_ocr_response(
    body_text: str,
    content_type: str = "",
) -> Tuple[str, Dict[int, str]]:
    """
    Parse a Coordinator centralized-ocr response (JSON, SSE `text/event-stream`, or plain text).

    Returns:
        (full_text, per_page_map) where per_page_map is `{1: text, 2: text, ...}` when available.
    """
    raw = (body_text or "").strip()
    if not raw:
        return "", {}

    ct = (content_type or "").lower()
    is_sse = "text/event-stream" in ct or any(
        ln.lstrip().startswith("data:") for ln in raw.splitlines()[:5]
    )

    if is_sse:
        chunks_text: List[str] = []
        pages_map: Dict[int, str] = {}
        data_buf: List[str] = []

        def _flush_event() -> None:
            if not data_buf:
                return
            payload_str = "\n".join(data_buf).strip()
            data_buf.clear()
            if not payload_str or payload_str == "[DONE]":
                return
            try:
                obj = json.loads(payload_str)
            except json.JSONDecodeError:
                chunks_text.append(payload_str)
                return

            p_map = _extract_pages_from_obj(obj)
            if p_map:
                for pno, txt in p_map.items():
                    pages_map[pno] = f"{pages_map[pno]}\n{txt}" if pno in pages_map else txt
            else:
                txt = _extract_text_from_item(obj)
                if txt:
                    chunks_text.append(txt)

        for line in raw.splitlines():
            stripped = line.strip()
            if not stripped:
                _flush_event()
                continue
            if stripped.startswith(":"):
                continue
            if stripped.startswith("data:"):
                val = stripped[5:].strip()
                if val == "[DONE]":
                    _flush_event()
                    break
                data_buf.append(val)
            elif data_buf:
                # Continuation of multi-line JSON inside an SSE event
                data_buf.append(stripped)
        _flush_event()

        if pages_map:
            full = "\n\n".join(pages_map[p] for p in sorted(pages_map))
            return full.strip(), pages_map

        full = "".join(chunks_text).strip()
        return full, _split_combined_text_to_pages(full)

    # Standard JSON payload
    try:
        parsed = json.loads(raw)
        pages_map = _extract_pages_from_obj(parsed)
        if pages_map:
            full = "\n\n".join(pages_map[p] for p in sorted(pages_map))
            return full.strip(), pages_map
        full = _extract_text_from_item(parsed).strip()
        if full:
            return full, _split_combined_text_to_pages(full)
    except json.JSONDecodeError:
        pass

    # Plain text / markdown fallback
    return raw, _split_combined_text_to_pages(raw)


def _extract_ocr_quality_dict(data: dict[str, Any], low_conf_threshold: float = 0.75) -> dict[str, Any]:
    """Normalize local PaddleOCR JSON payload into text + confidence/coverage telemetry."""
    text = str(data.get("text") or "")
    lines = data.get("lines")
    line_count = int(data.get("line_count") or (len(lines) if isinstance(lines, list) else 0))

    # Fast path: server already computed quality metrics
    if "avg_score" in data and data.get("avg_score") is not None:
        has_scores = line_count > 0 or float(data.get("avg_score") or 0.0) > 0.0
        return {
            "text": text,
            "line_count": line_count,
            "avg_score": round(float(data.get("avg_score") or 0.0), 4),
            "min_score": round(float(data.get("min_score") or 0.0), 4),
            "p10_score": round(float(data.get("p10_score") or 0.0), 4),
            "low_conf_ratio": round(float(data.get("low_conf_ratio") or 0.0), 4),
            "text_area_ratio": round(float(data.get("text_area_ratio") or 0.0), 4),
            "has_scores": has_scores,
        }

    # Backwards-compatible derivation from `/ocr` lines=[{text, score, box}]
    if isinstance(lines, list) and lines:
        scores = sorted(
            max(0.0, min(1.0, float(ln.get("score", 1.0))))
            for ln in lines
            if isinstance(ln, dict)
        )
        n = len(scores)
        avg_score = (sum(scores) / n) if n else 0.0
        min_score = scores[0] if n else 0.0
        p10_score = scores[max(0, min(n - 1, int(0.10 * (n - 1))))] if n else 0.0
        low_conf_ratio = (sum(1 for s in scores if s < low_conf_threshold) / n) if n else 1.0

        width = int(data.get("width") or 0)
        height = int(data.get("height") or 0)
        area_ratio = 0.0
        if width > 0 and height > 0:
            total_box_area = 0.0
            for ln in lines:
                box = ln.get("box") if isinstance(ln, dict) else None
                if not isinstance(box, list) or len(box) < 3:
                    continue
                poly = 0.0
                m = len(box)
                for i in range(m):
                    x1, y1 = float(box[i][0]), float(box[i][1])
                    x2, y2 = float(box[(i + 1) % m][0]), float(box[(i + 1) % m][1])
                    poly += x1 * y2 - x2 * y1
                total_box_area += abs(poly) * 0.5
            area_ratio = min(1.0, total_box_area / float(width * height))

        return {
            "text": text,
            "line_count": n,
            "avg_score": round(avg_score, 4),
            "min_score": round(min_score, 4),
            "p10_score": round(p10_score, 4),
            "low_conf_ratio": round(low_conf_ratio, 4),
            "text_area_ratio": round(area_ratio, 4),
            "has_scores": n > 0,
        }

    return {
        "text": text,
        "line_count": line_count or len([ln for ln in text.splitlines() if ln.strip()]),
        "avg_score": 0.0,
        "min_score": 0.0,
        "p10_score": 0.0,
        "low_conf_ratio": 0.0,
        "text_area_ratio": 0.0,
        "has_scores": False,
    }


class PaddleOCRClient:
    """Unified OCR client for local PaddleOCR (:8866) or remote Coordinator centralized-ocr."""

    def __init__(self, cfg: ConfigNode) -> None:
        self.cfg = cfg
        self.provider = str(cfg.get("provider", "local")).strip().lower()
        if self.provider == "coordinator":
            coord = cfg.get("coordinator") or {}
            self.base_url = str(coord.get("base_url") or "").rstrip("/")
            self.model = str(coord.get("model") or "centralized-ocr")
            self.model_back = str(coord.get("model_back") or "centralized-ocr/v1/ocr/file")
            self.api_key = str(coord.get("api_key") or "")
            self.cookie = str(coord.get("cookie") or "")
            self.verify_ssl = bool(coord.get("verify_ssl", True))
            self.default_timeout = float(coord.get("timeout_sec", max(60.0, float(cfg.get("timeout_sec", 25.0)))))
            self.whole_pdf_ocr = bool(coord.get("whole_pdf_ocr", True))
        else:
            self.provider = "local"
            self.base_url = str(cfg.base_url).rstrip("/")
            self.model = str(cfg.get("engine", "rapidocr"))
            self.model_back = ""
            self.api_key = ""
            self.cookie = ""
            self.verify_ssl = True
            self.default_timeout = float(cfg.get("timeout_sec", 25.0))
            self.whole_pdf_ocr = False
        self.last_image_detail: dict[str, Any] = {}
        self.last_batch_details: Dict[str, dict[str, Any]] = {}
        self._last_batch_missing_scores: bool = False

    @property
    def supports_whole_pdf_ocr(self) -> bool:
        return self.provider == "coordinator" and self.whole_pdf_ocr and bool(self.base_url)

    @property
    def coordinator_ocr_url(self) -> str:
        return _join_url(self.base_url, self.model_back)

    def _coordinator_headers(self) -> Dict[str, str]:
        headers: Dict[str, str] = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if self.cookie:
            headers["Cookie"] = self.cookie
        return headers

    async def health(self) -> dict:
        if self.provider == "coordinator":
            if not self.base_url:
                raise ValueError("Coordinator OCR base_url is empty (set COORDINATOR_OCR_BASE_URL or config.local.yaml).")
            headers = self._coordinator_headers()
            async with httpx.AsyncClient(timeout=8.0, verify=self.verify_ssl, follow_redirects=True) as client:
                # Probe lightweight models/health endpoint without uploading a file
                for probe in ("v1/models", "health"):
                    try:
                        resp = await client.get(_join_url(self.base_url, probe), headers=headers)
                        if resp.status_code < 500:
                            return {
                                "status": "ok",
                                "provider": "coordinator",
                                "engine": self.model,
                                "url": self.coordinator_ocr_url,
                                "probe_status": resp.status_code,
                            }
                    except Exception:
                        continue
            raise RuntimeError(f"Coordinator OCR host unreachable: {self.base_url}")

        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{self.base_url}/health")
            resp.raise_for_status()
            data = resp.json()
            data.setdefault("provider", "local")
            return data

    async def _post_coordinator_file(
        self,
        file_bytes: bytes,
        filename: str,
        timeout: Optional[float] = None,
    ) -> Tuple[str, Dict[int, str]]:
        eff_timeout = timeout if timeout is not None else self.default_timeout
        mime, _ = mimetypes.guess_type(filename)
        if not mime:
            mime = "application/pdf" if filename.lower().endswith(".pdf") else "image/jpeg"
        headers = self._coordinator_headers()
        url = self.coordinator_ocr_url

        async with httpx.AsyncClient(timeout=eff_timeout, verify=self.verify_ssl, follow_redirects=True) as client:
            resp = await client.post(
                url,
                headers=headers,
                files={"file": (filename, file_bytes, mime)},
            )
            resp.raise_for_status()
            return parse_coordinator_ocr_response(
                resp.text,
                content_type=resp.headers.get("content-type", ""),
            )

    async def ocr_image(
        self,
        image_bytes: bytes,
        filename: str = "page.jpg",
        timeout: float | None = None,
    ) -> str:
        detail = await self.ocr_image_detailed(image_bytes, filename=filename, timeout=timeout)
        self.last_image_detail = detail
        return str(detail.get("text") or "")

    async def ocr_image_detailed(
        self,
        image_bytes: bytes,
        filename: str = "page.jpg",
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Run OCR on one image and return text plus per-box confidence & coverage metrics when available."""
        if self.provider == "coordinator":
            full_text, _ = await self._post_coordinator_file(image_bytes, filename=filename, timeout=timeout)
            return {
                "text": full_text,
                "line_count": len([ln for ln in full_text.splitlines() if ln.strip()]),
                "avg_score": 0.0,
                "min_score": 0.0,
                "p10_score": 0.0,
                "low_conf_ratio": 0.0,
                "text_area_ratio": 0.0,
                "has_scores": False,
            }

        eff_timeout = timeout if timeout is not None else self.default_timeout
        async with httpx.AsyncClient(timeout=eff_timeout) as client:
            resp = await client.post(
                f"{self.base_url}/ocr",
                files={"file": (filename, image_bytes, "image/jpeg")},
            )
            resp.raise_for_status()
            data = resp.json()
            return _extract_ocr_quality_dict(data)

    async def ocr_pdf_file(
        self,
        pdf_bytes: bytes,
        filename: str = "document.pdf",
        timeout: float | None = None,
    ) -> Dict[int, str]:
        """
        Upload an entire PDF to the Coordinator centralized-ocr endpoint in 1 request.
        Returns `{1-based page_number: text}`. Empty dict signals caller to fall back to per-page OCR.
        """
        if self.provider != "coordinator":
            return {}
        full_text, pages_map = await self._post_coordinator_file(
            pdf_bytes,
            filename=filename if filename.lower().endswith(".pdf") else f"{filename}.pdf",
            timeout=timeout,
        )
        if pages_map:
            return pages_map
        return _split_combined_text_to_pages(full_text)

    async def ocr_batch(
        self,
        items: List[Tuple[str, bytes]],
        timeout: float | None = None,
        chunk_size: int = 8,
    ) -> Dict[str, str]:
        """Batch-OCR multiple JPEG pages in bounded HTTP chunks."""
        if not items:
            return {}

        if self.provider == "coordinator":
            concurrency = max(1, int(self.cfg.get("batch_concurrency", 4)))
            sem = asyncio.Semaphore(concurrency)
            texts: Dict[str, str] = {}

            async def _one(item_id: str, raw: bytes) -> None:
                async with sem:
                    try:
                        texts[item_id] = await self.ocr_image(raw, filename=f"{item_id}.jpg", timeout=timeout)
                    except Exception as exc:
                        logger.warning("Coordinator OCR item %s error: %s", item_id, exc)
                        texts[item_id] = ""

            await asyncio.gather(*(_one(item_id, raw) for item_id, raw in items))
            return texts

        eff_timeout = timeout if timeout is not None else max(self.default_timeout, 30.0)
        texts = {}
        details: Dict[str, dict[str, Any]] = {}
        missing_scores = False

        async with httpx.AsyncClient(timeout=eff_timeout) as client:
            for start in range(0, len(items), chunk_size):
                batch = items[start : start + chunk_size]
                payload = {
                    "images": [
                        {"id": item_id, "image_b64": base64.b64encode(raw).decode("ascii")}
                        for item_id, raw in batch
                    ]
                }
                resp = await client.post(f"{self.base_url}/ocr/batch", json=payload)
                resp.raise_for_status()
                data = resp.json()
                for res in data.get("results", []):
                    if res.get("error"):
                        logger.warning("PaddleOCR batch item %s error: %s", res["id"], res["error"])
                    texts[res["id"]] = res.get("text", "")
                    details[res["id"]] = _extract_ocr_quality_dict(res)
                    if "avg_score" not in res:
                        missing_scores = True

        self.last_batch_details = details
        self._last_batch_missing_scores = missing_scores
        return texts

    async def enrich_last_batch_scores(
        self,
        items: List[Tuple[str, bytes]],
        timeout: float | None = None,
    ) -> Dict[str, dict[str, Any]]:
        """
        If the preceding local `/ocr/batch` hit a legacy server without per-box `avg_score`,
        fetch scores via bounded concurrent `/ocr` calls for small image batches (<=12 frames).
        """
        if (
            self.provider == "local"
            and getattr(self, "_last_batch_missing_scores", False)
            and self.last_batch_details
            and 0 < len(items) <= 12
        ):
            concurrency = max(2, int(self.cfg.get("batch_concurrency", 4)))
            sem = asyncio.Semaphore(concurrency)

            async def _enrich(item_id: str, raw: bytes) -> None:
                async with sem:
                    try:
                        self.last_batch_details[item_id] = await self.ocr_image_detailed(
                            raw, filename=f"{item_id}.jpg", timeout=timeout
                        )
                    except Exception:
                        pass

            await asyncio.gather(*(_enrich(item_id, raw) for item_id, raw in items))
            self._last_batch_missing_scores = False
        return self.last_batch_details

    async def ocr_batch_detailed(
        self,
        items: List[Tuple[str, bytes]],
        timeout: float | None = None,
        chunk_size: int = 8,
    ) -> Dict[str, dict[str, Any]]:
        """
        Batch-OCR multiple images returning text + confidence/coverage metrics per item.
        Automatically upgrades to bounded concurrent `/ocr` calls if a legacy local `/ocr/batch`
        server omits per-box confidence fields (for small multi-frame image batches).
        """
        if not items:
            return {}

        if self.provider == "coordinator":
            concurrency = max(1, int(self.cfg.get("batch_concurrency", 4)))
            sem = asyncio.Semaphore(concurrency)
            out: Dict[str, dict[str, Any]] = {}

            async def _one(item_id: str, raw: bytes) -> None:
                async with sem:
                    try:
                        out[item_id] = await self.ocr_image_detailed(raw, filename=f"{item_id}.jpg", timeout=timeout)
                    except Exception as exc:
                        logger.warning("Coordinator OCR item %s error: %s", item_id, exc)
                        out[item_id] = _extract_ocr_quality_dict({"text": ""})

            await asyncio.gather(*(_one(item_id, raw) for item_id, raw in items))
            return out

        eff_timeout = timeout if timeout is not None else max(self.default_timeout, 30.0)
        out = {}
        missing_scores = False

        async with httpx.AsyncClient(timeout=eff_timeout) as client:
            for start in range(0, len(items), chunk_size):
                batch = items[start : start + chunk_size]
                payload = {
                    "images": [
                        {"id": item_id, "image_b64": base64.b64encode(raw).decode("ascii")}
                        for item_id, raw in batch
                    ]
                }
                resp = await client.post(f"{self.base_url}/ocr/batch", json=payload)
                resp.raise_for_status()
                data = resp.json()
                for res in data.get("results", []):
                    if res.get("error"):
                        logger.warning("PaddleOCR batch item %s error: %s", res["id"], res["error"])
                    parsed = _extract_ocr_quality_dict(res)
                    if "avg_score" not in res:
                        missing_scores = True
                    out[res["id"]] = parsed

        # If running against an older local /ocr/batch without avg_score, fetch scores via concurrent /ocr
        if missing_scores and len(items) <= 12:
            concurrency = max(2, int(self.cfg.get("batch_concurrency", 4)))
            sem = asyncio.Semaphore(concurrency)

            async def _enrich(item_id: str, raw: bytes) -> None:
                async with sem:
                    try:
                        out[item_id] = await self.ocr_image_detailed(raw, filename=f"{item_id}.jpg", timeout=timeout)
                    except Exception:
                        pass

            await asyncio.gather(*(_enrich(item_id, raw) for item_id, raw in items))

        return out


OCRClient = PaddleOCRClient
