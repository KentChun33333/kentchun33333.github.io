"""
Financial page triage & PaddleOCR-assisted selection for large PDFs (> 9 pages).

Goals:
  - Quickly separate high-value numeric/tabular financial pages (holdings, balances,
    policy schedules, cash/surrender value tables, funding commitments) from
    boilerplate legal clauses / T&C / blank pages.
  - Guarantee triage completes well inside the 50s SLA budget even on 60-100 page
    scanned insurance PDFs.
"""

from __future__ import annotations

import logging
import re
import time
from collections import defaultdict
from functools import lru_cache
from typing import Any, Dict, List, Optional, Set, Tuple

import pymupdf

from solutions.ocr_client import PaddleOCRClient
from utils import ConfigNode, load_extraction_schema
from utils.image_utils import render_pdf_page_to_jpeg
from utils.models import DeadlineBudget, PageUnit, normalize_doc_type

logger = logging.getLogger(__name__)

# Monetary / numeric patterns
_CURRENCY_AMOUNT_RE = re.compile(
    r"(?:US\$|HK\$|SG\$|CA\$|AU\$|NT\$|RMB|CNY|USD|HKD|SGD|CAD|EUR|GBP|JPY|[\$€£¥])\s*[-+]?\d[\d,]*(?:\.\d+)?"
    r"|\b\d{1,3}(?:,\d{3})+(?:\.\d{1,4})?\b",
    re.IGNORECASE,
)
_PERCENT_RE = re.compile(r"\b\d+(?:\.\d+)?\s*%")
_TICKER_RE = re.compile(r"\b[A-Z]{2,5}(?:\.[A-Z]{1,2})?\b")

# Domain keyword weights
_HIGH_VALUE_KEYWORDS: List[Tuple[str, float]] = [
    # Investment / Brokerage
    ("market value", 3.0),
    ("cost basis", 2.5),
    ("unrealized", 2.0),
    ("holdings", 2.5),
    ("portfolio summary", 3.5),
    ("account value", 3.5),
    ("asset allocation", 2.5),
    ("total value", 3.0),
    ("equities", 2.0),
    ("fixed income", 2.0),
    ("dividend", 2.0),
    ("ticker", 2.5),
    ("symbol", 1.8),
    ("cusip", 2.0),
    ("shares", 2.0),
    ("quantity", 1.8),
    ("nav", 1.8),
    # Funding / Private investment
    ("funding", 2.5),
    ("series a", 2.5),
    ("series b", 2.5),
    ("series c", 2.5),
    ("seed round", 2.5),
    ("valuation", 2.5),
    ("commitment", 2.5),
    ("capital call", 2.5),
    ("invested amount", 3.0),
    ("investment amount", 3.0),
    # Bank statement
    ("beginning balance", 3.5),
    ("ending balance", 3.5),
    ("opening balance", 3.5),
    ("closing balance", 3.5),
    ("account summary", 3.5),
    ("total deposits", 3.0),
    ("total withdrawals", 3.0),
    ("checking", 1.8),
    ("savings", 1.8),
    ("interest earned", 2.0),
    ("statement period", 2.0),
    # Insurance (crucial for 60-100 page policies!)
    ("policy schedule", 4.5),
    ("schedule of benefits", 4.5),
    ("benefit summary", 4.0),
    ("policy summary", 4.0),
    ("sum assured", 4.5),
    ("face amount", 4.0),
    ("death benefit", 3.5),
    ("annual premium", 4.5),
    ("modal premium", 3.5),
    ("total premium", 4.0),
    ("planned premium", 3.5),
    ("cash value", 4.0),
    ("surrender value", 4.0),
    ("guaranteed value", 3.5),
    ("non-guaranteed", 2.5),
    ("policy number", 3.0),
    ("policy date", 2.0),
    ("maturity date", 2.5),
    ("deductible", 2.5),
    ("coverage limit", 3.0),
    ("rider", 2.0),
    ("table of values", 4.5),
    ("illustration", 2.5),
]

_BOILERPLATE_PENALTIES: List[Tuple[str, float]] = [
    ("table of contents", -4.0),
    ("general provisions", -2.5),
    ("definitions", -2.0),
    ("governing law", -2.5),
    ("entire contract", -2.0),
    ("incontestability", -2.0),
    ("suicide exclusion", -2.0),
    ("misstatement of age", -2.0),
    ("privacy notice", -3.0),
    ("important disclosures", -2.5),
    ("terms and conditions", -2.5),
    ("this page intentionally left blank", -8.0),
    ("intentionally left blank", -8.0),
]


def _load_schema_keywords_by_category(
    schema: Optional[dict[str, Any]],
) -> Dict[str, List[Tuple[str, float]]]:
    """Load triage keyword weights + glossary aliases grouped by document_type."""
    if not schema:
        return {"other": _HIGH_VALUE_KEYWORDS}
    grouped: Dict[str, Dict[str, float]] = defaultdict(dict)
    for dt, spec in (schema.get("document_types") or {}).items():
        if not isinstance(spec, dict):
            continue
        for kw, wt in (spec.get("triage_keywords") or {}).items():
            k = str(kw).strip().lower()
            if k:
                grouped[dt][k] = max(grouped[dt].get(k, 0.0), float(wt))
    for entry in schema.get("domain_glossary") or []:
        dt = str(entry.get("document_type") or "other").strip().lower()
        for alias in entry.get("aliases") or []:
            a = str(alias).strip().lower()
            if len(a) >= 3:
                grouped[dt][a] = max(grouped[dt].get(a, 0.0), 2.5)
    return {dt: list(kmap.items()) for dt, kmap in grouped.items() if kmap} or {"other": _HIGH_VALUE_KEYWORDS}


