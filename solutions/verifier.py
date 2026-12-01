"""
Deterministic post-extraction verifier:
  1. Verbatim source grounding (checks whether each extracted value_raw appears in the
     PyMuPDF / PaddleOCR / Excel source text and calibrates record confidence).
  2. Cross-field financial arithmetic reconciliation (bank statement balance equation,
     investment shares * price == market_value, unrealized P&L, portfolio sum, and
     private-fund commitment reconciliation).

Zero LLM cost (<2 ms per document).
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

from utils.models import ExtractedRecord, PageUnit, parse_numeric_value

_DIGIT_TOKEN_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _normalize_num_token(token: str) -> str:
    cleaned = token.replace(",", "").strip()
    if "." in cleaned:
        cleaned = cleaned.rstrip("0").rstrip(".")
    return cleaned.lstrip("0") or "0"


def _extract_source_number_set(text: str) -> set[str]:
    nums: set[str] = set()
    for m in _DIGIT_TOKEN_RE.finditer(text or ""):
        raw = m.group(0)
        nums.add(raw.replace(",", ""))
        nums.add(_normalize_num_token(raw))
    return nums


def _candidate_tokens_for_record(rec: ExtractedRecord) -> List[str]:
    candidates: List[str] = []
    raw = (rec.value_raw or "").strip()
    if raw:
        for m in _DIGIT_TOKEN_RE.finditer(raw):
            tok = m.group(0)
            candidates.append(tok.replace(",", ""))
            candidates.append(_normalize_num_token(tok))
    if rec.value_numeric is not None:
        v = abs(rec.value_numeric)
        candidates.append(_normalize_num_token(f"{v:.2f}"))
        candidates.append(_normalize_num_token(f"{v:.4f}"))
        if v == int(v):
            candidates.append(str(int(v)))
        # Handle shorthand conversions like "$1.5M" -> 1500000 or "1.5"
        for scale in (1e3, 1e6, 1e9):
            if v >= scale:
                candidates.append(_normalize_num_token(f"{v / scale:.2f}"))
                candidates.append(_normalize_num_token(f"{v / scale:.1f}"))
    # Preserve order, deduplicate
    out: List[str] = []
    seen: set[str] = set()
    for c in candidates:
        if c and c not in seen:
            seen.add(c)
            out.append(c)
    return out


def _unit_matches_record(unit: PageUnit, rec: ExtractedRecord) -> bool:
    if rec.page_number is not None and unit.page_number is not None:
        if rec.page_number == unit.page_number:
            return True
    sec = (rec.section_or_sheet or "").strip().lower()
    usec = (unit.section_or_sheet or "").strip().lower()
    if sec and usec and (sec == usec or sec in usec or usec in sec):
        return True
    return False


def _approx_equal(actual: float, expected: float, rel_tol: float = 0.015, abs_tol: float = 1.5) -> bool:
    diff = abs(actual - expected)
    return diff <= max(abs_tol, rel_tol * max(abs(actual), abs(expected), 1.0))


def _run_arithmetic_checks(records: List[ExtractedRecord]) -> List[Dict[str, Any]]:
    checks: List[Dict[str, Any]] = []

    # 1. Bank statement reconciliation: beginning + deposits - withdrawals == ending
    bank_by_entity: Dict[str, Dict[str, float]] = defaultdict(dict)
    for r in records:
        if r.document_type in ("bank_statement", "cash_on_hand") and r.value_numeric is not None:
            ent = (r.entity_or_ticker or r.section_or_sheet or "account").strip()
            key = r.metric_key.strip().lower()
            if key in ("beginning_balance", "ending_balance", "total_deposits", "total_withdrawals"):
                bank_by_entity[ent].setdefault(key, r.value_numeric)

    for ent, vals in bank_by_entity.items():
        if {"beginning_balance", "ending_balance", "total_deposits", "total_withdrawals"} <= set(vals):
            beg = vals["beginning_balance"]
            dep = abs(vals["total_deposits"])
            wdr = abs(vals["total_withdrawals"])
            end = vals["ending_balance"]
            expected = beg + dep - wdr
            delta = round(end - expected, 2)
            ok = _approx_equal(end, expected, rel_tol=0.005, abs_tol=1.0)
            checks.append(
                {
                    "name": f"Bank balance ({ent})",
                    "category": "bank_statement",
                    "status": "pass" if ok else "mismatch",
                    "delta": delta,
                    "detail": (
                        f"{beg:,.2f} + {dep:,.2f} - {wdr:,.2f} = {expected:,.2f} vs ending {end:,.2f}"
                        + ("" if ok else f" (delta {delta:+,.2f})")
                    ),
                }
            )

    # 2. Investment per-entity checks: shares * market_price == market_value; market_value - cost_basis == unrealized_pl
    inv_by_entity: Dict[str, Dict[str, float]] = defaultdict(dict)
    inv_mv_currency: Dict[str, str] = {}
    portfolio_totals_by_ccy: Dict[str, List[Tuple[str, float]]] = defaultdict(list)
    holding_mvs: List[Tuple[str, float, str]] = []
    cash_sweeps: List[Tuple[float, str]] = []

    for r in records:
        if r.document_type not in ("investment", "investments") or r.value_numeric is None:
            continue
        ent = (r.entity_or_ticker or "").strip()
        key = r.metric_key.strip().lower()
        ccy = (r.currency or "").strip().upper()
        if key == "total_portfolio_value":
            portfolio_totals_by_ccy[ccy].append((ent or "Portfolio", r.value_numeric))
        elif key == "cash_sweep":
            cash_sweeps.append((r.value_numeric, ccy))
        elif ent:
            if key not in inv_by_entity[ent]:
                inv_by_entity[ent][key] = r.value_numeric
                if key == "market_value":
                    inv_mv_currency[ent] = ccy

    for ent, vals in inv_by_entity.items():
        if "market_value" in vals:
            holding_mvs.append((ent, vals["market_value"], inv_mv_currency.get(ent, "")))
        if {"shares", "market_price", "market_value"} <= set(vals):
            expected = vals["shares"] * vals["market_price"]
            actual = vals["market_value"]
            delta = round(actual - expected, 2)
            ok = _approx_equal(actual, expected, rel_tol=0.02, abs_tol=2.0)
            checks.append(
                {
                    "name": f"Position math ({ent})",
                    "category": "investment",
                    "status": "pass" if ok else "mismatch",
                    "delta": delta,
                    "detail": (
                        f"{vals['shares']:,.4g} × {vals['market_price']:,.2f} = {expected:,.2f} vs MV {actual:,.2f}"
                        + ("" if ok else f" (delta {delta:+,.2f})")
                    ),
                }
            )
        if {"market_value", "cost_basis", "unrealized_pl"} <= set(vals):
            expected_pl = vals["market_value"] - vals["cost_basis"]
            actual_pl = vals["unrealized_pl"]
            delta = round(actual_pl - expected_pl, 2)
            ok = _approx_equal(actual_pl, expected_pl, rel_tol=0.02, abs_tol=2.0)
            checks.append(
                {
                    "name": f"Unrealized P&L ({ent})",
                    "category": "investment",
                    "status": "pass" if ok else "mismatch",
                    "delta": delta,
                    "detail": (
                        f"MV {vals['market_value']:,.2f} - Cost {vals['cost_basis']:,.2f} = {expected_pl:,.2f} "
                        f"vs P&L {actual_pl:,.2f}" + ("" if ok else f" (delta {delta:+,.2f})")
                    ),
                }
            )

    # Currency-scoped portfolio sum reconciliation (never mix distinct currencies into one total)
    distinct_holding_ccys = {c for _, _, c in holding_mvs if c}
    for tot_ccy, totals_in_ccy in portfolio_totals_by_ccy.items():
        if len(totals_in_ccy) != 1:
            continue
        if tot_ccy:
            matched_mvs = [(e, v) for e, v, c in holding_mvs if c in (tot_ccy, "")]
            matched_cash = [v for v, c in cash_sweeps if c in (tot_ccy, "")]
        else:
            if len(distinct_holding_ccys) > 1:
                # Skip ambiguous currency-less total when holdings span multiple explicit currencies
                continue
            matched_mvs = [(e, v) for e, v, _ in holding_mvs]
            matched_cash = [v for v, _ in cash_sweeps]

        if len(matched_mvs) < 2:
            continue
        sum_mv = sum(v for _, v in matched_mvs) + sum(matched_cash)
        tot_label, tot_val = totals_in_ccy[0]
        delta = round(tot_val - sum_mv, 2)
        ok = _approx_equal(tot_val, sum_mv, rel_tol=0.02, abs_tol=5.0)
        ccy_prefix = f"{tot_ccy} " if tot_ccy else ""
        checks.append(
            {
                "name": f"Portfolio sum ({tot_label}{f', {tot_ccy}' if tot_ccy else ''})",
                "category": "investment",
                "status": "pass" if ok else "mismatch",
                "delta": delta,
                "detail": (
                    f"Sum of {len(matched_mvs)} {ccy_prefix}holdings"
                    + (" + cash sweep" if matched_cash else "")
                    + f" = {sum_mv:,.2f} vs reported total {tot_val:,.2f}"
                    + ("" if ok else f" (delta {delta:+,.2f})")
                ),
            }
        )

    # 3. Private fund / funding commitment check: called_capital + uncalled_capital == commitment
    fund_by_entity: Dict[str, Dict[str, float]] = defaultdict(dict)
    for r in records:
        if r.document_type == "funding" and r.value_numeric is not None:
            ent = (r.entity_or_ticker or "Fund").strip()
            key = r.metric_key.strip().lower()
            if key in ("commitment", "called_capital", "uncalled_capital"):
                fund_by_entity[ent].setdefault(key, r.value_numeric)

    for ent, vals in fund_by_entity.items():
        if {"commitment", "called_capital", "uncalled_capital"} <= set(vals):
            expected = vals["called_capital"] + vals["uncalled_capital"]
            actual = vals["commitment"]
            delta = round(actual - expected, 2)
            ok = _approx_equal(actual, expected, rel_tol=0.01, abs_tol=2.0)
            checks.append(
                {
                    "name": f"Fund commitment ({ent})",
                    "category": "funding",
                    "status": "pass" if ok else "mismatch",
                    "delta": delta,
                    "detail": (
                        f"Called {vals['called_capital']:,.2f} + Uncalled {vals['uncalled_capital']:,.2f} "
                        f"= {expected:,.2f} vs Commitment {actual:,.2f}"
                        + ("" if ok else f" (delta {delta:+,.2f})")
                    ),
                }
            )

    return checks


def verify_extraction(
    records: List[ExtractedRecord],
    units: List[PageUnit],
) -> Tuple[List[ExtractedRecord], Dict[str, Any]]:
    """
    Verify extracted records against source text units and run financial math checks.
    Updates `record.confidence` in place and returns a compact verification report dict.
    """
    unit_num_sets = [(u, _extract_source_number_set(u.text)) for u in units]
    all_source_text = "\n".join(u.text for u in units if u.text)
    all_nums = _extract_source_number_set(all_source_text)
    has_any_text = bool(all_source_text.strip())

    grounded_count = 0
    ungrounded_ids: List[int] = []
    vision_unverified_count = 0

    for rec in records:
        if rec.value_numeric is None and rec.value_raw:
            rec.value_numeric = parse_numeric_value(rec.value_raw)

        candidates = _candidate_tokens_for_record(rec)
        raw_clean = (rec.value_raw or "").strip()

        if not has_any_text:
            # Pure vision image with no OCR text: cannot do text grounding
            rec.confidence = 0.78
            vision_unverified_count += 1
            continue

        if not candidates:
            # Non-numeric value (e.g., date/string): check literal substring
            if raw_clean and raw_clean.lower() in all_source_text.lower():
                rec.confidence = 0.92
                grounded_count += 1
            else:
                rec.confidence = 0.45
                ungrounded_ids.append(rec.record_id)
            continue

        # 1. Check matching page/sheet unit first
        matched_same_unit = False
        for u, num_set in unit_num_sets:
            if _unit_matches_record(u, rec) and any(tok in num_set for tok in candidates):
                matched_same_unit = True
                break

        if matched_same_unit:
            bonus = 0.02 if rec.entity_or_ticker.strip() else 0.0
            rec.confidence = round(min(0.98, 0.94 + bonus), 2)
            grounded_count += 1
            continue

        # 2. Check across all extracted source units
        if any(tok in all_nums for tok in candidates):
            rec.confidence = 0.88
            grounded_count += 1
            continue

        # 3. Not found in source text -> flag as low-confidence ungrounded candidate
        rec.confidence = 0.35
        ungrounded_ids.append(rec.record_id)

    checks = _run_arithmetic_checks(records)
    mismatches = [c for c in checks if c["status"] == "mismatch"]
    avg_conf = (
        round(sum(r.confidence for r in records) / len(records), 3)
        if records
        else 0.0
    )

    summary = {
        "grounded_count": grounded_count,
        "ungrounded_count": len(ungrounded_ids),
        "ungrounded_record_ids": ungrounded_ids,
        "vision_unverified_count": vision_unverified_count,
        "avg_confidence": avg_conf,
        "checks": checks,
        "mismatch_count": len(mismatches),
    }
    return records, summary
