---
description: Search open academic indexes for a topic, deduplicate candidates, rank transparently with Python arithmetic, and verify real open-access PDF downloads.
---

# Academic paper triage and verified retrieval

## 1. Multi-source discovery

Query open academic APIs via `python3` (`urllib.request`) or `curl`:
- **arXiv API**: `https://export.arxiv.org/api/query?search_query=all:<url-encoded-query>&start=0&max_results=15&sortBy=relevance`
- **Semantic Scholar Graph API** (citation & venue enrichment): `https://api.semanticscholar.org/graph/v1/paper/search?query=<url-encoded-query>&limit=15&fields=title,authors,year,venue,citationCount,openAccessPdf,externalIds,url`
- **OpenAlex API** (fallback / broader coverage): `https://api.openalex.org/works?search=<url-encoded-query>&per-page=15`

Deduplicate candidates by arXiv ID, DOI, or normalized lowercase title. Filter to candidates with a publicly downloadable PDF URL (`https://arxiv.org/pdf/<id>.pdf` or verified `openAccessPdf.url`).

## 2. Transparent ranking rubric

Compute every score with Python (never mental arithmetic) on a 0–100 scale:
- **Topic relevance (0–40)**: direct alignment with the core problem, method, and constraints.
- **Technical impact & rigor (0–25)**: venue quality, age-normalized citations, or foundational standing.
- **Recency & momentum (0–20)**: current state of the art or active follow-on adoption.
- **Implementation availability (0–15)**: official code repository, clear pseudocode, or reproducible benchmarks.

When two top candidates are near-duplicates (e.g., minor incremental variants), prefer methodological diversity so the final shortlist covers distinct approaches.

## 3. Download verification and integrity

- Confirm every downloaded PDF on disk is non-empty and starts with the `%PDF-` magic header (`b"%PDF-"`).
- Reject HTML interstitials or error pages disguised with a `.pdf` suffix; retry with an alternate mirror or promote the next highest-ranked valid candidate.
- Never fabricate titles, authors, venues, citation counts, URLs, or code links; leave unavailable links empty.