def _load_schema_keywords(schema: Optional[dict[str, Any]]) -> List[Tuple[str, float]]:
    """Read flattened triage keyword weights + glossary aliases from extraction_schema.yaml."""
    if not schema:
        return _HIGH_VALUE_KEYWORDS
    merged: dict[str, float] = {}
    for kws in _load_schema_keywords_by_category(schema).values():
        for kw, wt in kws:
            merged[kw] = max(merged.get(kw, 0.0), wt)
    return list(merged.items()) if merged else _HIGH_VALUE_KEYWORDS


@lru_cache(maxsize=256)
def _word_boundary_pattern(term: str) -> re.Pattern[str]:
    return re.compile(rf"\b{re.escape(term)}\b")


def _keyword_matches(kw: str, lower_text: str) -> bool:
    """Use word-boundary matching for short alphabetic terms (<=4 chars) to avoid false hits like 'irr' in 'irrevocable'."""
    if len(kw) <= 4 and kw.isalpha():
        return bool(_word_boundary_pattern(kw).search(lower_text))
    return kw in lower_text


def _analyze_document_triage_profile(
    pages: List[PageUnit],
    keywords_by_cat: Dict[str, List[Tuple[str, float]]],
    doc_type_hint: Optional[str] = None,
) -> Tuple[Set[str], Set[str]]:
    """
    Document-level pre-pass for large PDFs:
      1. Identify running-header/footer keywords appearing on >=70% of non-empty pages
         (when doc has >=6 non-empty pages) so boilerplate footers like 'illustration' or
         'statement period' are damped instead of inflating every page.
      2. Infer dominant document_type(s) (honoring explicit doc_type_hint unless 'mixed')
         while preserving minority categories on pages that carry genuine multi-keyword + numeric evidence.
    """
    non_empty_lowers = [u.text.lower() for u in pages if u.text and len(u.text.strip()) >= 15]
    n_pages = len(non_empty_lowers)

    all_kws: Set[str] = {kw for kws in keywords_by_cat.values() for kw, _ in kws}
    repeated_kws: Set[str] = set()
    if n_pages >= 6:
        threshold = max(5, int(n_pages * 0.70))
        for kw in all_kws:
            hits = sum(1 for low in non_empty_lowers if _keyword_matches(kw, low))
            if hits >= threshold:
                repeated_kws.add(kw)

    allowed_types = set(keywords_by_cat.keys())
    hint_norm = normalize_doc_type(doc_type_hint, allowed_types=allowed_types) if doc_type_hint else None
    if hint_norm and hint_norm not in ("other", "mixed"):
        return {hint_norm}, repeated_kws

    cat_totals: Dict[str, float] = defaultdict(float)
    for low in non_empty_lowers:
        for dt, kws in keywords_by_cat.items():
            for kw, wt in kws:
                if kw in repeated_kws:
                    continue
                if _keyword_matches(kw, low):
                    cat_totals[dt] += wt

    total_mass = sum(cat_totals.values())
    dominant: Set[str] = set()
    if total_mass >= 15.0:
        ranked_cats = sorted(cat_totals.items(), key=lambda x: -x[1])
        top_dt, top_mass = ranked_cats[0]
        if top_mass / total_mass >= 0.55:
            dominant.add(top_dt)
            # Keep genuine secondary category (e.g., bank_statement inside brokerage report)
            for dt, mass in ranked_cats[1:]:
                if mass / total_mass >= 0.20:
                    dominant.add(dt)

    return dominant, repeated_kws


