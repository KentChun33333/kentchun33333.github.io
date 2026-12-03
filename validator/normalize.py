"""Isolated value, filename, document_type, and metric_key normalization utilities.

Keeping all alignment and normalization rules in this module makes it easy to
tune comparison behavior (e.g., numeric tolerances, date formats, key aliases,
or optional fuzzy string matching) without changing the evaluation or reporting
logic.
"""

from __future__ import annotations

import math
import re
import unicodedata
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Dict, Optional, Tuple

_CURRENCY_PREFIX_RE = re.compile(
    r"^(?:US\$|SG\$|S\$|HK\$|CA\$|AU\$|NT\$|RM|RMB|CNY|SGD|USD|HKD|CAD|EUR|GBP|JPY|AUD|CHF|MYR|[\$€£¥]+|S(?=\s+\d))\s*",
    re.IGNORECASE,
)
_CURRENCY_SUFFIX_RE = re.compile(
    r"\s*(?:SGD|USD|HKD|CAD|EUR|GBP|JPY|AUD|CHF|CNY|RMB|MYR|RM)$",
    re.IGNORECASE,
)
_FOOTNOTE_SUFFIX_RE = re.compile(r"[*†‡]+$")
_WHITESPACE_RE = re.compile(r"\s+")
_NUMERIC_BODY_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_SHORTHAND_SUFFIX_RE = re.compile(r"^([+-]?\d+(?:\.\d+)?)\s*(k|m|mn|million|b|bn|billion)$", re.IGNORECASE)
_SHEET_SUFFIX_RE = re.compile(r"^(.*?\.(?:xlsx|xls|xlsm|csv))[\s_]+(.+)$", re.IGNORECASE)
_ADDRESS_PART_KEYS = {"block_house_no", "floor_no", "unit_no"}

_RATE_METRIC_KEYS = {
    "interest_rate",
    "projected_growth_rate",
    "apr",
    "dividend_yield",
    "coupon_rate",
    "return_rate",
    "irr",
}

_DOMAIN_VALUE_SYNONYMS: Dict[str, str] = {
    # CPF sub-accounts
    "oa": "cpf ordinary account (oa)",
    "cpf-oa": "cpf ordinary account (oa)",
    "cpf oa": "cpf ordinary account (oa)",
    "ordinary account": "cpf ordinary account (oa)",
    "cpf ordinary account": "cpf ordinary account (oa)",
    "cpf ordinary account (oa)": "cpf ordinary account (oa)",
    "sa": "cpf special account (sa)",
    "cpf-sa": "cpf special account (sa)",
    "cpf sa": "cpf special account (sa)",
    "special account": "cpf special account (sa)",
    "cpf special account": "cpf special account (sa)",
    "cpf special account (sa)": "cpf special account (sa)",
    "ra": "cpf retirement account (ra)",
    "cpf-ra": "cpf retirement account (ra)",
    "cpf ra": "cpf retirement account (ra)",
    "retirement account": "cpf retirement account (ra)",
    "cpf retirement account": "cpf retirement account (ra)",
    "cpf retirement account (ra)": "cpf retirement account (ra)",
    "ma": "medisave (ma)",
    "cpf-ma": "medisave (ma)",
    "cpf ma": "medisave (ma)",
    "medisave": "medisave (ma)",
    "medisave account": "medisave (ma)",
    "medisave (ma)": "medisave (ma)",
    # Insurance coverages
    "tpd": "total permanent disability",
    "total permanent disability": "total permanent disability",
    "total & permanent disability": "total permanent disability",
    "total and permanent disability": "total permanent disability",
    "ci": "critical illness",
    "critical illness": "critical illness",
    "critical iliness": "critical illness",
    "critical ilness": "critical illness",
    "pa": "personal accident",
    "personal accident": "personal accident",
    "hospitalization": "hospitalisation",
    "hospitalisation": "hospitalisation",
    # Common Singapore banks / insurers
    "citi": "citibank",
    "citibank": "citibank",
    "citibank singapore": "citibank",
    "dbs": "dbs",
    "dbs bank": "dbs",
    "dbs bank ltd": "dbs",
    "ocbc": "ocbc",
    "ocbc bank": "ocbc",
    "uob": "uob",
    "united overseas bank": "uob",
    "ge": "great eastern",
    "great eastern": "great eastern",
    "great eastern life": "great eastern",
    "the great eastern life assurance company limited": "great eastern",
    "sc": "standard chartered",
    "scb": "standard chartered",
    "standard chartered": "standard chartered",
    "standard chartered bank": "standard chartered",
    # Investment product canonicals & common label OCR typos
    "unit trust": "unit trusts",
    "unit trusts": "unit trusts",
    "jnit trusts": "unit trusts",
    "equity": "equities",
    "equities": "equities",
    ":quities": "equities",
    "quities": "equities",
}

