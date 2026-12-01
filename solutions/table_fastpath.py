"""
Homogeneous Table Header-Mapper + Python Row Emitter (Lever #1).

For clean multi-row financial tables (e.g., 20-200 row brokerage holdings, Excel portfolios,
multi-year policy cash-value schedules), LLM maps ONLY the column headers from a 4-row sample
in one tiny call (~1-2s), and Python deterministically emits all rows in milliseconds with
zero transcription hallucination and zero max_tokens truncation.

Safety guarantees:
  - Mixed-section big tables are split on section-divider rows before homogeneity checks.
  - Non-rectangular, key-value, retail bank transaction logs, or heterogeneous-row tables
    fail either the deterministic Homogeneity Gate or the LLM's `use_fastpath` check and
    automatically stay in residual PageUnits for full LLM extraction (zero data loss).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from utils.models import (
    ExtractedRecord,
    PageUnit,
    normalize_doc_type,
    parse_numeric_value,
)

_EXCEL_BLOCK_RE = re.compile(r"^\[Sheet:\s+[^\]]+\](?:\s*\(cont\.\))?$")
_PDF_TABLE_BLOCK_RE = re.compile(r"^\[Table\s+\d+\s*\([^\]]+\)\]$")
_MD_SEP_RE = re.compile(r"^\|?(?:\s*:?-{2,}:?\s*\|)+\s*$")
_CURRENCY_CODE_RE = re.compile(r"\b(USD|SGD|HKD|EUR|GBP|JPY|CNY|RMB|AUD|CAD|CHF|TWD|MYR)\b", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"\b(20\d{2}[-/]\d{2}[-/]\d{2})\b")
_EMPTY_CELL_VALS = {"", "-", "--", "—", "–", "n/a", "na", "nil", "none", "null"}

_TXN_DATE_HDR_RE = re.compile(r"\b(?:date|txn\s*date|trans(?:action)?\s*date|post(?:ing)?\s*date)\b", re.IGNORECASE)
_TXN_DESC_HDR_RE = re.compile(r"\b(?:description|details|particulars|merchant|narrative|memo)\b", re.IGNORECASE)
_TXN_DEBIT_HDR_RE = re.compile(r"\b(?:withdrawal|withdrawals|debit|debits|paid\s*out|outflow)\b", re.IGNORECASE)
_TXN_CREDIT_HDR_RE = re.compile(r"\b(?:deposit|deposits|credit|credits|paid\s*in|inflow)\b", re.IGNORECASE)
_TOTAL_WORD_RE = re.compile(r"\b(?:total|subtotal|grand\s*total|sum)\b", re.IGNORECASE)


@dataclass
class CandidateTable:
    """A homogeneous tabular block extracted from a PageUnit for header-mapping fast path."""

    table_id: str
    unit_idx: int
    page_number: Optional[int]
    section_or_sheet: str
    block_label: str
    section_subtitle: str
    context_hint: str
    headers: List[str]
    rows: List[List[str]]
    raw_block_text: str
    homogeneity_info: Dict[str, Any] = field(default_factory=dict)


def _split_pipe_row(line: str, is_markdown: bool = False) -> List[str]:
    s = line.strip()
    if is_markdown:
        if s.startswith("|"):
            s = s[1:]
        if s.endswith("|"):
            s = s[:-1]
    return [cell.strip().strip("*") for cell in s.split("|")]


def _is_pure_numeric_cell(cell: str) -> bool:
    s = (cell or "").strip()
    if not s or s.lower() in _EMPTY_CELL_VALS:
        return False
    # Reject dates like 2026-10-31 or 09/01 as pure metric numbers
    if re.fullmatch(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}", s) or re.fullmatch(r"\d{1,2}/\d{1,2}(?:/\d{2,4})?", s):
        return False
    # Reject ticker codes like 0700.HK or account masks like *****4892
    if re.search(r"[A-Za-z]{2,}", s) and not re.search(
        r"\b(?:USD|SGD|HKD|EUR|GBP|JPY|CNY|RMB|AUD|CAD|CHF|M|K|B|mn|bn)\b",
        s,
        re.IGNORECASE,
    ):
        return False
    if "*" in s:
        return False
    return parse_numeric_value(s) is not None


def _is_section_divider_row(row: List[str]) -> Optional[str]:
    """
    Detect interior section-header rows inside a mixed big table
    (e.g., `Equities | | | | |` where only 1 non-numeric text cell is populated).
    """
    non_empty = [(i, c.strip()) for i, c in enumerate(row) if c.strip() and c.strip().lower() not in _EMPTY_CELL_VALS]
    if len(non_empty) != 1:
        return None
    idx, text = non_empty[0]
    if idx > 1 or len(text) < 3 or len(text) > 70:
        return None
    if _TOTAL_WORD_RE.search(text):
        return None
    if parse_numeric_value(text) is not None and any(ch.isdigit() for ch in text):
        return None
    if sum(1 for ch in text if ch.isalpha()) < 3:
        return None
    return text


def split_mixed_table_sections(
    headers: List[str],
    rows: List[List[str]],
) -> List[Tuple[str, List[List[str]]]]:
    """
    Split a table on interior section-divider sub-rows so mixed-section tables
    can be evaluated independently per homogeneous sub-block.
    """
    sections: List[Tuple[str, List[List[str]]]] = []
    current_subtitle = ""
    current_rows: List[List[str]] = []

    for row in rows:
        divider = _is_section_divider_row(row)
        if divider is not None:
            if current_rows:
                sections.append((current_subtitle, current_rows))
                current_rows = []
            current_subtitle = divider
            continue
        current_rows.append(row)

    if current_rows:
        sections.append((current_subtitle, current_rows))
    return sections


def _is_bank_transaction_ledger(headers: List[str]) -> bool:
    joined = " | ".join(h.strip() for h in headers)
    has_date = bool(_TXN_DATE_HDR_RE.search(joined))
    has_desc = bool(_TXN_DESC_HDR_RE.search(joined))
    has_debit = bool(_TXN_DEBIT_HDR_RE.search(joined))
    has_credit = bool(_TXN_CREDIT_HDR_RE.search(joined))
    return has_date and has_desc and (has_debit or has_credit)


def check_table_homogeneity(
    headers: List[str],
    rows: List[List[str]],
    *,
    min_rows: int = 5,
    min_cols: int = 3,
    max_cols: int = 18,
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    Deterministic Homogeneity Gate: decides if a rectangular table is clean enough
    for LLM header mapping + Python row emission.
    """
    n_cols = len(headers)
    n_rows = len(rows)
    info: Dict[str, Any] = {"n_rows": n_rows, "n_cols": n_cols}

    if n_rows < min_rows:
        return False, f"too_few_rows:{n_rows}<{min_rows}", info
    if n_cols < min_cols or n_cols > max_cols:
        return False, f"col_count_out_of_range:{n_cols}", info

    non_empty_headers = [h for h in headers if h.strip()]
    if len(non_empty_headers) < 2:
        return False, "weak_header_row", info

    numeric_headers = sum(1 for h in non_empty_headers if _is_pure_numeric_cell(h))
    if numeric_headers / len(non_empty_headers) >= 0.5:
        return False, "numeric_header_row", info

    if _is_bank_transaction_ledger(headers):
        return False, "bank_transaction_ledger", info

    # Rectangular consistency (allow <= 1 trailing empty cell variance)
    aligned = sum(1 for r in rows if abs(len(r) - n_cols) <= 1)
    rect_ratio = aligned / n_rows
    info["rectangular_ratio"] = round(rect_ratio, 3)
    if rect_ratio < 0.85:
        return False, f"irregular_columns:{rect_ratio:.2f}", info

    # Pad/trim rows to n_cols for column-level profiling
    norm_rows = [
        (r + [""] * max(0, n_cols - len(r)))[:n_cols]
        for r in rows
    ]

    # Reject sparse 3-col key-value cards (e.g. "Beginning Balance | | $5,247.83")
    if n_cols == 3:
        col1_nonempty = sum(1 for r in norm_rows if r[1].strip() and r[1].strip().lower() not in _EMPTY_CELL_VALS)
        if col1_nonempty / n_rows < 0.25:
            return False, "sparse_key_value_card", info

    # Check numeric column density (excluding total rows so missing qty/price on totals don't skew)
    data_rows_for_profile = [
        r for r in norm_rows if not (r[0] and _TOTAL_WORD_RE.search(r[0]))
    ] or norm_rows
    strong_numeric_cols = 0
    for c in range(n_cols):
        vals = [r[c].strip() for r in data_rows_for_profile if r[c].strip() and r[c].strip().lower() not in _EMPTY_CELL_VALS]
        if not vals:
            continue
        num_hits = sum(1 for v in vals if _is_pure_numeric_cell(v))
        if len(vals) >= max(2, int(len(data_rows_for_profile) * 0.4)) and (num_hits / len(vals)) >= 0.60:
            strong_numeric_cols += 1

    info["strong_numeric_cols"] = strong_numeric_cols
    if strong_numeric_cols < 1:
        return False, "no_numeric_columns", info

    return True, "homogeneous_table", info