def score_financial_page(
    text: str,
    doc_type_hint: Optional[str] = None,
    keywords: Optional[List[Tuple[str, float]]] = None,
    keywords_by_cat: Optional[Dict[str, List[Tuple[str, float]]]] = None,
    dominant_doc_types: Optional[Set[str]] = None,
    repeated_keywords: Optional[Set[str]] = None,
) -> Tuple[float, List[str]]:
    """
    Compute a transparent financial relevance score for a single page's text.
    Higher score = denser key numbers, financial tables, and summary headers.
    """
    if not text or len(text.strip()) < 15:
        return 0.0, []

    lower = text.lower()
    score = 0.0
    signals: List[str] = []

    # 1. Currency & comma-formatted numbers (capped so giant tx logs don't drown summaries)
    amounts = _CURRENCY_AMOUNT_RE.findall(text)
    if amounts:
        amount_pts = min(14.0, len(amounts) * 1.15)
        score += amount_pts
        signals.append(f"amounts:{len(amounts)}")

    # 2. Percentages (yields, rates, allocations, riders)
    pcts = _PERCENT_RE.findall(text)
    if pcts:
        score += min(4.0, len(pcts) * 0.6)
        signals.append(f"pct:{len(pcts)}")

    # 3. Domain keywords (document-type-aware with running-header damping & mixed-doc safety)
    rep = repeated_keywords or set()
    kw_hits = 0
    if keywords_by_cat is not None:
        seen_kws: Set[str] = set()
        for dt, kws in keywords_by_cat.items():
            matched_in_cat = [(kw, wt) for kw, wt in kws if kw not in seen_kws and _keyword_matches(kw, lower)]
            if not matched_in_cat:
                continue
            non_rep_hits = [kw for kw, _ in matched_in_cat if kw not in rep]
            # Keep full weight for dominant types OR when an off-domain page has genuine multi-keyword + numeric evidence
            if not dominant_doc_types or dt in dominant_doc_types or (len(non_rep_hits) >= 2 and len(amounts) >= 2):
                cat_mult = 1.0
            else:
                cat_mult = 0.35
            for kw, weight in matched_in_cat:
                seen_kws.add(kw)
                eff_wt = weight * (0.25 if kw in rep else 1.0) * cat_mult
                score += eff_wt
                kw_hits += 1
                if kw not in rep and len(signals) < 8:
                    signals.append(kw)
    else:
        for kw, weight in (keywords if keywords is not None else _HIGH_VALUE_KEYWORDS):
            if _keyword_matches(kw, lower):
                score += weight * (0.25 if kw in rep else 1.0)
                kw_hits += 1
                if kw not in rep and len(signals) < 8:
                    signals.append(kw)

    # Extra boost if user hinted a specific document type
    if doc_type_hint:
        hint = doc_type_hint.lower()
        if "insur" in hint and any(k in lower for k in ("premium", "sum assured", "face amount", "cash value", "surrender", "death benefit", "policy schedule")):
            score += 3.0
        elif "invest" in hint and any(k in lower for k in ("market value", "holdings", "shares", "cost basis", "portfolio", "ticker", "dividend")):
            score += 3.0
        elif "bank" in hint and any(k in lower for k in ("balance", "deposit", "withdrawal", "checking", "savings")):
            score += 3.0
        elif "fund" in hint and any(k in lower for k in ("funding", "valuation", "commitment", "series", "invested")):
            score += 3.0

    # 4. Tabular line bonus (lines containing multiple numbers or pipe separators)
    numeric_lines = 0
    for line in text.splitlines():
        if len(_CURRENCY_AMOUNT_RE.findall(line)) >= 2 or ("|" in line and any(c.isdigit() for c in line)):
            numeric_lines += 1
    if numeric_lines >= 3:
        score += min(6.0, numeric_lines * 0.5)
        signals.append(f"table_rows:{numeric_lines}")

    # 5. Boilerplate legal prose penalty when numeric density is very low
    for phrase, pen in _BOILERPLATE_PENALTIES:
        if phrase in lower:
            # Reduce penalty if page genuinely has rich numeric tables despite legal heading
            eff_pen = pen if len(amounts) < 6 else pen * 0.35
            score += eff_pen

    # Dense prose / glossary wall guard: long text with almost no numbers is definitions/disclosures, not a data table
    if len(text) > 2500 and len(amounts) <= 1 and len(pcts) <= 1 and numeric_lines == 0:
        score = min(score, 1.5)
    elif len(text) > 1200 and len(amounts) <= 1 and kw_hits <= 1:
        score -= 3.0

    return round(max(0.0, score), 2), signals


