"""Prompt-driven document unit triage (domain-agnostic, zero hardcoded YAML schema).

Given any free-form `prompt` / `question` and a large list of `Unit`s (e.g., 50-100 PDF pages
or multi-sheet Excel chunks), ranks units via BM25-lite + numeric/table density - boilerplate
penalties + running-header damping, returning anchor units + Top-K highest-scoring units in
original document order.
"""

from __future__ import annotations

import math
import re
from typing import Sequence

from ..common import Unit

_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were", "have", "has",
    "what", "which", "where", "when", "who", "how", "please", "extract", "find", "list",
    "show", "give", "tell", "all", "any", "into", "about", "document", "file", "page", "pages",
    "can", "you", "does", "not", "but", "its", "their", "there", "these", "those", "also",
})
_NUMERIC_RE = re.compile(r"(?:[$€£¥]|US\$|HK\$|SG\$|RMB|USD|SGD)?\s*[-+]?\d[\d,]*(?:\.\d+)?%?")
_BOILERPLATE_RE = re.compile(
    r"intentionally left blank|privacy notice|terms and conditions|governing law|table of contents",
    re.IGNORECASE,
)


def extract_prompt_terms(prompt: str) -> list[str]:
    """Extract normalized ASCII tokens and CJK 2-grams from any free-form prompt."""
    terms: list[str] = []
    for w in re.findall(r"[A-Za-z0-9_./-]{2,}", (prompt or "").lower()):
        if w not in _STOPWORDS and not w.isdigit():
            terms.append(w)
    for chunk in re.findall(r"[\u4e00-\u9fff]{2,}", prompt or ""):
        if len(chunk) <= 4:
            terms.append(chunk)
        for i in range(len(chunk) - 1):
            terms.append(chunk[i : i + 2])
    return list(dict.fromkeys(terms))


def triage_units(
    units: Sequence[Unit],
    prompt: str,
    *,
    threshold: int = 12,
    top_k: int = 10,
    anchor_count: int = 2,
) -> tuple[list[Unit], str | None]:
    """Select the most relevant units for `prompt` when `len(units) > threshold`.

    Returns `(selected_units, triage_note)`. Preserves original document order.
    """
    n = len(units)
    if n <= threshold or not (prompt or "").strip():
        return list(units), None

    terms = extract_prompt_terms(prompt)
    lowers = [(u.text or "").lower() for u in units]

    # Running-header/footer damping: ignore terms appearing on >= 70% of units
    doc_freq = {t: sum(1 for low in lowers if t in low) for t in terms}
    df_cap = int(n * 0.70) if n >= 6 else n + 1

    scores: list[float] = []
    for idx, u in enumerate(units):
        low = lowers[idx]
        score = 0.0
        matched = 0
        for term in terms:
            df = doc_freq.get(term, 0)
            if df == 0 or df >= df_cap:
                continue
            tf = low.count(term)
            if tf > 0:
                matched += 1
                idf = math.log(1.0 + (n - df + 0.5) / (df + 0.5))
                score += idf * (1.0 + math.log1p(tf))
        score += 1.5 * max(0, matched - 1)
        score += min(3.0, len(_NUMERIC_RE.findall(u.text or "")) * 0.10)
        if _BOILERPLATE_RE.search(low):
            score -= 4.0
        # Slight boost for units carrying visual/image content when text is sparse
        if u.image is not None and len(low.strip()) < 60:
            score += 0.5
        scores.append(score)

    keep: set[int] = set(range(min(anchor_count, n)))
    ranked = sorted(range(n), key=lambda i: -scores[i])
    cap = max(anchor_count + 1, min(top_k, n))
    for i in ranked:
        if len(keep) >= cap:
            break
        keep.add(i)
        # Include immediate next unit of the #1 hit for multi-page tables/continuations
        if i == ranked[0] and i + 1 < n and len(keep) < cap:
            keep.add(i + 1)

    selected = [units[i] for i in sorted(keep)]
    kept_names = ", ".join(u.name for u in selected[:6]) + ("..." if len(selected) > 6 else "")
    note = f"hybrid prompt triage kept {len(selected)}/{n} units ({kept_names})"
    return selected, note
