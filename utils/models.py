"""Domain schemas, SLA deadline tracker, deduplication, and CSV serialization."""

from __future__ import annotations

import csv
import io
import math
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, List, Optional

from pydantic import BaseModel, Field

VALID_DOC_TYPES = {
    "investment",
    "funding",
    "bank_statement",
    "insurance",
    "liability",
    "income_tax",
    "real_estate",
    "mixed",
    "other",
}


class ExtractedRecord(BaseModel):
    record_id: int = 0
    client_name: str = ""
    source_file: str = ""
    document_type: str = "other"
    section_or_sheet: str = ""
    page_number: Optional[int] = None
    entity_or_ticker: str = ""
    metric_key: str = ""
    value_raw: str = ""
    value_numeric: Optional[float] = None
    currency: str = ""
    unit: str = ""
    as_of_date: str = ""
    confidence: float = Field(default=0.85, ge=0.0, le=1.0)
    notes: str = ""


class ProcessingStats(BaseModel):
    file_kind: str
    total_pages_or_sheets: int
    selected_pages_or_sheets: List[str] = Field(default_factory=list)
    used_large_pdf_triage: bool = False
    ocr_pages_count: int = 0
    llm_calls_count: int = 0
    records_extracted: int = 0
    file_size_bytes: int = 0
    table_tiers: dict[str, int] = Field(default_factory=dict)
    step_latencies: dict[str, float] = Field(default_factory=dict)
    elapsed_sec: float = 0.0
    sla_timeout_sec: float = 60.0
    within_sla: bool = True
    partial_due_to_sla: bool = False
    warnings: List[str] = Field(default_factory=list)
    verification: dict[str, Any] = Field(default_factory=dict)


class ExtractionResult(BaseModel):
    client_name: str
    source_file: str
    requested_document_type: Optional[str] = None
    detected_document_types: List[str] = Field(default_factory=list)
    records: List[ExtractedRecord] = Field(default_factory=list)
    stats: ProcessingStats


@dataclass
class PageUnit:
    """Normalized page or sheet content ready for triage or LLM extraction."""

    unit_id: str
    page_number: Optional[int]
    section_or_sheet: str
    text: str = ""
    image_jpeg_bytes: Optional[bytes] = None
    original_size: Optional[tuple[int, int]] = None
    resized_size: Optional[tuple[int, int]] = None
    ocr_used: bool = False
    parse_tier: str = ""
    signal_score: float = 0.0
    matched_signals: List[str] = field(default_factory=list)


class DeadlineBudget:
    """Monotonic wall-clock tracker to enforce the <60s sync API SLA."""

    def __init__(self, hard_limit_sec: float = 60.0, soft_margin_sec: float = 4.0) -> None:
        self.start_time = time.monotonic()
        self.hard_limit_sec = hard_limit_sec
        self.soft_limit_sec = max(5.0, hard_limit_sec - soft_margin_sec)

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.start_time

    @property
    def remaining_hard(self) -> float:
        return max(0.0, self.hard_limit_sec - self.elapsed)

    @property
    def remaining_soft(self) -> float:
        return max(0.0, self.soft_limit_sec - self.elapsed)

    def has_soft_budget(self, min_needed_sec: float = 1.5) -> bool:
        return self.remaining_soft >= min_needed_sec


_NUM_RE = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?")


def parse_numeric_value(value_raw: Any) -> Optional[float]:
    """Best-effort conversion of formatted financial strings to float."""
    if value_raw is None:
        return None
    if isinstance(value_raw, (int, float)) and not isinstance(value_raw, bool):
        fval = float(value_raw)
        return None if math.isnan(fval) else fval
    text = str(value_raw).strip()
    if not text:
        return None
    # Strip trailing footnote markers (e.g., "198*" or "$5,000†") and collapse repeated currency symbols ("$$100")
    text = re.sub(r"[*†‡]+$", "", text).strip()
    text = re.sub(r"([\$€£¥])\1+", r"\1", text)

    # Accounting negative format: (1,234.56) or ($1,234.56) or -$4,923.16 -> negative
    negative = False
    if (text.startswith("(") and text.endswith(")")) or re.match(r"^\s*-\s*(?:[A-Za-z]{0,3}[\$€£¥]|US\$|HK\$|SG\$|S\$|CA\$|RM)", text):
        negative = True
        if text.startswith("(") and text.endswith(")"):
            text = text[1:-1].strip()
    elif text.startswith("-"):
        negative = True

    # Detect shorthand suffixes like 1.5M / 250K / 2.3B
    multiplier = 1.0
    lower = text.lower()
    if re.search(r"\d\s*b(?:n|illion)?\b", lower):
        multiplier = 1e9
    elif re.search(r"\d\s*m(?:n|illion)?\b", lower):
        multiplier = 1e6
    elif re.search(r"\d\s*k\b", lower):
        multiplier = 1e3

    match = _NUM_RE.search(text)
    if not match:
        return None
    try:
        num = float(match.group(0).replace(",", "")) * multiplier
        return -abs(num) if negative else num
    except ValueError:
        return None