def _priority_scan_order(indices: List[int]) -> List[int]:
    """
    Order scanned pages so schedules/summaries (front), value tables (back),
    and evenly distributed pages get OCR'd first if a 100-page scanned PDF approaches SLA.
    """
    if len(indices) <= 20:
        return indices
    ordered: List[int] = []
    seen: set[int] = set()

    def _add(i: int) -> None:
        if i not in seen:
            seen.add(i)
            ordered.append(i)

    # Front 10 pages (cover, policy schedule, summary)
    for i in indices[:10]:
        _add(i)
    # Last 8 pages (benefit/cash value/surrender tables, appendices)
    for i in indices[-8:]:
        _add(i)
    # Even stride across middle pages
    step = max(2, len(indices) // 16)
    for i in indices[::step]:
        _add(i)
    # Remaining pages in natural order
    for i in indices:
        _add(i)
    return ordered


_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")
_GENERIC_NUM_RE = re.compile(r"(?<!\w)[-+]?\d{1,3}(?:[,\s]\d{3})+(?:\.\d+)?|\b\d+\.\d{1,4}\b|\b\d{4,}\b")
_KV_DIGIT_LINE_RE = re.compile(r"^[^:\n：]{2,42}[:：]\s*.*\d")


def _extract_pdf_toc_by_page(doc: pymupdf.Document) -> Tuple[Dict[int, List[str]], str]:
    """Extract PDF bookmarks/outline grouped by 1-based page number plus a compact summary string."""
    by_page: Dict[int, List[str]] = defaultdict(list)
    summary_parts: List[str] = []
    try:
        toc = doc.get_toc(simple=True) or []
    except Exception:
        toc = []

    for item in toc:
        if len(item) < 3:
            continue
        title = " ".join(str(item[1] or "").split()).strip()
        try:
            page_num = int(item[2])
        except (TypeError, ValueError):
            continue
        if not title or page_num < 1:
            continue
        if title not in by_page[page_num] and len(by_page[page_num]) < 3:
            by_page[page_num].append(title[:50])
        if len(summary_parts) < 18:
            summary_parts.append(f"p{page_num}:{title[:36]}")

    summary = " | ".join(summary_parts)
    if len(summary) > 420:
        summary = summary[:417] + "..."
    return dict(by_page), summary


def compute_structural_features(text: str) -> Dict[str, Any]:
    """
    Language-agnostic structural geometry features for a single page.
    Works across English, Chinese, Japanese, European, or unseen schemas by measuring
    tabular row alignment, key-value colon lines, numeric/percentage density, and prose walls.
    """
    stripped = (text or "").strip()
    n_chars = len(stripped)
    if n_chars < 15:
        return {
            "chars": n_chars,
            "num_count": 0,
            "pct_count": 0,
            "table_rows": 0,
            "kv_lines": 0,
            "struct_score": 0.0,
        }

    amounts = _CURRENCY_AMOUNT_RE.findall(stripped)
    generic_nums = _GENERIC_NUM_RE.findall(stripped)
    num_count = max(len(amounts), len(generic_nums))
    pct_count = len(_PERCENT_RE.findall(stripped))

    table_rows = 0
    kv_lines = 0
    for ln in stripped.splitlines():
        s = ln.strip()
        if not s:
            continue
        line_nums = len(_GENERIC_NUM_RE.findall(s))
        if line_nums >= 2 or ("|" in s and any(ch.isdigit() for ch in s)):
            table_rows += 1
        elif _KV_DIGIT_LINE_RE.match(s):
            kv_lines += 1

    # Language-agnostic structural financial-data score
    score = (
        min(12.0, num_count * 0.75)
        + min(4.0, pct_count * 0.5)
        + min(8.0, table_rows * 0.8)
        + min(5.0, kv_lines * 0.8)
    )
    # Suppress dense prose walls (legal clauses / terms / definitions in any language)
    if n_chars > 2400 and num_count <= 2 and pct_count <= 1 and table_rows == 0 and kv_lines <= 1:
        score = min(score, 1.0)

    return {
        "chars": n_chars,
        "num_count": num_count,
        "pct_count": pct_count,
        "table_rows": table_rows,
        "kv_lines": kv_lines,
        "struct_score": round(score, 2),
    }


def build_page_fingerprint(
    unit: PageUnit,
    toc_titles: Optional[List[str]] = None,
    struct_info: Optional[Dict[str, Any]] = None,
    max_snippet_chars: int = 165,
) -> str:
    """
    Compress one page into a compact 1-line digest (~20-30 tokens) for the single-shot LLM page router:
      P12 [toc="Holdings" | tbl=8 num=34 pct=6 ch=1420]: "Portfolio Valuation | Equities | Market Value $120,000..."
    """
    info = struct_info if struct_info is not None else compute_structural_features(unit.text)
    lines = [" ".join(ln.split()) for ln in (unit.text or "").splitlines()]
    lines = [ln for ln in lines if len(ln) >= 3]

    header_parts: List[str] = []
    numeric_part = ""
    for ln in lines[:12]:
        if len(header_parts) < 2 and len(ln) <= 95:
            header_parts.append(ln)
        if not numeric_part and (_CURRENCY_AMOUNT_RE.search(ln) or len(_GENERIC_NUM_RE.findall(ln)) >= 2):
            numeric_part = ln[:85]
    if not numeric_part:
        for ln in lines[12:40]:
            if _CURRENCY_AMOUNT_RE.search(ln) or len(_GENERIC_NUM_RE.findall(ln)) >= 2:
                numeric_part = ln[:85]
                break

    snippet_pieces = list(header_parts)
    if numeric_part and numeric_part not in snippet_pieces:
        snippet_pieces.append(numeric_part)
    snippet = " | ".join(snippet_pieces)
    if len(snippet) > max_snippet_chars:
        snippet = snippet[: max_snippet_chars - 3] + "..."

    meta_parts = []
    if toc_titles:
        meta_parts.append(f'toc="{"; ".join(toc_titles)[:48]}"')
    meta_parts.append(f"tbl={info['table_rows']}")
    meta_parts.append(f"num={info['num_count']}")
    if info["pct_count"]:
        meta_parts.append(f"pct={info['pct_count']}")
    meta_parts.append(f"ch={info['chars']}")

    p_num = unit.page_number or 0
    return f"P{p_num} [{' '.join(meta_parts)}]: {snippet}"


def _clean_markdown_table(md: str) -> str:
    """Compact PyMuPDF Markdown tables so tokens stay lean and cell values stay on one row."""
    cleaned_lines: List[str] = []
    for ln in md.splitlines():
        ln = ln.replace("<br>", " ").replace("<br/>", " ").strip()
        if ln:
            cleaned_lines.append(" ".join(ln.split()))
    return "\n".join(cleaned_lines)


def _compact_sorted_text(raw: str) -> str:
    """Collapse visual-layout multi-space padding from PyMuPDF sort=True into ' | ' column separators."""
    lines: List[str] = []
    for ln in (raw or "").splitlines():
        stripped = ln.strip()
        if stripped:
            lines.append(_MULTI_SPACE_RE.sub(" | ", stripped))
    return "\n".join(lines)


def _extract_table_aware_digital_page(page: pymupdf.Page) -> Tuple[str, str]:
    """
    Minimal table-aware extractor for digital PDF pages:
      - If ruled tables exist (`page.find_tables()`): column-locked Markdown tables + non-table text.
      - Otherwise: visual reading-order `page.get_text("text", sort=True)` compacted to pipe-delimited columns.
    """
    valid_tables = []
    try:
        found = page.find_tables()
        valid_tables = [t for t in (found.tables or []) if t.row_count >= 2 and t.col_count >= 2]
    except Exception as exc:
        logger.debug("find_tables() fallback on page %s: %s", page.number + 1, exc)

    if valid_tables:
        table_rects = [pymupdf.Rect(t.bbox) for t in valid_tables]
        non_table_parts: List[str] = []
        blocks = sorted(page.get_text("blocks"), key=lambda b: (round(b[1] / 6.0), b[0]))
        for b in blocks:
            if b[6] != 0:
                continue
            cx, cy = (b[0] + b[2]) * 0.5, (b[1] + b[3]) * 0.5
            if any(r.contains(pymupdf.Point(cx, cy)) for r in table_rects):
                continue
            txt = (b[4] or "").strip()
            if txt:
                non_table_parts.append(txt)

        md_blocks = []
        for idx, tb in enumerate(valid_tables, start=1):
            md = _clean_markdown_table(tb.to_markdown())
            if md:
                md_blocks.append(f"[Table {idx} ({tb.row_count}x{tb.col_count})]\n{md}")

        sections = []
        if non_table_parts:
            sections.append("\n".join(non_table_parts))
        if md_blocks:
            sections.append("\n\n".join(md_blocks))
        return "\n\n".join(sections).strip(), "markdown_table"

    return _compact_sorted_text(page.get_text("text", sort=True) or ""), "sorted_text"


_MD_TABLE_HEADER_RE = re.compile(r"^\[Table\s+\d+\s*\([^\]]+\)\]$")
_MD_SEP_LINE_RE = re.compile(r"^\|?(?:\s*:?-{2,}:?\s*\|)+\s*$")
_CONT_CUE_RE = re.compile(r"\b(?:continued|cont(?:'d|\.)?)\b|續前頁|承前頁|續上頁", re.IGNORECASE)
_CARRY_DATA_CELL_RE = re.compile(
    r"(?:[\$€£¥]|US\$|HK\$|SG\$|S\$)\s*[-+]?\d"
    r"|^\s*[-+]?\d[\d,]*(?:\.\d+)?\s*%?\s*$"
    r"|^\s*(?:20\d{2}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}/\d{1,2}(?:/\d{2,4})?)\s*$"
)
_CARRY_CURR_RE = re.compile(r"\b(USD|SGD|HKD|EUR|GBP|JPY|CNY|RMB|AUD|CAD|CHF)\b", re.IGNORECASE)


def _split_md_cells(line: str) -> List[str]:
    s = (line or "").strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip().strip("*") for c in s.split("|")]