_UNSCOREABLE_REMARK_PATTERNS = (
    re.compile(r"image\s+too\s+blur", re.IGNORECASE),
    re.compile(r"correct\s+should\s+be\s+na\b", re.IGNORECASE),
    re.compile(r"already\s+updated\s+in\s+other\s+tab", re.IGNORECASE),
)

_ENTITY_NAME_METRIC_KEYS = {
    "account_name",
    "investment_name",
    "plan_name",
    "loan_name",
    "investment_income_name",
    "insurance_payout_name",
}
_PAREN_CURRENCY_RE = re.compile(r"\s*\((?:sgd|usd|hkd|myr|eur|gbp|aud|cad|jpy|cny|rmb)\)\s*", re.IGNORECASE)
_ENTITY_SUFFIX_RE = re.compile(
    r"(?:\s*[-–]\s*(?:[abc]|adr)|\s+(?:pte\.?\s+ltd\.?|ltd\.?|limited|llc|inc\.?|corp\.?|corporation|plc|adr|account\s+statement|statement|account|acct))+$",
    re.IGNORECASE,
)


def _normalize_entity_name(text: str) -> str:
    """Normalize investment/account/plan names by stripping legal/share-class suffixes and ticker punctuation."""
    s = _PAREN_CURRENCY_RE.sub(" ", text).strip()
    s = s.replace(".", " ")
    s = _WHITESPACE_RE.sub(" ", s).strip()
    prev = None
    while prev != s:
        prev = s
        s = _ENTITY_SUFFIX_RE.sub("", s).strip(" ,;-")
    return _WHITESPACE_RE.sub(" ", s).strip()


def _matches_ellipsis_pattern(candidate: str, pattern: str) -> bool:
    """Match a full string `candidate` against a string `pattern` containing `...` (end or middle)."""
    if "..." not in pattern:
        return False
    cleaned_pat = _PAREN_CURRENCY_RE.sub(" ", pattern).strip()
    cand_clean = _PAREN_CURRENCY_RE.sub(" ", candidate).strip()
    prefix, _, tail = cleaned_pat.partition("...")
    prefix = prefix.strip(" ,;-")
    tail = tail.strip(" ,;-")
    if len(prefix) >= 5 and cand_clean.startswith(prefix):
        return True
    if tail and len(tail) >= 2:
        # Match trailing ticker token (e.g., "LION-PHILLIP... CLR (SGD)" vs "CLR" or "Lion-Phillip (CLR)")
        if re.search(rf"(?<![a-z0-9]){re.escape(tail)}(?![a-z0-9])", cand_clean):
            return True
    return False

_DATE_FORMATS = (
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%d-%b-%Y",
    "%d-%b-%y",
    "%d %b %Y",
    "%d %B %Y",
    "%b %d, %Y",
    "%B %d, %Y",
    "%d/%m/%Y",
    "%m/%d/%Y",
)

# Canonical YLP v2 document_type mapping (handles 16+ label sub-categories -> 10 YAML categories)
_DOC_TYPE_ALIASES: Dict[str, str] = {
    "cash_on_hand": "cash_on_hand",
    "cash": "cash_on_hand",
    "bank": "cash_on_hand",
    "bank_statement": "cash_on_hand",
    "cpf": "cpf",
    "srs": "srs",
    "investments": "investments",
    "investment": "investments",
    "insurance": "insurance",
    "properties": "properties",
    "real_estate": "properties",
    # Label sub-categories that roll up into YLP v2 `liabilities`
    "liabilities": "liabilities",
    "liability": "liabilities",
    "property": "liabilities",  # Singular "Property" in label-sample-ylpv2.csv is housing loan
    "property_loan": "liabilities",
    "housing_loan": "liabilities",
    "auto_loan": "liabilities",
    "education": "liabilities",
    "education_loan": "liabilities",
    "others": "liabilities",
    # Label sub-categories that roll up into YLP v2 `income`
    "income": "income",
    "employment_income": "income",
    "non_employment_income": "income",
    "investment_income": "income",
    "insurance_payout": "income",
    "rental_income": "income",
    "cpf_life": "income",
    # Label sub-categories that roll up into YLP v2 `expenses`
    "expenses": "expenses",
    "expense": "expenses",
    "monthly_expenses": "expenses",
    "other": "other",
}