def normalize_doc_type(
    doc_type: Optional[str],
    allowed_types: Optional[set[str] | list[str]] = None,
) -> str:
    """Normalize a raw document_type string against either the active YAML schema categories or default VALID_DOC_TYPES."""
    if not doc_type:
        return "other"
    cleaned = doc_type.strip().lower().replace(" ", "_").replace("-", "_")
    allowed = set(allowed_types) if allowed_types else VALID_DOC_TYPES

    if cleaned in allowed:
        return cleaned

    # Schema-aware aliases so both v1_standard and v2_ylp_target map cleanly
    candidate_map: dict[str, list[str]] = {
        "bank": ["cash_on_hand", "bank_statement"],
        "bank_statement": ["bank_statement", "cash_on_hand"],
        "cash": ["cash_on_hand", "bank_statement"],
        "cash_on_hand": ["cash_on_hand", "bank_statement"],
        "checking": ["cash_on_hand", "bank_statement"],
        "savings": ["cash_on_hand", "bank_statement"],
        "fixed_deposit": ["cash_on_hand", "bank_statement"],
        "cpf": ["cpf", "investment", "investments"],
        "srs": ["srs", "investment", "investments"],
        "investment": ["investment", "investments"],
        "investments": ["investments", "investment"],
        "brokerage": ["investment", "investments"],
        "portfolio": ["investment", "investments"],
        "equity": ["investment", "investments"],
        "stock": ["investment", "investments"],
        "stocks": ["investment", "investments"],
        "fund": ["funding", "investments", "investment"],
        "funds": ["funding", "investments", "investment"],
        "fundings": ["funding", "investments", "investment"],
        "venture": ["funding", "investments", "investment"],
        "life_insurance": ["insurance"],
        "policy": ["insurance"],
        "property": ["properties", "real_estate"],
        "properties": ["properties", "real_estate"],
        "real_estate": ["real_estate", "properties"],
        "loan": ["liabilities", "liability"],
        "loans": ["liabilities", "liability"],
        "liability": ["liability", "liabilities"],
        "liabilities": ["liabilities", "liability"],
        "mortgage": ["liabilities", "liability"],
        "auto_loan": ["liabilities", "liability"],
        "education_loan": ["liabilities", "liability"],
        "debt": ["liabilities", "liability"],
        "tax": ["income_tax", "income"],
        "income_tax": ["income_tax", "income"],
        "income": ["income", "income_tax"],
        "employment_income": ["income", "income_tax"],
        "rental_income": ["income", "income_tax"],
        "salary": ["income", "income_tax"],
        "expense": ["expenses", "other"],
        "expenses": ["expenses", "other"],
        "monthly_expenses": ["expenses", "other"],
        "other_expenses": ["expenses", "other"],
    }
    for cand in candidate_map.get(cleaned, []):
        if cand in allowed:
            return cand
    return cleaned if cleaned in allowed else "other"