def _looks_like_data_row(cells: List[str]) -> bool:
    non_empty = [c for c in cells if c and c not in ("-", "--", "—", "N/A")]
    if not non_empty:
        return False
    data_hits = sum(1 for c in non_empty if _CARRY_DATA_CELL_RE.search(c))
    return data_hits >= 1


def _looks_like_real_header(cells: List[str]) -> bool:
    non_empty = [c for c in cells if c]
    if len(non_empty) < 2:
        return False
    data_hits = sum(1 for c in non_empty if _CARRY_DATA_CELL_RE.search(c))
    return (data_hits / len(non_empty)) < 0.35


def _find_md_tables_in_text(text: str) -> List[Dict[str, Any]]:
    """Locate `[Table N (...)]` Markdown table blocks and their exact line spans in a PDF page."""
    lines = (text or "").splitlines()
    found: List[Dict[str, Any]] = []
    n = len(lines)
    i = 0
    while i < n:
        if not _MD_TABLE_HEADER_RE.match(lines[i].strip()):
            i += 1
            continue
        label_idx = i
        j = i + 1
        while j < n and lines[j].strip().startswith("|"):
            j += 1
        # Expect at least header line + separator line + 1 data line
        if j - (label_idx + 1) >= 2 and _MD_SEP_LINE_RE.match(lines[label_idx + 2].strip()):
            hdr_line = lines[label_idx + 1]
            sep_line = lines[label_idx + 2]
            found.append(
                {
                    "label_idx": label_idx,
                    "hdr_idx": label_idx + 1,
                    "sep_idx": label_idx + 2,
                    "end_idx": j,
                    "label": lines[label_idx].strip(),
                    "hdr_line": hdr_line,
                    "sep_line": sep_line,
                    "hdr_cells": _split_md_cells(hdr_line),
                    "col_count": len(_split_md_cells(hdr_line)),
                }
            )
        i = j
    return found


def carry_forward_cross_page_table_headers(units: List[PageUnit]) -> int:
    """
    PDF-only (<1ms) deterministic header carry-forward for cross-page tables:
    When Page k+1 starts a Markdown table with the exact same column count as Page k's last
    table, and PyMuPDF mistakenly promoted Page k+1's first data row above `|---|` (headless
    continuation), restore Page k's true header above `|---|` and demote the promoted row
    back into the first data row. Chains automatically across 3+ consecutive pages.
    """
    repaired_count = 0
    for idx in range(1, len(units)):
        prev_u = units[idx - 1]
        curr_u = units[idx]
        if prev_u.page_number is None or curr_u.page_number is None:
            continue
        if curr_u.page_number != prev_u.page_number + 1:
            continue

        prev_tables = _find_md_tables_in_text(prev_u.text)
        curr_tables = _find_md_tables_in_text(curr_u.text)
        if not prev_tables or not curr_tables:
            continue

        prev_tb = prev_tables[-1]
        curr_tb = curr_tables[0]

        if prev_tb["col_count"] != curr_tb["col_count"] or prev_tb["col_count"] < 2:
            continue
        if not _looks_like_real_header(prev_tb["hdr_cells"]):
            continue

        prev_norm = [c.lower() for c in prev_tb["hdr_cells"]]
        curr_norm = [c.lower() for c in curr_tb["hdr_cells"]]
        # Skip if Page k+1 already repeated the column header verbatim or near-verbatim
        if prev_norm == curr_norm:
            continue

        curr_lines = curr_u.text.splitlines()
        pre_table_text = "\n".join(curr_lines[: curr_tb["label_idx"]])
        has_cont_cue = bool(_CONT_CUE_RE.search(pre_table_text))

        is_headless = _looks_like_data_row(curr_tb["hdr_cells"]) or (
            has_cont_cue and not _looks_like_real_header(curr_tb["hdr_cells"])
        )
        if not is_headless:
            continue

        # Rewrite: insert true header from Page k above `|---|`, and rescue curr's top line as row 1
        new_label = f"[Table 1 (continued from Page {prev_u.page_number}, {curr_tb['col_count']} cols)]"
        rebuilt = (
            curr_lines[: curr_tb["label_idx"]]
            + [new_label, prev_tb["hdr_line"], curr_tb["sep_line"], curr_tb["hdr_line"]]
            + curr_lines[curr_tb["sep_idx"] + 1 :]
        )
        curr_u.text = "\n".join(rebuilt)
        sig = f"header_carry_from_p{prev_u.page_number}"
        if sig not in curr_u.matched_signals:
            curr_u.matched_signals.append(sig)
        repaired_count += 1

    return repaired_count