def _parse_blocks_from_unit_text(text: str) -> List[Tuple[str, str, List[str], List[List[str]], str]]:
    """
    Extract raw table blocks from a PageUnit's text.
    Returns list of `(block_label, context_hint, headers, rows, raw_block_text)`.
    Supports both Excel `[Sheet: ...]` pipe tables and PDF `[Table N (...)]` Markdown tables.
    """
    lines = (text or "").splitlines()
    blocks: List[Tuple[str, str, List[str], List[List[str]], str]] = []
    n = len(lines)
    i = 0

    while i < n:
        stripped = lines[i].strip()
        is_excel = bool(_EXCEL_BLOCK_RE.match(stripped))
        is_pdf_md = bool(_PDF_TABLE_BLOCK_RE.match(stripped))
        if not (is_excel or is_pdf_md):
            i += 1
            continue

        block_label = stripped
        ctx_lines = [ln.strip() for ln in lines[max(0, i - 4) : i] if ln.strip() and "|" not in ln]
        context_hint = " | ".join(ctx_lines)[-300:]

        j = i + 1
        table_lines: List[str] = []
        while j < n:
            s = lines[j].strip()
            if not s:
                break
            if _EXCEL_BLOCK_RE.match(s) or _PDF_TABLE_BLOCK_RE.match(s):
                break
            if "|" not in s:
                break
            table_lines.append(lines[j])
            j += 1

        raw_block_text = "\n".join(lines[i:j])
        if len(table_lines) >= 2:
            if is_pdf_md:
                parsed_rows: List[List[str]] = []
                for ln in table_lines:
                    if _MD_SEP_RE.match(ln.strip()):
                        continue
                    parsed_rows.append(_split_pipe_row(ln, is_markdown=True))
            else:
                parsed_rows = [_split_pipe_row(ln, is_markdown=False) for ln in table_lines]

            if len(parsed_rows) >= 2:
                headers = parsed_rows[0]
                data_rows = parsed_rows[1:]
                blocks.append((block_label, context_hint, headers, data_rows, raw_block_text))

        i = j

    return blocks