_RATE_KEYS = {
    "interest_rate",
    "projected_growth_rate",
    "apr",
    "dividend_yield",
    "coupon_rate",
    "return_rate",
    "irr",
}
_DATE_KEYS = {"start_date", "maturity_date", "as_of_date", "issue_date", "expiry_date"}
_NON_MONETARY_TEXT_KEYS = {
    "postal_code",
    "block_house_no",
    "floor_no",
    "unit_no",
    "vehicle_number",
    "account_name",
    "plan_name",
    "investment_name",
    "loan_name",
    "investment_income_name",
    "insurance_payout_name",
    "bank_or_organisation",
    "bank_or_insurer_name",
    "property_name",
    "property_type",
    "street_name",
    "building_name",
    "currency",
    "ownership_type",
    "source_of_funds",
    "frequency",
    "is_recurring_investment",
    "loan_category",
    "floor_area_unit",
    "land_area_unit",
    "coverage",
    "investment_product",
}
_CURRENCY_INFER_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bSGD\b|SG\$|\bS\$", re.IGNORECASE), "SGD"),
    (re.compile(r"\bUSD\b|US\$", re.IGNORECASE), "USD"),
    (re.compile(r"\bHKD\b|HK\$", re.IGNORECASE), "HKD"),
    (re.compile(r"\bMYR\b|\bRM\s*\d", re.IGNORECASE), "MYR"),
    (re.compile(r"\bGBP\b|£", re.IGNORECASE), "GBP"),
    (re.compile(r"\bEUR\b|€", re.IGNORECASE), "EUR"),
    (re.compile(r"\bAUD\b|AU\$", re.IGNORECASE), "AUD"),
    (re.compile(r"\bCAD\b|CA\$", re.IGNORECASE), "CAD"),
    (re.compile(r"\bJPY\b|¥", re.IGNORECASE), "JPY"),
    (re.compile(r"\b(?:CNY|RMB)\b", re.IGNORECASE), "CNY"),
]
_PURE_NUMERIC_VALUE_RE = re.compile(
    r"^\s*\(?\s*[+-]?\s*(?:US\$|SG\$|S\$|HK\$|CA\$|AU\$|NT\$|RM|RMB|CNY|SGD|USD|HKD|CAD|EUR|GBP|JPY|AUD|CHF|MYR|[\$€£¥]+)?\s*"
    r"[+-]?\d[\d,]*(?:\.\d+)?\s*(?:%|SGD|USD|HKD|CAD|EUR|GBP|JPY|AUD|CHF|CNY|RMB|MYR)?\s*\)?\s*[*†‡]*\s*$",
    re.IGNORECASE,
)
_INVESTMENT_PRODUCT_MAP = {
    "equity": "Equities",
    "equities": "Equities",
    "stock": "Equities",
    "stocks": "Equities",
    "etf": "Equities",
    "etfs": "Equities",
    "reit": "Equities",
    "reits": "Equities",
    "unit trust": "Unit Trusts",
    "unit trusts": "Unit Trusts",
    "ut": "Unit Trusts",
    "mutual fund": "Unit Trusts",
    "mutual funds": "Unit Trusts",
    "fixed income": "Fixed Income",
    "bond": "Fixed Income",
    "bonds": "Fixed Income",
    "t-bill": "Fixed Income",
    "tbill": "Fixed Income",
    "ssb": "Fixed Income",
    "robo-advisor": "Robo-Advisors",
    "robo-advisors": "Robo-Advisors",
    "robo advisor": "Robo-Advisors",
    "robo advisors": "Robo-Advisors",
    "structured deposit": "Structured Deposits",
    "structured deposits": "Structured Deposits",
    "structured note": "Structured Deposits",
    "structured notes": "Structured Deposits",
    "precious metal": "Precious Metals",
    "precious metals": "Precious Metals",
    "gold": "Precious Metals",
    "silver": "Precious Metals",
    "crypto": "Cryptocurrency",
    "cryptocurrency": "Cryptocurrency",
    "cryptocurrencies": "Cryptocurrency",
    "other": "Others",
    "others": "Others",
}
_COVERAGE_CANON_MAP = {
    "death": "Death",
    "tpd": "Total Permanent Disability",
    "total permanent disability": "Total Permanent Disability",
    "total & permanent disability": "Total Permanent Disability",
    "total and permanent disability": "Total Permanent Disability",
    "ci": "Critical Illness",
    "critical illness": "Critical Illness",
    "early critical illness": "Critical Illness",
    "hospitalisation": "Hospitalisation",
    "hospitalization": "Hospitalisation",
    "disability income": "Disability Income",
    "pa": "Personal Accident",
    "personal accident": "Personal Accident",
}
_ISO_DATE_FMTS = (
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%d/%m/%Y",
    "%d-%b-%Y",
    "%d-%b-%y",
    "%d %b %Y",
    "%d %B %Y",
    "%b %d, %Y",
    "%B %d, %Y",
    "%m/%d/%Y",
)


def _format_clean_number(num: float) -> str:
    """Format a float cleanly without scientific notation or Excel float precision tails."""
    if abs(num) < 1e-12:
        return "0"
    rounded = round(num, 4)
    if abs(rounded - round(rounded, 2)) < 1e-6:
        s = f"{rounded:.2f}"
        return s[:-3] if s.endswith(".00") else s
    return f"{rounded:.4f}".rstrip("0").rstrip(".")


def _normalize_iso_date_str(val: str) -> Optional[str]:
    s = re.sub(r"\s+", " ", val.strip())
    for fmt in _ISO_DATE_FMTS:
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _split_coverage_values(val: str) -> List[str]:
    """Split combined coverage strings (e.g. 'Death and Total Permanent Disability') into canonical items."""
    raw = val.strip()
    if not raw:
        return []
    lower = raw.lower()
    if lower in _COVERAGE_CANON_MAP:
        return [_COVERAGE_CANON_MAP[lower]]
    # Protect "Total and Permanent Disability" / "Total & Permanent Disability" before splitting on "and"/"&"
    protected = re.sub(r"total\s+(?:and|&)\s+permanent\s+disability", "TOTAL_PERM_DISABILITY", raw, flags=re.IGNORECASE)
    parts = re.split(r"\s*(?:,|/|;|&|\band\b|\+)\s*", protected, flags=re.IGNORECASE)
    out: List[str] = []
    for p in parts:
        p_clean = p.replace("TOTAL_PERM_DISABILITY", "Total Permanent Disability").strip()
        if not p_clean:
            continue
        canon = _COVERAGE_CANON_MAP.get(p_clean.lower(), p_clean)
        if canon not in out:
            out.append(canon)
    return out or [raw]


