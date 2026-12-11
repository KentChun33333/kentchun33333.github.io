"""Sample prototype: Prompt-Driven Hybrid Document Parsing Sub-Agent.

Migrates the proven File Router + PyMuPDF + OCR + Confidence-Gated Vision architecture
from `your-financial-plan` into a completely domain-agnostic, prompt-driven sub-agent
for `kentc_agent` (no hardcoded `extraction_schema.yaml` required).

Pipeline:
  1. File Router       -> routes PDF / Image / Spreadsheet / Text to optimal parser tier
  2. Fast Text + OCR   -> PyMuPDF native text first; scanned/sparse pages -> HTTP OCR
                          (local PaddleOCR or remote Coordinator OCR) with graceful fallback
  3. Prompt Triage     -> for large PDFs (> triage_threshold pages), ranks pages using
                          prompt-derived terms (BM25-lite + numeric/table density - boilerplate
                          penalty + running-header damping) and keeps Top-K + anchor pages
  4. Vision Gate       -> Confidence-Gated Vision: clean dense OCR/native text goes to
                          fast text-only LLM; low-confidence OCR, sparse text, or visual
                          charts escalate to VLM Vision
  5. Prompt Sub-Agent  -> sends only triaged, text-first units + user's free-form prompt
                          to the LLM (map-reduce when still > chunk budget)

Run standalone demo:
  .venv/bin/python examples/hybrid_doc_subagent.py --demo
  .venv/bin/python examples/hybrid_doc_subagent.py --file path/to/doc.pdf --prompt "Extract key totals and dates"
"""

from __future__ import annotations

import argparse
import json
import math
import re
import time
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

import pymupdf

# --------------------------------------------------------------------------- Data Models

PDF_EXTS = {".pdf"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp", ".gif", ".heic"}
SHEET_EXTS = {".xlsx", ".xlsm", ".csv"}

_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were", "have", "has",
    "what", "which", "where", "when", "who", "how", "please", "extract", "find", "list",
    "show", "give", "tell", "all", "any", "into", "about", "document", "file", "page", "pages",
})
_NUMERIC_RE = re.compile(r"(?:[$€£¥]|US\$|HK\$|SG\$|RMB|USD|SGD)?\s*[-+]?\d[\d,]*(?:\.\d+)?%?")
_BOILERPLATE_RE = re.compile(
    r"intentionally left blank|privacy notice|terms and conditions|governing law|table of contents",
    re.IGNORECASE,
)
_VISUAL_PROMPT_RE = re.compile(
    r"\b(?:chart|graph|diagram|figure|plot|pie|bar|logo|signature|stamp|handwrit|screenshot|layout|color)\b"
    r"|圖表|圓餅圖|長條圖|簽名|印章|手寫",
    re.IGNORECASE,
)


@dataclass
class ParsedUnit:
    unit_id: str
    page_number: int
    text: str
    parse_tier: str                 # native_text | ocr_text | vision_required | sheet_markdown
    ocr_confidence: float | None = None
    image_jpeg: bytes | None = None
    need_vision: bool = False
    vision_reason: str = ""
    triage_score: float = 0.0


@dataclass
class HybridConfig:
    ocr_url: str = ""               # e.g. "http://127.0.0.1:8009/ocr" (empty = OCR disabled)
    ocr_timeout_sec: float = 15.0
    min_native_chars: int = 80      # PDF page below this triggers OCR / vision
    triage_threshold_pages: int = 10
    triage_top_k: int = 8
    triage_anchor_pages: int = 2    # always keep first N pages (cover/summary)
    render_px: int = 1280
    min_ocr_confidence: float = 0.72
    min_ocr_chars_for_text_only: int = 60
    max_orphan_ratio: float = 0.28


@dataclass
class HybridResult:
    file_kind: str
    total_units: int
    selected_units: list[ParsedUnit]
    answer: str
    timings_sec: dict[str, float] = field(default_factory=dict)
    stats: dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------- 1. File Router