def extract_candidate_tables(
    units: Sequence[PageUnit],
    *,
    min_rows: int = 5,
    max_tables: int = 12,
) -> Tuple[List[CandidateTable], List[Dict[str, Any]]]:
    """
    Scan PageUnits for homogeneous tabular blocks eligible for the Lever #1 header-mapping fast path.
    Returns `(eligible_tables, rejected_log)`.
    """
    candidates: List[CandidateTable] = []
    rejected: List[Dict[str, Any]] = []
    t_counter = 0

    for u_idx, unit in enumerate(units):
        blocks = _parse_blocks_from_unit_text(unit.text)
        for block_label, context_hint, headers, data_rows, raw_block_text in blocks:
            n_cols = len(headers)
            norm_rows = [
                (r + [""] * max(0, n_cols - len(r)))[:n_cols]
                for r in data_rows
                if any(c.strip() for c in r)
            ]

            sub_sections = split_mixed_table_sections(headers, norm_rows)
            if len(sub_sections) == 1:
                subtitle, sub_rows = sub_sections[0]
                ok, reason, info = check_table_homogeneity(headers, sub_rows, min_rows=min_rows)
                if ok and len(candidates) < max_tables:
                    candidates.append(
                        CandidateTable(
                            table_id=f"t{t_counter}",
                            unit_idx=u_idx,
                            page_number=unit.page_number,
                            section_or_sheet=unit.section_or_sheet,
                            block_label=block_label,
                            section_subtitle=subtitle,
                            context_hint=context_hint,
                            headers=headers,
                            rows=sub_rows,
                            raw_block_text=raw_block_text,
                            homogeneity_info=info,
                        )
                    )
                    t_counter += 1
                else:
                    rejected.append(
                        {
                            "section": unit.section_or_sheet,
                            "block": block_label,
                            "reason": reason,
                            **info,
                        }
                    )
            else:
                # Mixed-section big table: only accept fastpath if ALL substantial sections are homogeneous,
                # otherwise keep raw_block_text intact for full LLM to avoid partial stripping complexity.
                all_sub_ok = True
                staged: List[CandidateTable] = []
                for sub_idx, (subtitle, sub_rows) in enumerate(sub_sections):
                    ok, reason, info = check_table_homogeneity(headers, sub_rows, min_rows=min_rows)
                    if not ok:
                        all_sub_ok = False
                        rejected.append(
                            {
                                "section": unit.section_or_sheet,
                                "block": f"{block_label}::{subtitle or sub_idx}",
                                "reason": f"mixed_section_fallback:{reason}",
                                **info,
                            }
                        )
                        break
                    staged.append(
                        CandidateTable(
                            table_id=f"t{t_counter + sub_idx}",
                            unit_idx=u_idx,
                            page_number=unit.page_number,
                            section_or_sheet=unit.section_or_sheet,
                            block_label=block_label,
                            section_subtitle=subtitle,
                            context_hint=context_hint,
                            headers=headers,
                            rows=sub_rows,
                            raw_block_text=raw_block_text,
                            homogeneity_info={**info, "split_section_count": len(sub_sections)},
                        )
                    )
                if all_sub_ok and staged and (len(candidates) + len(staged) <= max_tables):
                    candidates.extend(staged)
                    t_counter += len(staged)

    return candidates, rejected