def normalize_extracted_records(records: List[ExtractedRecord]) -> List[ExtractedRecord]:
    """Deterministically normalize extracted records to eliminate misleading format noise:
      1. Strip redundant `$` / `$$` / currency prefixes and Excel float noise from monetary
         `value_raw` (inferring missing ISO `currency` first so currency info is never lost).
      2. Normalize rate keys (`interest_rate`, `projected_growth_rate`, etc.) to clean `%`
         (converting Excel decimals `0 < |v| <= 0.25` without `%` via `× 100`).
      3. Split combined insurance `coverage` strings into one row per benefit type.
      4. Canonicalize `investment_product` enums and ISO `YYYY-MM-DD` date strings.
    """
    normalized: List[ExtractedRecord] = []
    for rec in records:
        key_norm = rec.metric_key.strip().lower().replace(" ", "_").replace("-", "_")
        raw = rec.value_raw.strip()

        # 1. Split combined insurance coverages into individual rows
        if key_norm == "coverage" and raw:
            parts = _split_coverage_values(raw)
            for part in parts:
                clone = rec.model_copy(deep=True)
                clone.value_raw = part
                clone.value_numeric = None
                normalized.append(clone)
            continue

        out = rec.model_copy(deep=True)

        # 2. Canonicalize investment_product enum
        if key_norm == "investment_product" and raw:
            out.value_raw = _INVESTMENT_PRODUCT_MAP.get(raw.lower(), raw)
            out.value_numeric = None
            normalized.append(out)
            continue

        # 3. Normalize date keys & as_of_date
        if out.as_of_date:
            iso_as_of = _normalize_iso_date_str(out.as_of_date)
            if iso_as_of:
                out.as_of_date = iso_as_of
        if key_norm in _DATE_KEYS and raw:
            iso_val = _normalize_iso_date_str(raw)
            if iso_val:
                out.value_raw = iso_val
                out.value_numeric = None
            normalized.append(out)
            continue

        # 4. Normalize rate keys consistently to `%`
        if key_norm in _RATE_KEYS and raw and _PURE_NUMERIC_VALUE_RE.match(raw):
            has_pct = "%" in raw
            num = parse_numeric_value(raw)
            if num is not None:
                if not has_pct and 0.0 < abs(num) <= 0.25:
                    num = round(num * 100.0, 4)
                out.value_numeric = round(num, 4)
                out.value_raw = f"{_format_clean_number(num)}%"
            normalized.append(out)
            continue

        # 5. Clean monetary / pure numeric `value_raw`: strip `$`/`$$`/currency symbols & float tails
        if key_norm not in _NON_MONETARY_TEXT_KEYS and raw and _PURE_NUMERIC_VALUE_RE.match(raw):
            if not out.currency:
                for pat, iso_cur in _CURRENCY_INFER_PATTERNS:
                    if pat.search(raw):
                        out.currency = iso_cur
                        break
            num = parse_numeric_value(raw)
            if num is not None:
                has_pct = "%" in raw
                out.value_numeric = round(num, 4)
                formatted = _format_clean_number(num)
                out.value_raw = f"{formatted}%" if has_pct else formatted

        normalized.append(out)

    return normalized


def deduplicate_and_number(records: List[ExtractedRecord]) -> List[ExtractedRecord]:
    """Deduplicate identical key-value items across overlapping chunks and assign IDs."""
    seen: set[tuple] = set()
    unique: List[ExtractedRecord] = []
    for rec in records:
        key = (
            rec.source_file.strip().lower(),
            rec.document_type.strip().lower(),
            rec.section_or_sheet.strip().lower(),
            rec.page_number,
            rec.entity_or_ticker.strip().upper(),
            rec.metric_key.strip().lower(),
            rec.value_raw.strip(),
            rec.currency.strip().upper(),
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(rec)

    for idx, rec in enumerate(unique, start=1):
        rec.record_id = idx
    return unique


def records_to_csv(records: List[ExtractedRecord], columns: List[str]) -> str:
    """Serialize extracted financial records to RFC 4180 CSV text."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for rec in records:
        row = rec.model_dump()
        for k, v in list(row.items()):
            if v is None:
                row[k] = ""
        writer.writerow(row)
    return buf.getvalue()