def detect_file_kind(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in PDF_EXTS:
        return "pdf"
    if ext in IMAGE_EXTS:
        return "image"
    if ext in SHEET_EXTS:
        return "spreadsheet"
    return "text"


# --------------------------------------------------------------------------- 2. OCR Client (Optional)

class SimpleOCRClient:
    """Thin HTTP OCR adapter (local PaddleOCR `/ocr` or compatible endpoint)."""

    def __init__(self, ocr_url: str, timeout_sec: float = 15.0) -> None:
        self.ocr_url = (ocr_url or "").strip()
        self.timeout_sec = timeout_sec

    @property
    def enabled(self) -> bool:
        return bool(self.ocr_url)

    def ocr_jpeg(self, jpeg_bytes: bytes, filename: str = "page.jpg") -> tuple[str, float | None]:
        if not self.enabled:
            return "", None
        try:
            boundary = f"----kentc-ocr-{uuid.uuid4().hex}"
            body = (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
                f"Content-Type: image/jpeg\r\n\r\n"
            ).encode("utf-8") + jpeg_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
            req = urllib.request.Request(
                self.ocr_url,
                data=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            text = str(data.get("text") or data.get("markdown") or "").strip()
            scores = data.get("scores") or data.get("confidences")
            conf = float(sum(scores) / len(scores)) if isinstance(scores, list) and scores else data.get("confidence")
            return text, (float(conf) if conf is not None else None)
        except Exception:
            return "", None


# --------------------------------------------------------------------------- 3. Confidence-Gated Vision

def _orphan_token_ratio(text: str) -> float:
    tokens = [t for t in re.split(r"[\s|]+", text or "") if t]
    if not tokens:
        return 1.0
    orphans = sum(1 for t in tokens if len(t) == 1 and not t.isdigit() and t not in "$%€£¥-+/.")
    return orphans / len(tokens)


def evaluate_vision_gate(
    unit: ParsedUnit,
    prompt: str,
    cfg: HybridConfig,
    *,
    has_visual_drawings: bool = False,
) -> tuple[bool, str]:
    """Decide whether a unit can take the fast text-only path or needs raw VLM image tokens."""
    if _VISUAL_PROMPT_RE.search(prompt or ""):
        return True, "prompt_requests_visual_inspection"
    text = (unit.text or "").strip()
    if len(text) < cfg.min_ocr_chars_for_text_only:
        return True, f"sparse_text({len(text)}<min)"
    if unit.ocr_confidence is not None and unit.ocr_confidence < cfg.min_ocr_confidence:
        return True, f"low_ocr_conf({unit.ocr_confidence:.2f})"
    if _orphan_token_ratio(text) > cfg.max_orphan_ratio:
        return True, "noisy_ocr_orphans"
    if has_visual_drawings and unit.parse_tier != "native_text":
        return True, "complex_visual_layout"
    return False, "clean_text_fastpath"


# --------------------------------------------------------------------------- 4. Prompt-Driven Page Triage

def _extract_prompt_terms(prompt: str) -> list[str]:
    """Turn any free-form user prompt into weighted query terms (English words + CJK bigrams)."""
    terms: list[str] = []
    # ASCII / alphanumeric terms
    for w in re.findall(r"[A-Za-z0-9_./-]{2,}", (prompt or "").lower()):
        if w not in _STOPWORDS and not w.isdigit():
            terms.append(w)
    # CJK 2-gram extraction for Chinese/Japanese prompts
    for chunk in re.findall(r"[\u4e00-\u9fff]{2,}", prompt or ""):
        if len(chunk) <= 4:
            terms.append(chunk)
        for i in range(len(chunk) - 1):
            terms.append(chunk[i : i + 2])
    return list(dict.fromkeys(terms))


def triage_units_for_prompt(
    units: Sequence[ParsedUnit],
    prompt: str,
    cfg: HybridConfig,
) -> list[ParsedUnit]:
    """Rank pages of a large document against the user's free-form prompt (zero YAML schema)."""
    n = len(units)
    if n <= cfg.triage_threshold_pages:
        return list(units)

    terms = _extract_prompt_terms(prompt)
    lowers = [(u.text or "").lower() for u in units]

    # Running-header/footer damping: ignore terms that appear on >= 70% of pages
    doc_freq: dict[str, int] = {}
    for term in terms:
        doc_freq[term] = sum(1 for low in lowers if term in low)

    for idx, u in enumerate(units):
        low = lowers[idx]
        score = 0.0
        matched_terms = 0
        for term in terms:
            df = doc_freq.get(term, 0)
            if df == 0 or (n >= 6 and df >= int(n * 0.70)):
                continue
            tf = low.count(term)
            if tf > 0:
                matched_terms += 1
                idf = math.log(1.0 + (n - df + 0.5) / (df + 0.5))
                score += idf * (1.0 + math.log1p(tf))
        # Multi-term co-occurrence bonus + structured numeric/table density
        score += 1.5 * max(0, matched_terms - 1)
        num_hits = len(_NUMERIC_RE.findall(u.text or ""))
        score += min(3.0, num_hits * 0.12)
        if _BOILERPLATE_RE.search(low):
            score -= 4.0
        u.triage_score = round(score, 3)

    # Always keep anchor pages (cover/summary) + Top-K highest-scoring pages
    keep_indices: set[int] = set(range(min(cfg.triage_anchor_pages, n)))
    ranked = sorted(range(n), key=lambda i: -units[i].triage_score)
    for i in ranked:
        if len(keep_indices) >= cfg.triage_top_k:
            break
        keep_indices.add(i)

    return [units[i] for i in sorted(keep_indices)]


# --------------------------------------------------------------------------- 5. Hybrid Sub-Agent Orchestrator

def _render_page_jpeg(page: pymupdf.Page, max_px: int) -> bytes:
    longest = max(page.rect.width, page.rect.height, 1.0)
    scale = min(2.5, max_px / longest)
    pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
    return pix.tobytes("jpeg")


def run_hybrid_document_subagent(
    path: Path,
    prompt: str,
    llm_fn: Callable[[str, list[bytes]], str],
    cfg: HybridConfig | None = None,
) -> HybridResult:
    """Execute the full File Router -> PyMuPDF/OCR -> Prompt Triage -> Vision Gate -> LLM pipeline."""
    cfg = cfg or HybridConfig()
    ocr = SimpleOCRClient(cfg.ocr_url, cfg.ocr_timeout_sec)
    kind = detect_file_kind(path)
    timings: dict[str, float] = {}
    units: list[ParsedUnit] = []
    ocr_count = 0

    t0 = time.perf_counter()
    if kind == "pdf":
        with pymupdf.open(path) as doc:
            for idx in range(doc.page_count):
                pg = doc[idx]
                native = (pg.get_text("text") or "").strip()
                has_drawings = len(pg.get_drawings()) >= 20 or len(pg.get_image_info()) >= 2
                if len(native) >= cfg.min_native_chars:
                    u = ParsedUnit(f"page_{idx + 1}", idx + 1, native, "native_text")
                else:
                    jpeg = _render_page_jpeg(pg, cfg.render_px)
                    ocr_text, conf = ocr.ocr_jpeg(jpeg, f"{path.stem}_p{idx + 1}.jpg")
                    if ocr_text:
                        ocr_count += 1
                        u = ParsedUnit(f"page_{idx + 1}", idx + 1, ocr_text, "ocr_text", conf, jpeg)
                    else:
                        u = ParsedUnit(f"page_{idx + 1}", idx + 1, native, "vision_required", None, jpeg)
                need_v, reason = evaluate_vision_gate(u, prompt, cfg, has_visual_drawings=has_drawings)
                u.need_vision = need_v
                u.vision_reason = reason
                if need_v and u.image_jpeg is None:
                    u.image_jpeg = _render_page_jpeg(pg, cfg.render_px)
                units.append(u)
    elif kind == "image":
        raw = path.read_bytes()
        ocr_text, conf = ocr.ocr_jpeg(raw, path.name)
        if ocr_text:
            ocr_count = 1
        u = ParsedUnit("image_1", 1, ocr_text, "ocr_text" if ocr_text else "vision_required", conf, raw)
        u.need_vision, u.vision_reason = evaluate_vision_gate(u, prompt, cfg)
        units.append(u)
    else:
        text = path.read_text(encoding="utf-8", errors="replace")
        units.append(ParsedUnit("text_1", 1, text, "native_text", need_vision=False, vision_reason="plain_text"))
    timings["extract_and_ocr_sec"] = round(time.perf_counter() - t0, 4)

    t1 = time.perf_counter()
    selected = triage_units_for_prompt(units, prompt, cfg)
    timings["triage_sec"] = round(time.perf_counter() - t1, 4)

    # Assemble clean context: attach raw JPEG ONLY for vision-gated units!
    context_blocks: list[str] = []
    images: list[bytes] = []
    for u in selected:
        tag = f"[{u.unit_id} | tier={u.parse_tier} | vision={u.need_vision} | score={u.triage_score}]"
        context_blocks.append(f"{tag}\n{u.text or '[visual page attached]'}")
        if u.need_vision and u.image_jpeg:
            images.append(u.image_jpeg)

    subagent_prompt = (
        f"You are an isolated document parsing sub-agent.\n"
        f"Extract ONLY what is requested below, citing page/unit numbers for every fact.\n"
        f"Request: {prompt}\n\n"
        + "\n\n---\n\n".join(context_blocks)
    )
    t2 = time.perf_counter()
    answer = llm_fn(subagent_prompt, images)
    timings["llm_sec"] = round(time.perf_counter() - t2, 4)

    return HybridResult(
        file_kind=kind,
        total_units=len(units),
        selected_units=selected,
        answer=answer,
        timings_sec=timings,
        stats={
            "pages_total": len(units),
            "pages_sent_to_llm": len(selected),
            "pages_ocr": ocr_count,
            "images_sent_to_vlm": len(images),
            "reduction_pct": round((1.0 - len(selected) / max(len(units), 1)) * 100.0, 1),
        },
    )


# --------------------------------------------------------------------------- Standalone Demo

def _run_demo() -> None:
    """Create a 30-page synthetic PDF (28 boilerplate + 2 target pages) and test prompt triage."""
    doc = pymupdf.open()
    for i in range(1, 31):
        pg = doc.new_page()
        if i == 1:
            pg.insert_text((72, 72), "Annual Policy & Portfolio Report 2026\nClient: Kent Chiu\nSummary Cover Page.")
        elif i == 17:
            pg.insert_text(
                (72, 72),
                "Benefit Schedule & Policy Values\n"
                "Policy Number: POL-2026-8891\n"
                "Sum Assured: USD 1,500,000\n"
                "Annual Premium: USD 24,500\n"
                "Maturity Date: 2046-12-31\n"
                "Guaranteed Cash Value (Year 10): USD 218,400\n",
            )
        elif i == 24:
            pg.insert_text(
                (72, 72),
                "Rider Coverage Summary\n"
                "Critical Illness Rider Sum Assured: USD 500,000\n"
                "Rider Annual Premium: USD 3,200\n",
            )
        else:
            pg.insert_text(
                (72, 72),
                f"Page {i} — General Provisions & Terms and Conditions\n"
                "This section contains standard legal definitions, governing law, and privacy notice.\n"
                "Policy Number header repeated on every page.",
            )
    tmp = Path("/tmp/demo_30p_policy.pdf")
    doc.save(tmp)
    doc.close()

    def mock_llm(sub_prompt: str, imgs: list[bytes]) -> str:
        return f"[MockLLM received {len(sub_prompt)} chars, {len(imgs)} image(s)]"

    prompt = "Extract Sum Assured, Annual Premium, and Maturity Date with page numbers"
    res = run_hybrid_document_subagent(tmp, prompt, mock_llm, HybridConfig(triage_threshold_pages=10, triage_top_k=5))
    print("=== Hybrid Document Sub-Agent Demo ===")
    print("Prompt :", prompt)
    print("Stats  :", res.stats)
    print("Timings:", res.timings_sec)
    print("Selected pages:", [(u.page_number, u.triage_score, u.parse_tier, u.need_vision) for u in res.selected_units])
    print("LLM out:", res.answer)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--file", type=Path)
    ap.add_argument("--prompt", type=str, default="Summarize key facts and numbers.")
    ap.add_argument("--ocr-url", type=str, default="")
    args = ap.parse_args()
    if args.demo or not args.file:
        _run_demo()
    else:
        res = run_hybrid_document_subagent(
            args.file,
            args.prompt,
            lambda p, imgs: f"[DryRun LLM: {len(p)} chars, {len(imgs)} images]",
            HybridConfig(ocr_url=args.ocr_url),
        )
        print(res.stats, res.timings_sec, [(u.page_number, u.triage_score, u.need_vision) for u in res.selected_units])