def build_cross_chunk_pdf_context(prev_unit: PageUnit, curr_unit: PageUnit) -> str:
    """
    Build a compact 1-line (~25 token) context bridge when consecutive PDF pages are split
    across adjacent LLM chunks so column headers, currency, and section context carry over.
    """
    if prev_unit.page_number is None or curr_unit.page_number is None:
        return ""
    if curr_unit.page_number != prev_unit.page_number + 1:
        return ""

    parts: List[str] = []
    prev_tables = _find_md_tables_in_text(prev_unit.text)
    if prev_tables:
        last_tb = prev_tables[-1]
        if _looks_like_real_header(last_tb["hdr_cells"]):
            parts.append("Last table header: " + " | ".join(last_tb["hdr_cells"]))

    # Include currency hint from prev page if present
    curr_match = _CARRY_CURR_RE.search(prev_unit.text or "")
    if curr_match:
        parts.append(f"Currency cue: {curr_match.group(1).upper()}")

    # Include top non-table heading from prev page
    for ln in (prev_unit.text or "").splitlines()[:8]:
        s = ln.strip()
        if s and not s.startswith("|") and not s.startswith("[Table ") and 4 <= len(s) <= 80:
            parts.append(f"Prev section: {s}")
            break

    if not parts:
        return ""
    return f"[Continued context from Page {prev_unit.page_number}: " + " | ".join(parts) + "]"