def build_header_mapping_prompts(
    tables: Sequence[CandidateTable],
    schema: Dict[str, Any],
    doc_type_hint: Optional[str] = None,
) -> Tuple[str, str]:
    """
    Build a compact system + user prompt asking Qwen3.8 to map ONLY column headers
    (never regenerate data rows) into active YAML schema categories & metric_keys.
    """
    doc_types: Dict[str, Any] = schema.get("document_types") or {}
    schema_lines: List[str] = []
    for dt, spec in doc_types.items():
        if not isinstance(spec, dict):
            continue
        keys = list((spec.get("keys") or {}).keys())
        if keys:
            schema_lines.append(f"- {dt}: {', '.join(keys)}")

    system_prompt = (
        "You are a precision financial table-header schema mapper.\n"
        "You DO NOT extract rows. You ONLY map column indices (0-based) of each homogeneous table "
        "to the target schema so deterministic Python code can emit all rows with 0 errors.\n\n"
        "Target schema categories & allowed `metric_key` names:\n"
        + "\n".join(schema_lines)
        + "\n\nStrict rules:\n"
        "1. Set `\"use_fastpath\": true` ONLY when ALL rows in that table share ONE `document_type` and consistent column semantics "
        "(e.g., equity holdings, bond holdings, bank accounts, insurance policies, startup fundings, liabilities, yearly policy schedules).\n"
        "2. Set `\"use_fastpath\": false` if:\n"
        "   - Rows mix different `document_type`s or product wrappers in one table (e.g., SRS + CPF + T-Bill + FCN mixed together),\n"
        "   - It is a retail bank transaction log (individual purchases/transfers),\n"
        "   - It is a key-value summary card where each row is a different metric name.\n"
        "3. Every `metric_key` MUST come from the allowed keys list above for the chosen `document_type`.\n"
        "4. `entity_cols`: 0-based indices of ticker/name/insurer/account/lender columns identifying each row.\n"
        "5. `currency_col`: 0-based index of currency column, or `null` if currency is in headers/symbols (set `default_currency` like \"USD\"/\"SGD\"/\"HKD\" or \"\").\n"
        "6. `date_col`: 0-based index of as-of/statement/investment date column, or `null` (set `default_date` if visible in context, else \"\").\n"
        "7. `notes_cols`: optional 0-based indices for broker/account/status/remarks columns.\n"
        "8. `metrics`: array of `{\"col\": int, \"metric_key\": str, \"unit\": str}` for ONLY financial metric columns (skip text/ID/date columns).\n"
        "9. Output ONLY compact minified JSON (no markdown fences, no commentary):\n"
        '{"tables":[{"table_id":"t0","use_fastpath":true,"document_type":"investment","entity_cols":[0,1],"currency_col":null,"default_currency":"USD","date_col":8,"default_date":"","notes_cols":[2],"metrics":[{"col":3,"metric_key":"shares","unit":"shares"},{"col":6,"metric_key":"market_value","unit":""}]}]}'
    )

    user_parts: List[str] = []
    if doc_type_hint:
        user_parts.append(f"Optional document_type hint: {doc_type_hint}")
    user_parts.append(f"Map the {len(tables)} candidate table(s) below:")

    for tb in tables:
        hdr_indexed = " | ".join(f"[{idx}] {h}" for idx, h in enumerate(tb.headers))
        sample_rows = tb.rows[:3]
        if len(tb.rows) > 3:
            sample_rows = sample_rows + [tb.rows[-1]]
        user_parts.append(f"\n### table_id={tb.table_id} | sheet={tb.section_or_sheet} | rows={len(tb.rows)}")
        if tb.section_subtitle:
            user_parts.append(f"Sub-section: {tb.section_subtitle}")
        if tb.context_hint:
            user_parts.append(f"Context: {tb.context_hint}")
        user_parts.append(f"Headers: {hdr_indexed}")
        for r_idx, r in enumerate(sample_rows, start=1):
            tag = "LastRow" if (len(tb.rows) > 3 and r_idx == len(sample_rows)) else f"Row{r_idx}"
            user_parts.append(f"{tag}: " + " | ".join(r))

    return system_prompt, "\n".join(user_parts)