_PROPERTY_ASSET_KEYS = {
    "property_type",
    "property_name",
    "postal_code",
    "block_house_no",
    "street_name",
    "building_name",
    "floor_no",
    "unit_no",
    "floor_area",
    "floor_area_unit",
    "land_area",
    "land_area_unit",
}

# Canonical YLP v2 metric_key mapping (handles punctuation, parentheticals, and phrasing)
_METRIC_KEY_ALIASES: Dict[str, str] = {
    "bank/_insurer_name": "bank_or_insurer_name",
    "bank_/_insurer_name": "bank_or_insurer_name",
    "bank_insurer_name": "bank_or_insurer_name",
    "bank/_organisation_(optional)": "bank_or_organisation",
    "bank_/_organisation_(optional)": "bank_or_organisation",
    "bank/_organisation": "bank_or_organisation",
    "bank_organisation": "bank_or_organisation",
    "bank_organisation_(optional)": "bank_or_organisation",
    "is_this_a_recurring_investment": "is_recurring_investment",
    "recurring_investment": "is_recurring_investment",
    "monthly_instalment_amount_(cash)": "monthly_instalment_cash",
    "monthly_installment_amount_(cash)": "monthly_instalment_cash",
    "monthly_instalment_amount_(cpf)": "monthly_instalment_cpf",
    "monthly_installment_amount_(cpf)": "monthly_instalment_cpf",
    "floor_area_(sqft)": "floor_area",
    "floor_area_(sqm)": "floor_area",
    "land_area_(sqft)": "land_area",
    "land_area_(sqm)": "land_area",
    "floor_no.": "floor_no",
    "unit_no.": "unit_no",
    "block/_house_no.": "block_house_no",
    "block_/_house_no.": "block_house_no",
    "block/_house_no": "block_house_no",
    "block_house_no.": "block_house_no",
    "unit_of_measurement": "floor_area_unit",
}

# Composite (raw_label_doc_type_norm, raw_metric_key_norm) -> (optional_override_doc_type, canonical_metric_key)
_COMPOSITE_KEY_MAP: Dict[Tuple[str, str], Tuple[Optional[str], str]] = {
    ("investment_income", "amount/month"): (None, "investment_income_monthly"),
    ("insurance_payout", "amount/month"): (None, "insurance_payout_monthly"),
    ("rental_income", "amount/month"): (None, "rental_income_monthly"),
    ("employment_income", "amount/month"): (None, "employment_income_monthly"),
    ("cpf_life", "amount/month"): (None, "insurance_payout_monthly"),
    ("monthly_expenses", "amount/month"): (None, "monthly_expenses"),
    ("expenses", "amount/month"): (None, "monthly_expenses"),
    ("investment_income", "investment_name"): (None, "investment_income_name"),
    ("insurance_payout", "investment_name"): ("insurance", "coverage"),
    ("insurance_payout", "plan_name"): (None, "insurance_payout_name"),
    ("investments", "account_name"): ("investments", "investment_name"),
    ("property", "plan_name"): ("liabilities", "loan_name"),
}


def is_empty_value(value: object) -> bool:
    """Return True when a CSV cell is None, NaN, or blank whitespace."""
    if value is None:
        return True
    if isinstance(value, float) and math.isnan(value):
        return True
    text = str(value).strip()
    return text == "" or text.lower() in {"nan", "none", "null"}