async def extract_and_triage_pdf_pages(
    pdf_bytes: bytes,
    cfg: ConfigNode,
    ocr_client: PaddleOCRClient,
    budget: DeadlineBudget,
    doc_type_hint: Optional[str] = None,
    schema: Optional[dict[str, Any]] = None,
    filename: str = "document.pdf",
    timings: Optional[Dict[str, float]] = None,
    qwen_client: Optional[Any] = None,
    triage_mode: Optional[str] = None,
) -> Tuple[List[PageUnit], int, bool, int, List[str]]:
    """
    Parse a PDF into PageUnits.

    Returns:
        (selected_units, total_pages, used_large_triage, ocr_pages_count, warnings)
    """
    warnings: List[str] = []
    t_parse_start = time.perf_counter()
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    total_pages = len(doc)
    if total_pages == 0:
        doc.close()
        return [], 0, False, 0, ["PDF contains 0 pages"]

    is_large_pdf = total_pages > cfg.pdf.large_pdf_page_threshold
    pages: List[PageUnit] = []
    pages_needing_ocr: List[int] = []

    # Step 1: Fast PyMuPDF embedded text probe across all pages (~5-20ms even for 100 pages)
    for idx in range(total_pages):
        page = doc[idx]
        embedded_text = (page.get_text("text") or "").strip()
        unit = PageUnit(
            unit_id=f"page_{idx + 1}",
            page_number=idx + 1,
            section_or_sheet=f"Page {idx + 1}",
            text=embedded_text,
        )
        pages.append(unit)

        needs_ocr = len(embedded_text) < cfg.pdf.min_embedded_chars_per_page
        if is_large_pdf and cfg.pdf.force_paddle_ocr_for_large_pdf:
            needs_ocr = True
        if needs_ocr:
            pages_needing_ocr.append(idx)
    parse_sec = time.perf_counter() - t_parse_start

    # Step 2: Run OCR on scanned pages (whole-PDF centralized OCR fast path when provider == coordinator)
    t_ocr_start = time.perf_counter()
    ocr_pages_count = 0
    if pages_needing_ocr and getattr(ocr_client, "supports_whole_pdf_ocr", False) and len(pages_needing_ocr) > 1:
        whole_timeout = min(
            float(getattr(ocr_client, "default_timeout", 60.0)),
            max(8.0, budget.remaining_soft * 0.55),
        )
        try:
            pdf_ocr_map = await ocr_client.ocr_pdf_file(
                pdf_bytes,
                filename=filename,
                timeout=whole_timeout,
            )
            if pdf_ocr_map:
                remaining_after_whole: List[int] = []
                for p_idx in pages_needing_ocr:
                    txt = (pdf_ocr_map.get(p_idx + 1) or "").strip()
                    if txt:
                        pages[p_idx].text = txt
                        pages[p_idx].ocr_used = True
                        ocr_pages_count += 1
                    else:
                        remaining_after_whole.append(p_idx)
                pages_needing_ocr = remaining_after_whole
        except Exception as exc:
            warnings.append(f"Coordinator whole-PDF OCR failed ({exc}); falling back to per-page OCR.")
            logger.warning("Coordinator whole-PDF OCR failed for %s: %s", filename, exc)

    if pages_needing_ocr:
        scan_order = _priority_scan_order(pages_needing_ocr)
        # Allocate at most 48% of remaining soft budget to OCR triage so Qwen3.8 always has time
        ocr_deadline_elapsed = budget.elapsed + min(24.0, budget.remaining_soft * 0.48)
        batch_size = max(4, cfg.paddle_ocr.batch_concurrency * 2)

        for start in range(0, len(scan_order), batch_size):
            if budget.elapsed >= ocr_deadline_elapsed:
                skipped = len(scan_order) - start
                warnings.append(
                    f"SLA guard stopped PaddleOCR triage after {ocr_pages_count} scanned pages "
                    f"({skipped} lower-priority pages skipped to preserve LLM extraction time)."
                )
                break

            batch_indices = scan_order[start : start + batch_size]
            batch_payload: List[Tuple[str, bytes]] = []
            for p_idx in batch_indices:
                jpeg_bytes, orig_sz, res_sz = render_pdf_page_to_jpeg(
                    doc[p_idx],
                    dpi=cfg.pdf.render_dpi,
                    max_dimension=min(cfg.image.max_dimension, cfg.pdf.triage_render_max_dim),
                    jpeg_quality=cfg.image.jpeg_quality,
                )
                pages[p_idx].image_jpeg_bytes = jpeg_bytes
                pages[p_idx].original_size = orig_sz
                pages[p_idx].resized_size = res_sz
                batch_payload.append((pages[p_idx].unit_id, jpeg_bytes))

            remaining_for_call = max(3.0, ocr_deadline_elapsed - budget.elapsed)
            try:
                ocr_map = await ocr_client.ocr_batch(
                    batch_payload,
                    timeout=min(cfg.paddle_ocr.timeout_sec, remaining_for_call + 2.0),
                    chunk_size=batch_size,
                )
                for p_idx in batch_indices:
                    uid = pages[p_idx].unit_id
                    ocr_text = (ocr_map.get(uid) or "").strip()
                    if ocr_text:
                        pages[p_idx].text = ocr_text
                    pages[p_idx].ocr_used = True
                    ocr_pages_count += 1
            except Exception as exc:
                warnings.append(f"PaddleOCR batch failed on pages {[i + 1 for i in batch_indices]}: {exc}")
                logger.warning("PaddleOCR batch failed: %s", exc)
                break

    ocr_sec = time.perf_counter() - t_ocr_start

    # Step 3: Score all pages (rule + language-agnostic structural geometry) & select top-K if > 9 pages
    t_triage_start = time.perf_counter()
    active_schema = schema or load_extraction_schema(cfg)
    active_triage_mode = (triage_mode or str(cfg.pdf.get("triage_mode", "hybrid_llm"))).strip().lower()
    if active_triage_mode not in ("hybrid_llm", "rule"):
        active_triage_mode = "rule"

    keywords_by_cat = _load_schema_keywords_by_category(active_schema)
    dominant_doc_types: Set[str] = set()
    repeated_keywords: Set[str] = set()
    if is_large_pdf:
        dominant_doc_types, repeated_keywords = _analyze_document_triage_profile(
            pages, keywords_by_cat, doc_type_hint=doc_type_hint
        )

    toc_by_page, toc_summary = _extract_pdf_toc_by_page(doc) if is_large_pdf else ({}, "")
    struct_by_page: Dict[int, Dict[str, Any]] = {}

    for unit in pages:
        score, sigs = score_financial_page(
            unit.text,
            doc_type_hint=doc_type_hint,
            keywords_by_cat=keywords_by_cat,
            dominant_doc_types=dominant_doc_types,
            repeated_keywords=repeated_keywords,
        )
        unit.signal_score = score
        unit.matched_signals = sigs
        if is_large_pdf and unit.page_number is not None:
            struct_by_page[unit.page_number] = compute_structural_features(unit.text)

    used_llm_router = False
    if is_large_pdf:
        base_cap = int(cfg.pdf.max_selected_pages)
        dense_cap = max(base_cap, int(cfg.pdf.get("dense_max_selected_pages", base_cap)))
        very_large_threshold = int(cfg.pdf.get("very_large_pdf_page_threshold", 50))
        very_large_cap = max(dense_cap, int(cfg.pdf.get("very_large_max_selected_pages", 16)))
        if total_pages > very_large_threshold:
            dense_cap = very_large_cap
        dense_min_score = float(cfg.pdf.get("dense_page_signal_score", 18.0))
        target_cap = dense_cap if budget.remaining_soft >= 30.0 else base_cap

        selected: List[PageUnit] = []
        if active_triage_mode == "hybrid_llm" and qwen_client is not None:
            # Stage 0: language-agnostic structural + rule candidate pool (keeps non-English financial tables too!)
            max_candidates = max(target_cap + 4, int(cfg.pdf.get("triage_llm_max_candidates", 40)))
            non_empty = [u for u in pages if u.text and len(u.text.strip()) >= 15]
            if len(non_empty) <= base_cap:
                selected = sorted(non_empty, key=lambda u: u.page_number or 0)
            elif budget.remaining_soft >= 14.0:
                def _combined_cand_score(u: PageUnit) -> float:
                    st = struct_by_page.get(u.page_number or 0, {})
                    toc_bonus = 2.0 if toc_by_page.get(u.page_number or 0) else 0.0
                    return max(u.signal_score, float(st.get("struct_score", 0.0)) + toc_bonus)

                candidates = sorted(non_empty, key=lambda u: (-_combined_cand_score(u), u.page_number or 0))[:max_candidates]
                # Preserve natural page order so LLM router sees multi-page table continuations
                candidates.sort(key=lambda u: u.page_number or 0)
                fingerprints = [
                    build_page_fingerprint(
                        u,
                        toc_titles=toc_by_page.get(u.page_number or 0),
                        struct_info=struct_by_page.get(u.page_number or 0),
                    )
                    for u in candidates
                ]
                valid_page_nums = {u.page_number for u in candidates if u.page_number is not None}
                try:
                    routed_nums = await qwen_client.select_triage_pages(
                        page_fingerprints=fingerprints,
                        valid_pages=valid_page_nums,
                        max_pages=target_cap,
                        filename=filename,
                        total_pages=total_pages,
                        budget=budget,
                        doc_type_hint=doc_type_hint,
                        toc_summary=toc_summary,
                        max_tokens=int(cfg.pdf.get("triage_llm_max_tokens", 160)),
                        timeout_sec=float(cfg.pdf.get("triage_llm_timeout_sec", 12.0)),
                    )
                    if routed_nums:
                        by_num = {u.page_number: u for u in pages if u.page_number is not None}
                        selected = [by_num[n] for n in routed_nums if n in by_num]
                        used_llm_router = bool(selected)
                        for u in selected:
                            if "llm_router" not in u.matched_signals:
                                u.matched_signals.append("llm_router")
                except Exception as exc:
                    warnings.append(f"Hybrid LLM triage router fell back to rule ranking ({exc}).")
                    logger.warning("Hybrid LLM triage router failed for %s: %s", filename, exc)

        if not selected:
            # Deterministic fallback (also primary path when triage_mode == 'rule')
            def _fallback_score(u: PageUnit) -> float:
                if active_triage_mode == "hybrid_llm":
                    st = struct_by_page.get(u.page_number or 0, {})
                    return max(u.signal_score, float(st.get("struct_score", 0.0)))
                return u.signal_score

            ranked = sorted(pages, key=lambda u: (-_fallback_score(u), u.page_number or 0))
            qualified = [u for u in ranked if _fallback_score(u) >= cfg.pdf.min_page_signal_score]
            if not qualified:
                # Fallback: never return 0 pages on unusual documents; take top 3 non-empty pages
                qualified = [u for u in ranked if u.text.strip()][:3]
                warnings.append("No pages exceeded signal threshold; fell back to top non-empty pages.")

            selected = list(qualified[:base_cap])
            if dense_cap > base_cap and budget.remaining_soft >= 30.0:
                extras = [u for u in qualified[base_cap:dense_cap] if _fallback_score(u) >= dense_min_score]
                selected.extend(extras)
            selected.sort(key=lambda u: u.page_number or 0)
    else:
        # Small PDF (<= 9 pages): keep all non-empty pages
        selected = [u for u in pages if u.text.strip() or u.image_jpeg_bytes is not None]
        if not selected:
            selected = pages[: cfg.pdf.max_selected_pages]

    triage_sec = time.perf_counter() - t_triage_start
    if timings is not None:
        timings["triage_mode"] = active_triage_mode
        timings["triage_llm_used"] = used_llm_router

    # Step 4: Table-aware Markdown extraction on selected digital pages (simple 2-path: digital Markdown vs scanned OCR)
    t_table_start = time.perf_counter()
    table_aware = bool(cfg.pdf.get("table_aware_extraction", True))

    for unit in selected:
        if unit.ocr_used:
            unit.parse_tier = "paddle_ocr"
        elif table_aware and unit.page_number is not None and budget.has_soft_budget(min_needed_sec=6.0):
            rich_text, tier = _extract_table_aware_digital_page(doc[unit.page_number - 1])
            if rich_text:
                unit.text = rich_text
            unit.parse_tier = tier
        else:
            unit.parse_tier = "sorted_text"

        if cfg.llm.prefer_vision_for_pdf and unit.image_jpeg_bytes is None and unit.page_number is not None:
            jpeg_bytes, orig_sz, res_sz = render_pdf_page_to_jpeg(
                doc[unit.page_number - 1],
                dpi=cfg.pdf.render_dpi,
                max_dimension=cfg.image.max_dimension,
                jpeg_quality=cfg.image.jpeg_quality,
            )
            unit.image_jpeg_bytes = jpeg_bytes
            unit.original_size = orig_sz
            unit.resized_size = res_sz

    # Step 5: PDF-only cross-page table header carry-forward (<1ms, rescues headless continuations)
    if table_aware and len(selected) >= 2:
        carried = carry_forward_cross_page_table_headers(selected)
        if timings is not None and carried > 0:
            timings["header_carry_pages"] = carried

    parse_sec += time.perf_counter() - t_table_start
    doc.close()
    if timings is not None:
        timings["parse_sec"] = round(parse_sec, 3)
        timings["ocr_sec"] = round(ocr_sec, 3)
        timings["triage_sec"] = round(triage_sec, 3)
    return selected, total_pages, is_large_pdf, ocr_pages_count, warnings