def parse_header_mapping_response(raw_text: str) -> Dict[str, Dict[str, Any]]:
    """Parse compact JSON header mapping response into `{table_id: mapping_dict}`."""
    if not raw_text:
        return {}
    text = raw_text.strip()
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()

    parsed: Any = None
    for s_ch, e_ch in (("{", "}"), ("[", "]")):
        s = text.find(s_ch)
        e = text.rfind(e_ch)
        if s != -1 and e > s:
            try:
                parsed = json.loads(text[s : e + 1])
                break
            except json.JSONDecodeError:
                continue
    if parsed is None:
        return {}

    items: List[Any] = []
    if isinstance(parsed, dict) and isinstance(parsed.get("tables"), list):
        items = parsed["tables"]
    elif isinstance(parsed, list):
        items = parsed
    elif isinstance(parsed, dict) and parsed.get("table_id"):
        items = [parsed]

    out: Dict[str, Dict[str, Any]] = {}
    for entry in items:
        if isinstance(entry, dict) and entry.get("table_id"):
            out[str(entry["table_id"])] = entry
    return out


def _infer_currency_from_text(text: str) -> str:
    if not text:
        return ""
    m = _CURRENCY_CODE_RE.search(text)
    if m:
        code = m.group(1).upper()
        return "CNY" if code == "RMB" else code
    if "HK$" in text:
        return "HKD"
    if "S$" in text or "SG$" in text:
        return "SGD"
    if "US$" in text or "$" in text:
        return "USD"
    if "€" in text:
        return "EUR"
    if "£" in text:
        return "GBP"
    if "¥" in text:
        return "JPY"
    return ""


def _valid_col_idx(val: Any, n_cols: int) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        idx = int(val)
    except (TypeError, ValueError):
        return None
    return idx if 0 <= idx < n_cols else None