def normalize_text(value: object) -> str:
    """Normalize Unicode width (NFKC), trim whitespace, collapse spaces, and lowercase/case-fold."""
    if is_empty_value(value):
        return ""
    text = unicodedata.normalize("NFKC", str(value)).strip()
    text = (
        text.replace("\u00a0", " ")
        .replace("\u2013", "-")
        .replace("\u2014", "-")
        .replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
    )
    text = _WHITESPACE_RE.sub(" ", text)
    return text.casefold()


def split_file_and_sheet(value: object) -> Tuple[str, str]:
    """Split a label filename like `Portfolio.xlsx_assets` or `Portfolio.xlsx sheet1`
    into `(base_file, sheet_hint)`, unifying spaces and underscores in `base_file`.
    """
    if is_empty_value(value):
        return "", ""
    raw = unicodedata.normalize("NFKC", str(value)).strip().replace("\\", "/")
    base = Path(raw).name.strip()
    m = _SHEET_SUFFIX_RE.match(base)
    if m:
        fname = _WHITESPACE_RE.sub(" ", m.group(1).strip().replace("_", " ")).casefold()
        return fname, normalize_text(m.group(2))
    fname = _WHITESPACE_RE.sub(" ", base.replace("_", " ")).casefold()
    return fname, ""


def normalize_file_name(value: object) -> str:
    """Normalize a file name to its lowercase basename (stripping `.xlsx_<sheet>` suffixes)."""
    base_file, _ = split_file_and_sheet(value)
    return base_file


def normalize_metric_key(value: object) -> str:
    """Normalize a metric_key to lowercase snake_case."""
    if is_empty_value(value):
        return ""
    text = unicodedata.normalize("NFKC", str(value)).strip()
    text = _WHITESPACE_RE.sub("_", text.replace("-", "_"))
    return text.casefold()


def canonicalize_doc_type_and_key(
    doc_type: object,
    metric_key: object,
) -> Tuple[str, str, str]:
    """Map raw label/prediction `(document_type, metric_key)` to canonical YLP v2 names.

    Returns `(canonical_doc_type, canonical_metric_key, mapping_reason)` where
    `mapping_reason` is `""` when no alias/composite remapping was needed.
    """
    raw_dt = normalize_metric_key(doc_type)
    raw_key = normalize_metric_key(metric_key)
    reasons = []

    # 1. Resolve metric_key (composite first, then direct alias table)
    dt_override: Optional[str] = None
    comp = _COMPOSITE_KEY_MAP.get((raw_dt, raw_key))
    if comp:
        dt_override, canon_key = comp
        reasons.append(f"composite({doc_type}/{metric_key}->{dt_override or raw_dt}/{canon_key})")
    else:
        canon_key = _METRIC_KEY_ALIASES.get(raw_key, raw_key)
        if canon_key != raw_key:
            reasons.append(f"key_alias({metric_key}->{canon_key})")

    # 2. Resolve document_type (composite override -> singular Property disambiguation -> alias table)
    if dt_override:
        canon_dt = dt_override
    elif raw_dt == "property" and canon_key in _PROPERTY_ASSET_KEYS:
        canon_dt = "properties"
    else:
        canon_dt = _DOC_TYPE_ALIASES.get(raw_dt, raw_dt)
    if raw_dt and canon_dt != raw_dt:
        reasons.append(f"doc_type({doc_type}->{canon_dt})")

    return canon_dt, canon_key, "; ".join(reasons)