def emit_records_from_table_mapping(
    table: CandidateTable,
    mapping: Dict[str, Any],
    *,
    client_name: str,
    source_file: str,
    schema: Dict[str, Any],
    doc_type_hint: Optional[str] = None,
) -> List[ExtractedRecord]:
    """
    Deterministically emit `ExtractedRecord` objects for ALL rows in `table`
    using the validated LLM header mapping.
    """
    if not mapping or not bool(mapping.get("use_fastpath")):
        return []

    n_cols = len(table.headers)
    allowed_types = set((schema.get("document_types") or {}).keys())
    doc_type = normalize_doc_type(
        mapping.get("document_type") or doc_type_hint,
        allowed_types=allowed_types or None,
    )

    raw_metrics = mapping.get("metrics")
    if not isinstance(raw_metrics, list) or not raw_metrics:
        return []

    # Strict schema key validation against active YAML schema (prevents hallucinated metric_keys)
    doc_types_spec = schema.get("document_types") or {}
    type_keys = set((doc_types_spec.get(doc_type) or {}).get("keys", {}).keys())
    all_schema_keys = {
        str(k).strip().lower()
        for spec in doc_types_spec.values()
        if isinstance(spec, dict)
        for k in (spec.get("keys") or {}).keys()
    }
    strict_allowed_keys = {k.strip().lower() for k in type_keys} if type_keys else all_schema_keys

    # Validate metric columns
    valid_metrics: List[Dict[str, Any]] = []
    seen_cols: set[int] = set()
    for m in raw_metrics:
        if not isinstance(m, dict):
            continue
        col_idx = _valid_col_idx(m.get("col"), n_cols)
        m_key = str(m.get("metric_key") or "").strip().lower().replace(" ", "_")
        if col_idx is None or not m_key or col_idx in seen_cols:
            continue
        if strict_allowed_keys and m_key not in strict_allowed_keys and m_key not in all_schema_keys:
            continue
        seen_cols.add(col_idx)
        hdr_curr = _infer_currency_from_text(table.headers[col_idx])
        valid_metrics.append(
            {
                "col": col_idx,
                "metric_key": m_key,
                "unit": str(m.get("unit") or "").strip(),
                "currency": str(m.get("currency") or hdr_curr or "").strip().upper(),
            }
        )

    if not valid_metrics:
        return []

    entity_cols = [
        idx
        for idx in (_valid_col_idx(c, n_cols) for c in (mapping.get("entity_cols") or []))
        if idx is not None
    ]
    if not entity_cols:
        entity_cols = [0]

    currency_col = _valid_col_idx(mapping.get("currency_col"), n_cols)
    date_col = _valid_col_idx(mapping.get("date_col"), n_cols)
    notes_cols = [
        idx
        for idx in (_valid_col_idx(c, n_cols) for c in (mapping.get("notes_cols") or []))
        if idx is not None
    ]

    default_currency = str(mapping.get("default_currency") or "").strip().upper()
    if not default_currency:
        default_currency = _infer_currency_from_text(table.context_hint)
    default_date = str(mapping.get("default_date") or "").strip()
    if not default_date:
        dm = _ISO_DATE_RE.search(table.context_hint)
        if dm:
            default_date = dm.group(1)

    records: List[ExtractedRecord] = []
    for row in table.rows:
        # Build entity label
        ent_parts: List[str] = []
        for ec in entity_cols:
            val = row[ec].strip() if ec < len(row) else ""
            if val and val.lower() not in _EMPTY_CELL_VALS and val not in ent_parts:
                ent_parts.append(val)
        entity_label = " — ".join(ent_parts) if len(ent_parts) <= 2 else " | ".join(ent_parts)
        if not entity_label:
            continue

        row_currency = ""
        if currency_col is not None and currency_col < len(row):
            row_currency = _infer_currency_from_text(row[currency_col]) or row[currency_col].strip().upper()
            if len(row_currency) > 4 or not row_currency.isalpha():
                row_currency = _infer_currency_from_text(row[currency_col])

        row_date = default_date
        if date_col is not None and date_col < len(row) and row[date_col].strip():
            row_date = row[date_col].strip()

        note_parts: List[str] = []
        if table.section_subtitle:
            note_parts.append(table.section_subtitle)
        for nc in notes_cols:
            if nc < len(row):
                nv = row[nc].strip()
                if nv and nv.lower() not in _EMPTY_CELL_VALS:
                    note_parts.append(nv)
        notes_str = "; ".join(note_parts)

        for m in valid_metrics:
            c_idx = m["col"]
            if c_idx >= len(row):
                continue
            val_raw = row[c_idx].strip()
            if not val_raw or val_raw.lower() in _EMPTY_CELL_VALS:
                continue

            val_num = parse_numeric_value(val_raw)
            if val_num is None:
                continue

            cell_curr = _infer_currency_from_text(val_raw)
            eff_unit = m["unit"]
            if not eff_unit and "%" in val_raw:
                eff_unit = "%"
            if eff_unit in ("%", "shares", "units", "years", "bps"):
                eff_curr = ""
            else:
                eff_curr = row_currency or cell_curr or m["currency"] or default_currency

            records.append(
                ExtractedRecord(
                    client_name=client_name,
                    source_file=source_file,
                    document_type=doc_type,
                    section_or_sheet=table.section_or_sheet,
                    page_number=table.page_number,
                    entity_or_ticker=entity_label,
                    metric_key=m["metric_key"],
                    value_raw=val_raw,
                    value_numeric=val_num,
                    currency=eff_curr,
                    unit=eff_unit,
                    as_of_date=row_date,
                    confidence=0.95,
                    notes=notes_str,
                )
            )

    return records


def commit_atomic_table_fastpath(
    candidate_tables: Sequence[CandidateTable],
    emitted_by_table_id: Dict[str, List[ExtractedRecord]],
) -> Tuple[List[CandidateTable], List[ExtractedRecord], List[str]]:
    """
    All-or-Nothing atomic parent-block commit:
    When a single parent table block (`unit_idx`, `raw_block_text`) was split into multiple
    sub-sections (e.g., Equities + Fixed Income), commit fastpath records ONLY if ALL
    sibling sub-sections succeeded. If ANY sibling was rejected or emitted 0 records, roll
    back the entire parent block so `raw_block_text` remains 100% intact for full LLM.
    """
    groups: Dict[Tuple[int, str], List[CandidateTable]] = {}
    group_order: List[Tuple[int, str]] = []
    for tb in candidate_tables:
        key = (tb.unit_idx, tb.raw_block_text)
        if key not in groups:
            groups[key] = []
            group_order.append(key)
        groups[key].append(tb)

    accepted: List[CandidateTable] = []
    committed_records: List[ExtractedRecord] = []
    rejected_labels: List[str] = []

    for key in group_order:
        siblings = groups[key]
        all_ok = all(bool(emitted_by_table_id.get(tb.table_id)) for tb in siblings)
        if all_ok:
            for tb in siblings:
                accepted.append(tb)
                committed_records.extend(emitted_by_table_id[tb.table_id])
        else:
            for tb in siblings:
                tag = (
                    f"{tb.table_id}:{tb.section_or_sheet}"
                    if len(siblings) == 1
                    else f"{tb.table_id}:{tb.section_or_sheet}(atomic_rollback)"
                )
                rejected_labels.append(tag)

    return accepted, committed_records, rejected_labels


def build_residual_units_after_fastpath(
    units: Sequence[PageUnit],
    accepted_tables: Sequence[CandidateTable],
) -> List[PageUnit]:
    """
    Strip ONLY accepted fast-path table blocks from their source PageUnits.
    Any remaining non-table text or rejected/mixed tables are preserved in residual
    PageUnits for normal full-LLM extraction (100% lossless fallback).
    """
    if not accepted_tables:
        return list(units)

    raw_blocks_by_unit: Dict[int, List[str]] = {}
    for tb in accepted_tables:
        raw_blocks_by_unit.setdefault(tb.unit_idx, []).append(tb.raw_block_text)

    residuals: List[PageUnit] = []
    for u_idx, unit in enumerate(units):
        to_strip = raw_blocks_by_unit.get(u_idx)
        if not to_strip:
            residuals.append(unit)
            continue

        remaining = unit.text
        seen_raw: set[str] = set()
        for raw_blk in to_strip:
            if raw_blk in seen_raw:
                continue
            seen_raw.add(raw_blk)
            remaining = remaining.replace(raw_blk, "")

        # Clean excessive blank lines and check if meaningful financial text remains
        cleaned_lines = [ln for ln in remaining.splitlines() if ln.strip()]
        cleaned_text = "\n".join(cleaned_lines).strip()
        if len(cleaned_text) >= 40 and any(ch.isdigit() for ch in cleaned_text):
            residuals.append(
                PageUnit(
                    unit_id=unit.unit_id,
                    page_number=unit.page_number,
                    section_or_sheet=unit.section_or_sheet,
                    text=cleaned_text,
                    image_jpeg_bytes=unit.image_jpeg_bytes,
                    original_size=unit.original_size,
                    resized_size=unit.resized_size,
                    ocr_used=unit.ocr_used,
                    parse_tier=unit.parse_tier,
                    signal_score=unit.signal_score,
                    matched_signals=list(unit.matched_signals),
                )
            )
    return residuals