def parse_numeric(value: object) -> Tuple[Optional[float], bool]:
    """Parse a financial number string into `(float_value, is_percent)`.

    Handles:
      - Currency prefixes/suffixes (`$`, `S$`, `US$`, `SGD`, `USD`, `MYR`, etc.)
      - Thousand separators (`1,234,567.89`)
      - Accounting negatives (`($1,234.50)` -> `-1234.50`)
      - Percentages (`2.50%` -> `(2.5, True)`)
    """
    if is_empty_value(value):
        return None, False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        fval = float(value)
        return (None, False) if math.isnan(fval) else (fval, False)

    s = unicodedata.normalize("NFKC", str(value)).strip()
    s = _FOOTNOTE_SUFFIX_RE.sub("", s).strip()
    if not s:
        return None, False

    negative = False
    if s.startswith("(") and s.endswith(")"):
        negative = True
        s = s[1:-1].strip()

    is_percent = False
    if s.endswith("%"):
        is_percent = True
        s = s[:-1].strip()

    if s.startswith("-"):
        negative = not negative
        s = s[1:].strip()
    elif s.startswith("+"):
        s = s[1:].strip()

    s = _CURRENCY_PREFIX_RE.sub("", s)
    s = _CURRENCY_SUFFIX_RE.sub("", s)

    if s.startswith("-"):
        negative = not negative
        s = s[1:].strip()
    elif s.startswith("+"):
        s = s[1:].strip()

    s = s.replace(",", "").replace(" ", "")
    multiplier = 1.0
    m_short = _SHORTHAND_SUFFIX_RE.match(s)
    if m_short:
        s = m_short.group(1)
        suf = m_short.group(2).lower()
        if suf == "k":
            multiplier = 1e3
        elif suf in {"m", "mn", "million"}:
            multiplier = 1e6
        elif suf in {"b", "bn", "billion"}:
            multiplier = 1e9

    if not _NUMERIC_BODY_RE.match(s):
        return None, False

    try:
        num = float(s) * multiplier
    except ValueError:
        return None, False
    if negative:
        num = -num
    return num, is_percent


def normalize_date(value: object) -> Optional[str]:
    """Parse common financial date strings into ISO `YYYY-MM-DD`, or return None."""
    if is_empty_value(value):
        return None
    s = _WHITESPACE_RE.sub(" ", unicodedata.normalize("NFKC", str(value)).strip())
    for fmt in _DATE_FORMATS:
        try:
            dt = datetime.strptime(s, fmt)
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def normalize_value(value: object) -> str:
    """Produce a canonical comparable string representation of a predicted or label value.

    Priority:
      1. Empty -> `""`
      2. Numeric -> canonical stripped decimal string (preserving `%` suffix when present)
      3. Date -> ISO `YYYY-MM-DD`
      4. General text -> NFKC, whitespace-collapsed, case-folded string
    """
    if is_empty_value(value):
        return ""
    num, is_pct = parse_numeric(value)
    if num is not None:
        if abs(num) < 1e-12:
            num = 0.0
        formatted = f"{num:.6f}".rstrip("0").rstrip(".")
        return f"{formatted}%" if is_pct else formatted
    iso_date = normalize_date(value)
    if iso_date is not None:
        return iso_date
    return normalize_text(value)


def is_unscoreable_remark(remark: object) -> bool:
    """Return True if a label remark marks the row as unscoreable (blurry NA or moved tab)."""
    if is_empty_value(remark):
        return False
    text = normalize_text(remark)
    return any(pat.search(text) for pat in _UNSCOREABLE_REMARK_PATTERNS)


def values_match(
    predicted_value: object,
    ground_truth_value: object,
    *,
    metric_key: str = "",
    numeric_abs_tol: float = 0.01,
    numeric_rel_tol: float = 1e-4,
    fuzzy_threshold: Optional[float] = None,
) -> bool:
    """Compare a predicted value against ground truth after alignment/normalization.

    Rules:
      1. Empty values never match non-empty ground truth (and two empty values do not
         count as a positive match).
      2. If both parse as numbers, compare numerically within `numeric_abs_tol` /
         `numeric_rel_tol` (handling `2.5%` vs `2.50%` vs `0.025`, and factor-of-100
         decimal-vs-percent alignment for rate keys like `interest_rate` even when
         neither side includes `%`).
      3. If both parse as dates, compare ISO dates.
      4. Compare NFKC, whitespace-collapsed, case-folded text — including domain
         synonym canonicalization (CPF OA/SA/RA/MA, TPD/CI, bank aliases) and
         ellipsis-truncated strings (`DBS eMulti-Currency Autosave Acc...`).
      5. If `fuzzy_threshold` (0.0..1.0) is provided, also accept SequenceMatcher ratio
         >= `fuzzy_threshold` for text values.
    """
    if is_empty_value(predicted_value) or is_empty_value(ground_truth_value):
        return False

    pred_num, pred_pct = parse_numeric(predicted_value)
    gt_num, gt_pct = parse_numeric(ground_truth_value)
    if pred_num is not None and gt_num is not None:
        if math.isclose(pred_num, gt_num, rel_tol=numeric_rel_tol, abs_tol=numeric_abs_tol):
            return True
        key_norm = normalize_metric_key(metric_key)
        # Handle decimal vs percent representation (e.g. 0.025 vs 2.5%, or 0.026 vs 2.6 on interest_rate)
        if pred_pct != gt_pct:
            scaled_pred = pred_num / 100.0 if pred_pct else pred_num
            scaled_gt = gt_num / 100.0 if gt_pct else gt_num
            if math.isclose(scaled_pred, scaled_gt, rel_tol=numeric_rel_tol, abs_tol=1e-5):
                return True
        elif key_norm in _RATE_METRIC_KEYS and not pred_pct and not gt_pct:
            if math.isclose(pred_num * 100.0, gt_num, rel_tol=numeric_rel_tol, abs_tol=numeric_abs_tol):
                return True
            if math.isclose(pred_num, gt_num * 100.0, rel_tol=numeric_rel_tol, abs_tol=numeric_abs_tol):
                return True
        return False

    pred_date = normalize_date(predicted_value)
    gt_date = normalize_date(ground_truth_value)
    if pred_date is not None and gt_date is not None:
        return pred_date == gt_date

    pred_norm = normalize_text(predicted_value)
    gt_norm = normalize_text(ground_truth_value)
    if pred_norm == gt_norm:
        return True

    # Domain synonym canonicalization (CPF OA/SA/RA/MA, TPD/CI, SG bank abbreviations, etc.)
    pred_canon = _DOMAIN_VALUE_SYNONYMS.get(pred_norm, pred_norm)
    gt_canon = _DOMAIN_VALUE_SYNONYMS.get(gt_norm, gt_norm)
    if pred_canon == gt_canon:
        return True

    # Entity-name variant normalization (e.g., "GE Vernova LLC" == "GE Vernova", "BRK B" == "BRK.B", "Reddit - A" == "Reddit")
    key_norm = normalize_metric_key(metric_key)
    if key_norm in _ADDRESS_PART_KEYS:
        clean_p = re.sub(r"^(?:blk|block|house|no|#|level|lvl|floor|flr|unit|-)\.?\s*", "", pred_norm).strip()
        clean_g = re.sub(r"^(?:blk|block|house|no|#|level|lvl|floor|flr|unit|-)\.?\s*", "", gt_norm).strip()
        if clean_p.isdigit() and clean_g.isdigit() and int(clean_p) == int(clean_g):
            return True
        if clean_p and clean_p == clean_g:
            return True

    if key_norm in _ENTITY_NAME_METRIC_KEYS:
        pred_ent = _normalize_entity_name(pred_canon)
        gt_ent = _normalize_entity_name(gt_canon)
        if pred_ent and gt_ent and pred_ent == gt_ent:
            return True

    # Handle end- or middle-ellipsis truncation (e.g., "DBS Autosave Acc...", "LION-PHILLIP... CLR (SGD)")
    if _matches_ellipsis_pattern(pred_norm, gt_norm) or _matches_ellipsis_pattern(gt_norm, pred_norm):
        return True

    if fuzzy_threshold is not None and pred_norm and gt_norm:
        ratio = SequenceMatcher(None, pred_canon, gt_canon).ratio()
        return ratio >= fuzzy_threshold

    return False


def value_in_notes(
    ground_truth_value: object,
    notes_text: object,
    *,
    canonical_key: str = "",
) -> bool:
    """Check if a ground-truth metadata value (bank, insurer, coverage, recurring, rate)
    is explicitly stated inside a prediction row's `notes` string.
    """
    if is_empty_value(ground_truth_value) or is_empty_value(notes_text):
        return False

    gt_norm = normalize_text(ground_truth_value)
    notes_norm = normalize_text(notes_text)
    if not gt_norm or not notes_norm:
        return False

    # Special handling for recurring Yes/No flags inside notes (e.g., "Single | Recurring: No")
    if canonical_key == "is_recurring_investment" and gt_norm in {"yes", "no"}:
        return bool(re.search(rf"\brecurring\s*:\s*{re.escape(gt_norm)}\b", notes_norm))

    # Avoid matching overly short generic tokens (<=2 chars) loosely inside notes
    if len(gt_norm) <= 2:
        return False

    return bool(re.search(rf"(?<![a-z0-9]){re.escape(gt_norm)}(?![a-z0-9])", notes_norm))
