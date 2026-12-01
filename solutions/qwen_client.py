"""
Async OpenAI-compatible client for local Qwen3.8 financial key-value extraction.

All document_type categories, key definitions, and per-solution prompt preambles are
compiled dynamically from `extraction_schema.yaml` (referenced in `config.yaml`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, List, Optional

import httpx

from utils import ConfigNode, load_extraction_schema
from utils.image_utils import bytes_to_data_url
from utils.models import (
    DeadlineBudget,
    ExtractedRecord,
    PageUnit,
    normalize_doc_type,
    parse_numeric_value,
)

logger = logging.getLogger(__name__)


def build_system_prompt(
    schema: dict[str, Any],
    doc_type_hint: Optional[str] = None,
) -> str:
    """Dynamically compile the Qwen3.8 system prompt from `extraction_schema.yaml`."""
    ps = schema.get("prompt_settings", {})
    doc_types: dict[str, Any] = schema.get("document_types", {})

    lines: List[str] = [
        ps.get("role_instruction", "You are a precision financial key-value extraction engine."),
        "",
        "Allowed `document_type` categories: " + " | ".join(doc_types.keys()),
        "",
        "Key Definitions by `document_type`:",
    ]

    allowed_types = set(doc_types.keys())
    hint_norm = normalize_doc_type(doc_type_hint, allowed_types=allowed_types) if doc_type_hint else None

    # Order hinted document_type first if provided, while keeping all types for mixed docs
    ordered_types = list(doc_types.keys())
    if hint_norm and hint_norm in ordered_types:
        ordered_types.remove(hint_norm)
        ordered_types.insert(0, hint_norm)

    for dtype in ordered_types:
        spec = doc_types.get(dtype) or {}
        rule = spec.get("extraction_rule", "")
        keys_map: dict[str, str] = spec.get("keys") or {}
        if hint_norm and dtype != hint_norm and len(keys_map) > 6:
            # Compact summary for non-primary categories to keep prompt tight and fast
            key_str = ", ".join(keys_map.keys())
            lines.append(f"- {dtype}: keys=[{key_str}] ({rule})")
        else:
            key_defs = "; ".join(f"{k} ({v})" for k, v in keys_map.items())
            lines.append(f"- {dtype}: {key_defs}")
            if rule:
                lines.append(f"  rule: {rule}")

    rules = ps.get("global_rules") or []
    if rules:
        lines.append("")
        lines.append("Rules:")
        for idx, r in enumerate(rules, start=1):
            lines.append(f"{idx}. {r}")

    if fmt := ps.get("output_format_instruction"):
        lines.append("")
        lines.append(fmt)
    if ex := ps.get("few_shot_example"):
        lines.append("Example:")
        lines.append(ex)

    return "\n".join(lines)


def match_glossary_terms(text: str, schema: dict[str, Any]) -> List[dict[str, Any]]:
    """
    On-demand glossary matcher: returns ONLY domain_glossary entries whose aliases
    actually appear in the chunk text (0 extra prompt tokens when not present).
    """
    glossary = schema.get("domain_glossary") or []
    if not glossary or not text:
        return []
    lower = f" {text.lower()} "
    matched: List[dict[str, Any]] = []
    for entry in glossary:
        aliases = entry.get("aliases") or [entry.get("term", "")]
        for alias in aliases:
            a = str(alias).strip().lower()
            if not a:
                continue
            # Short acronyms (<=4 chars) use word-boundary matching to avoid false positives
            if len(a) <= 4 and a.isalnum():
                if re.search(rf"\b{re.escape(a)}\b", lower):
                    matched.append(entry)
                    break
            elif a in lower:
                matched.append(entry)
                break
    return matched


def build_user_prompt(
    chunk: List[PageUnit],
    client_name: str,
    source_file: str,
    doc_type_hint: Optional[str],
    solution_mode: str,
    schema: dict[str, Any],
    use_vision: bool,
    max_chars_per_call: int,
    carry_context: str = "",
) -> str:
    """Build the solution-specific user prompt payload for a 1..5 page/sheet chunk."""
    solution_contexts = schema.get("prompt_settings", {}).get("solution_contexts", {})
    mode_context = solution_contexts.get(solution_mode, "")

    hint_line = (
        f"Optional hint: document_type='{doc_type_hint}' (still tag mixed items accurately per row)."
        if doc_type_hint
        else "Auto-detect document_type per row (file may contain mixed document types)."
    )

    text_sections: List[str] = [
        f"Client: {client_name} | File: {source_file} | Pipeline: {solution_mode}",
        hint_line,
    ]
    if mode_context:
        text_sections.append(f"Context: {mode_context}")
    if carry_context:
        text_sections.append(carry_context)

    # Inject ONLY domain glossary definitions matched in this chunk (e.g., SRS, T-Bill, Private Fund, FCN, ILP)
    combined_chunk_text = "\n".join(u.text for u in chunk if u.text)
    matched_glossary = match_glossary_terms(combined_chunk_text, schema)
    if matched_glossary:
        text_sections.append("Matched Domain Term Definitions (follow these classifications strictly):")
        for g in matched_glossary:
            text_sections.append(f"- {g.get('term')}: {g.get('definition')}")

    text_sections.append('Extract key financial numbers from ALL sections below into compact JSON {"r":[[...]]}:')

    total_body_chars = sum(len((u.text or "").strip()) for u in chunk)
    effective_char_budget = max(max_chars_per_call, total_body_chars) if len(chunk) > 1 and total_body_chars <= max_chars_per_call * 2 else max_chars_per_call
    per_unit_char_cap = max(1500, effective_char_budget // max(1, len(chunk)))
    for unit in chunk:
        header = f"\n### [{unit.section_or_sheet} | page={unit.page_number or 1}]"
        body = (unit.text or "").strip()
        if len(body) > per_unit_char_cap and total_body_chars > effective_char_budget:
            body = body[:per_unit_char_cap] + "\n...[truncated]"
        text_sections.append(header)
        if body:
            text_sections.append(body)
        elif use_vision and unit.image_jpeg_bytes:
            text_sections.append("(See attached image.)")

    return "\n".join(text_sections)


_NUMERIC_SIGNAL_RE = re.compile(
    r"(?:US\$|HK\$|SG\$|CA\$|AU\$|NT\$|RMB|CNY|USD|HKD|SGD|CAD|EUR|GBP|JPY|[\$€£¥])\s*[-+]?\d[\d,]*(?:\.\d+)?"
    r"|\b\d{1,3}(?:,\d{3})+(?:\.\d{1,4})?\b"
    r"|\b\d+(?:\.\d+)?\s*%",
    re.IGNORECASE,
)


def count_numeric_tokens(text: str) -> int:
    """Count currency amounts, comma-formatted numbers, and percentages to estimate JSON output density."""
    if not text:
        return 0
    return len(_NUMERIC_SIGNAL_RE.findall(text))


def chunk_units_for_llm(
    units: List[PageUnit],
    pages_per_call: int,
    max_chars_per_call: int,
    *,
    use_vision: bool = False,
    sparse_max_pages_per_call: int = 12,
    sparse_max_chars_per_call: int = 22000,
    sparse_numeric_threshold: int = 30,
    max_numeric_tokens_per_call: int = 300,
) -> List[List[PageUnit]]:
    """
    Group PageUnits into LLM-sized batches using density-aware text chunking:
      - Vision calls (`use_vision=True`): strictly enforce `pages_per_call` and `max_chars_per_call`.
      - Sparse text-only calls (`<= sparse_numeric_threshold` total numeric signals): merge up to
        `sparse_max_pages_per_call` pages / `sparse_max_chars_per_call` chars into a single fast call.
      - Dense text-only tables: enforce `pages_per_call`, `max_chars_per_call`, AND
        `max_numeric_tokens_per_call` so dense holdings pages never overflow `max_tokens`.
    """
    chunks: List[List[PageUnit]] = []
    current: List[PageUnit] = []
    current_chars = 0
    current_nums = 0

    for unit in units:
        unit_chars = len(unit.text)
        unit_nums = 0 if use_vision else count_numeric_tokens(unit.text)

        if not current:
            current = [unit]
            current_chars = unit_chars
            current_nums = unit_nums
            continue

        if use_vision:
            exceeds = (len(current) >= pages_per_call) or (current_chars + unit_chars > max_chars_per_call)
        else:
            cand_chars = current_chars + unit_chars
            cand_nums = current_nums + unit_nums
            if cand_nums <= sparse_numeric_threshold:
                exceeds = (len(current) >= sparse_max_pages_per_call) or (cand_chars > sparse_max_chars_per_call)
            else:
                exceeds = (
                    len(current) >= pages_per_call
                    or cand_chars > max_chars_per_call
                    or cand_nums > max_numeric_tokens_per_call
                )

        if exceeds:
            chunks.append(current)
            current = [unit]
            current_chars = unit_chars
            current_nums = unit_nums
        else:
            current.append(unit)
            current_chars += unit_chars
            current_nums += unit_nums

    if current:
        chunks.append(current)
    return chunks


def _row_array_to_dict(arr: list[Any]) -> Optional[dict[str, Any]]:
    """Convert compact 10-element row array into normalized dict."""
    if len(arr) < 6:
        return None
    return {
        "document_type": arr[0] if len(arr) > 0 else "other",
        "section_or_sheet": arr[1] if len(arr) > 1 else "",
        "page_number": arr[2] if len(arr) > 2 else None,
        "entity_or_ticker": arr[3] if len(arr) > 3 else "",
        "metric_key": arr[4] if len(arr) > 4 else "",
        "value_raw": arr[5] if len(arr) > 5 else "",
        "currency": arr[6] if len(arr) > 6 else "",
        "unit": arr[7] if len(arr) > 7 else "",
        "as_of_date": arr[8] if len(arr) > 8 else "",
        "notes": arr[9] if len(arr) > 9 else "",
        "confidence": 0.92,
    }


def _normalize_parsed_container(obj: Any) -> List[dict[str, Any]]:
    rows = None
    if isinstance(obj, dict):
        if isinstance(obj.get("r"), list):
            rows = obj["r"]
        elif isinstance(obj.get("records"), list):
            rows = obj["records"]
    elif isinstance(obj, list):
        rows = obj

    if not rows:
        return []

    out: List[dict[str, Any]] = []
    for item in rows:
        if isinstance(item, dict):
            out.append(item)
        elif isinstance(item, list):
            converted = _row_array_to_dict(item)
            if converted:
                out.append(converted)
    return out


def _extract_json_records(raw_text: str) -> List[dict[str, Any]]:
    """Parse compact array-of-arrays or dict JSON records, with truncation recovery."""
    if not raw_text:
        return []
    text = raw_text.strip()
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()

    fence_match = re.search(r"```(?:json)?\s*(.*?)```", text, flags=re.DOTALL | re.IGNORECASE)
    if fence_match:
        text = fence_match.group(1).strip()

    try:
        parsed = json.loads(text)
        res = _normalize_parsed_container(parsed)
        if res:
            return res
    except json.JSONDecodeError:
        pass

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            res = _normalize_parsed_container(parsed)
            if res:
                return res
        except json.JSONDecodeError:
            pass

    recovered: List[dict[str, Any]] = []
    arr_pos = text.find("[")
    if arr_pos != -1:
        decoder = json.JSONDecoder()
        idx = arr_pos + 1
        n = len(text)
        while idx < n:
            while idx < n and text[idx] in " \t\r\n,":
                idx += 1
            if idx >= n or text[idx] == "]":
                break
            if text[idx] not in "[{":
                idx += 1
                continue
            try:
                elem, next_idx = decoder.raw_decode(text, idx)
                if isinstance(elem, dict) and ("metric_key" in elem or "value_raw" in elem):
                    recovered.append(elem)
                elif isinstance(elem, list):
                    converted = _row_array_to_dict(elem)
                    if converted:
                        recovered.append(converted)
                idx = next_idx
            except json.JSONDecodeError:
                break
    return recovered


def _resolve_openai_url(base_url: str, path: str) -> str:
    """Join OpenAI-compatible base_url and endpoint path without duplicating `/v1`."""
    base = (base_url or "").rstrip("/")
    rel = (path or "").lstrip("/")
    if not base:
        raise ValueError("LLM base_url is not configured.")
    if base.endswith("/v1") and rel.startswith("v1/"):
        rel = rel[3:]
    return f"{base}/{rel}" if rel else base


def _extract_content_from_chat_response(body_text: str, content_type: str = "") -> str:
    """Extract assistant content from either standard OpenAI JSON or SSE (`text/event-stream`) chunks."""
    raw = (body_text or "").strip()
    if not raw:
        return ""

    ct = (content_type or "").lower()
    is_sse = "text/event-stream" in ct or any(
        ln.lstrip().startswith("data:") for ln in raw.splitlines()[:5]
    )
    if is_sse:
        parts: List[str] = []
        for line in raw.splitlines():
            s = line.strip()
            if not s.startswith("data:"):
                continue
            payload = s[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                chunk = json.loads(payload)
            except json.JSONDecodeError:
                continue
            choice = (chunk.get("choices") or [{}])[0]
            delta = choice.get("delta") or {}
            msg = choice.get("message") or {}
            text_piece = delta.get("content") or msg.get("content") or choice.get("text") or ""
            if text_piece:
                parts.append(str(text_piece))
        return "".join(parts)

    data = json.loads(raw)
    choice = (data.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    content = msg.get("content") or choice.get("text") or ""
    return str(content)


class QwenClient:
    """
    Async OpenAI-compatible client supporting both:
      - "local": local Qwen3.8 server (e.g. http://127.0.0.1:8081/v1)
      - "coordinator": remote prod7 LLM coordinator (Bearer + optional Cookie, SSL toggle, SSE/JSON, bounded retries)
    """

    def __init__(
        self,
        cfg: ConfigNode,
        semaphore: Optional[asyncio.Semaphore] = None,
        schema: Optional[dict[str, Any]] = None,
    ) -> None:
        self.cfg = cfg
        self.provider = str(cfg.get("provider", "local")).strip().lower()
        if self.provider == "coordinator":
            coord = cfg.get("coordinator") or {}
            self.base_url = str(coord.get("base_url") or "").rstrip("/")
            self.api_key = str(coord.get("api_key") or "")
            self.model = str(coord.get("model") or cfg.model)
            self.cookie = str(coord.get("cookie") or "")
            self.chat_path = str(coord.get("chat_path") or "/v1/chat/completions")
            self.models_path = str(coord.get("models_path") or "/v1/models")
            self.verify_ssl = bool(coord.get("verify_ssl", True))
            self.send_thinking_flag = bool(coord.get("send_thinking_flag", True))
            self.stream = bool(coord.get("stream", False))
            self.max_retries = max(0, int(coord.get("max_retries", 2)))
        else:
            self.provider = "local"
            self.base_url = str(cfg.base_url).rstrip("/")
            self.api_key = str(cfg.api_key)
            self.model = str(cfg.model)
            self.cookie = ""
            self.chat_path = "/v1/chat/completions"
            self.models_path = "/v1/models"
            self.verify_ssl = True
            self.send_thinking_flag = True
            self.stream = False
            self.max_retries = 0

        self.semaphore = semaphore or asyncio.Semaphore(cfg.max_concurrent_calls)
        self.schema = schema if schema is not None else load_extraction_schema()

    @property
    def chat_url(self) -> str:
        return _resolve_openai_url(self.base_url, self.chat_path)

    @property
    def models_url(self) -> str:
        return _resolve_openai_url(self.base_url, self.models_path)

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if self.cookie:
            headers["Cookie"] = self.cookie
        return headers

    async def health(self) -> dict:
        headers = {k: v for k, v in self._headers().items() if k != "Content-Type"}
        async with httpx.AsyncClient(timeout=8.0, verify=self.verify_ssl, follow_redirects=True) as client:
            resp = await client.get(self.models_url, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict):
                data.setdefault("provider", self.provider)
            return data

    async def extract_chunk(
        self,
        chunk: List[PageUnit],
        client_name: str,
        source_file: str,
        doc_type_hint: Optional[str],
        use_vision: bool,
        budget: DeadlineBudget,
        solution_mode: str = "small_pdf",
        carry_context: str = "",
    ) -> List[ExtractedRecord]:
        """Run one bounded LLM call on a chunk (local Qwen3.8 or prod7 coordinator)."""
        if not budget.has_soft_budget(min_needed_sec=2.0):
            logger.warning("Skipping LLM chunk due to SLA soft deadline (elapsed=%.1fs)", budget.elapsed)
            return []

        system_prompt = build_system_prompt(self.schema, doc_type_hint=doc_type_hint)
        user_text = build_user_prompt(
            chunk=chunk,
            client_name=client_name,
            source_file=source_file,
            doc_type_hint=doc_type_hint,
            solution_mode=solution_mode,
            schema=self.schema,
            use_vision=use_vision,
            max_chars_per_call=self.cfg.max_chars_per_call,
            carry_context=carry_context,
        )

        if use_vision and any(u.image_jpeg_bytes for u in chunk):
            user_content: Any = [{"type": "text", "text": user_text}]
            for unit in chunk:
                if unit.image_jpeg_bytes:
                    user_content.append(
                        {
                            "type": "image_url",
                            "image_url": {"url": bytes_to_data_url(unit.image_jpeg_bytes)},
                        }
                    )
        else:
            user_content = user_text

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            "temperature": self.cfg.temperature,
            "max_tokens": self.cfg.max_tokens,
        }
        if self.send_thinking_flag:
            payload["chat_template_kwargs"] = {"enable_thinking": self.cfg.enable_thinking}
        if self.stream:
            payload["stream"] = True

        headers = self._headers()
        content = ""
        last_exc: Optional[Exception] = None
        attempts = 1 + self.max_retries

        async with self.semaphore:
            for attempt in range(1, attempts + 1):
                if not budget.has_soft_budget(min_needed_sec=1.5):
                    break
                call_timeout = min(self.cfg.request_timeout_sec, max(3.0, budget.remaining_hard - 1.5))
                try:
                    async with httpx.AsyncClient(
                        timeout=call_timeout,
                        verify=self.verify_ssl,
                        follow_redirects=True,
                    ) as client:
                        resp = await client.post(
                            self.chat_url,
                            headers=headers,
                            json=payload,
                        )
                        # Some remote OpenAI coordinators reject non-standard chat_template_kwargs
                        if (
                            resp.status_code in (400, 422)
                            and "chat_template_kwargs" in payload
                        ):
                            logger.warning(
                                "LLM provider '%s' rejected chat_template_kwargs (HTTP %s); retrying without it.",
                                self.provider,
                                resp.status_code,
                            )
                            payload = {k: v for k, v in payload.items() if k != "chat_template_kwargs"}
                            resp = await client.post(
                                self.chat_url,
                                headers=headers,
                                json=payload,
                            )
                        resp.raise_for_status()
                        content = _extract_content_from_chat_response(
                            resp.text,
                            content_type=resp.headers.get("content-type", ""),
                        )
                        if content.strip():
                            last_exc = None
                            break
                        logger.warning(
                            "LLM provider '%s' returned empty content (attempt %d/%d).",
                            self.provider,
                            attempt,
                            attempts,
                        )
                except Exception as exc:
                    last_exc = exc
                    if attempt < attempts and budget.has_soft_budget(min_needed_sec=5.0):
                        logger.warning(
                            "LLM provider '%s' attempt %d/%d failed (%s); retrying...",
                            self.provider,
                            attempt,
                            attempts,
                            exc,
                        )
                        await asyncio.sleep(min(1.5 * attempt, 3.0))
                        continue
                    raise

            if last_exc is not None and not content.strip():
                raise last_exc

        raw_items = _extract_json_records(content)

        default_page = chunk[0].page_number if chunk else 1
        default_section = chunk[0].section_or_sheet if chunk else ""
        allowed_types = set((self.schema.get("document_types") or {}).keys())

        records: List[ExtractedRecord] = []
        for item in raw_items:
            metric_key = str(item.get("metric_key") or "").strip()
            value_raw = str(item.get("value_raw") or "").strip()
            if not metric_key or not value_raw:
                continue

            page_num = item.get("page_number")
            try:
                page_num_int = int(page_num) if page_num not in (None, "") else default_page
            except (TypeError, ValueError):
                page_num_int = default_page

            conf_raw = item.get("confidence", 0.90)
            try:
                conf = max(0.0, min(1.0, float(conf_raw)))
            except (TypeError, ValueError):
                conf = 0.90

            records.append(
                ExtractedRecord(
                    client_name=client_name,
                    source_file=source_file,
                    document_type=normalize_doc_type(
                        item.get("document_type") or doc_type_hint,
                        allowed_types=allowed_types or None,
                    ),
                    section_or_sheet=str(item.get("section_or_sheet") or default_section).strip(),
                    page_number=page_num_int,
                    entity_or_ticker=str(item.get("entity_or_ticker") or "").strip(),
                    metric_key=metric_key,
                    value_raw=value_raw,
                    value_numeric=parse_numeric_value(value_raw),
                    currency=str(item.get("currency") or "").strip().upper(),
                    unit=str(item.get("unit") or "").strip(),
                    as_of_date=str(item.get("as_of_date") or "").strip(),
                    confidence=round(conf, 3),
                    notes=str(item.get("notes") or "").strip(),
                )
            )

        return records

    async def select_triage_pages(
        self,
        page_fingerprints: List[str],
        valid_pages: set[int],
        max_pages: int,
        filename: str,
        total_pages: int,
        budget: DeadlineBudget,
        doc_type_hint: Optional[str] = None,
        toc_summary: str = "",
        max_tokens: int = 160,
        timeout_sec: float = 12.0,
    ) -> List[int]:
        """
        Single-shot, language-agnostic semantic page router for large PDFs.
        Sees compact 1-line fingerprints of candidate pages + active YAML schema categories
        and returns up to `max_pages` 1-based page numbers in ascending order.
        """
        if not page_fingerprints or not valid_pages or max_pages <= 0:
            return []
        if not budget.has_soft_budget(min_needed_sec=6.0):
            return []

        doc_types = self.schema.get("document_types") or {}
        cat_lines = []
        for dt, spec in doc_types.items():
            if dt == "other" or not isinstance(spec, dict):
                continue
            desc = str(spec.get("description") or "").strip()
            cat_lines.append(f"- {dt}: {desc}" if desc else f"- {dt}")

        system_prompt = (
            "You are a fast, language-agnostic financial document page router.\n"
            "Select ONLY pages that contain actual client financial records, holdings, account balances, "
            "policy schedules, cash/surrender value tables, loans, income, or expenses (in ANY language).\n"
            "Target schema categories:\n"
            + "\n".join(cat_lines)
            + "\n\nRules:\n"
            "1. Include multi-page table continuations even if column headers are not repeated.\n"
            "2. Exclude blank pages, table of contents, legal clauses/T&C, privacy notices, definitions/glossaries, and marketing pages.\n"
            "3. Prefer real client figures over generic hypothetical/legal examples.\n"
            "4. Output ONLY compact minified JSON with 1-based page integers in ascending order (no commentary, no code fences): "
            '{"p":[1,2,5]}'
        )

        user_lines = [
            f"File: {filename} | Total pages: {total_pages} | Select up to {max_pages} highest-value financial data pages.",
        ]
        if doc_type_hint:
            user_lines.append(f"Document type hint: {doc_type_hint}")
        if toc_summary:
            user_lines.append(f"PDF Bookmarks/TOC: {toc_summary}")
        user_lines.append("Candidate page fingerprints:")
        user_lines.extend(page_fingerprints)
        user_lines.append(f'Return ONLY JSON {{"p":[...]}} with at most {max_pages} page numbers.')

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": "\n".join(user_lines)},
            ],
            "temperature": 0.0,
            "max_tokens": max(64, int(max_tokens)),
        }
        if self.send_thinking_flag:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        if self.stream:
            payload["stream"] = True

        headers = self._headers()
        call_timeout = min(float(timeout_sec), max(4.0, budget.remaining_soft * 0.25))

        async with self.semaphore:
            async with httpx.AsyncClient(
                timeout=call_timeout,
                verify=self.verify_ssl,
                follow_redirects=True,
            ) as client:
                resp = await client.post(self.chat_url, headers=headers, json=payload)
                if resp.status_code == 400 and "chat_template_kwargs" in payload:
                    payload = {k: v for k, v in payload.items() if k != "chat_template_kwargs"}
                    resp = await client.post(self.chat_url, headers=headers, json=payload)
                resp.raise_for_status()
                content = _extract_content_from_chat_response(
                    resp.text,
                    content_type=resp.headers.get("content-type", ""),
                )

        return parse_triage_page_numbers(content, valid_pages=valid_pages, max_pages=max_pages)

    async def map_table_headers(
        self,
        tables: List[Any],
        budget: DeadlineBudget,
        doc_type_hint: Optional[str] = None,
        max_tokens: int = 640,
        timeout_sec: float = 16.0,
    ) -> dict[str, dict[str, Any]]:
        """
        Single-shot table-header schema mapper (Lever #1): sends ONLY column headers +
        4 sample rows per homogeneous table and returns `{table_id: mapping_dict}` so
        Python can deterministically emit all rows.
        """
        if not tables or not budget.has_soft_budget(min_needed_sec=5.0):
            return {}

        from solutions.table_fastpath import (
            build_header_mapping_prompts,
            parse_header_mapping_response,
        )

        system_prompt, user_prompt = build_header_mapping_prompts(
            tables=tables,
            schema=self.schema,
            doc_type_hint=doc_type_hint,
        )

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.0,
            "max_tokens": max(256, int(max_tokens)),
        }
        if self.send_thinking_flag:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        if self.stream:
            payload["stream"] = True

        headers = self._headers()
        call_timeout = min(float(timeout_sec), max(5.0, budget.remaining_soft * 0.45))

        async with self.semaphore:
            async with httpx.AsyncClient(
                timeout=call_timeout,
                verify=self.verify_ssl,
                follow_redirects=True,
            ) as client:
                resp = await client.post(self.chat_url, headers=headers, json=payload)
                if resp.status_code in (400, 422) and "chat_template_kwargs" in payload:
                    payload = {k: v for k, v in payload.items() if k != "chat_template_kwargs"}
                    resp = await client.post(self.chat_url, headers=headers, json=payload)
                resp.raise_for_status()
                content = _extract_content_from_chat_response(
                    resp.text,
                    content_type=resp.headers.get("content-type", ""),
                )

        return parse_header_mapping_response(content)


def parse_triage_page_numbers(raw_content: str, valid_pages: set[int], max_pages: int) -> List[int]:
    """Parse {"p":[1,2,...]} (or JSON array / fallback ints) into sorted valid 1-based page numbers."""
    text = (raw_content or "").strip()
    if not text:
        return []
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)

    parsed_list: List[Any] = []
    # Try JSON object or array extraction
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        s_idx = text.find(open_ch)
        e_idx = text.rfind(close_ch)
        if s_idx != -1 and e_idx > s_idx:
            try:
                obj = json.loads(text[s_idx : e_idx + 1])
                if isinstance(obj, dict):
                    for key in ("p", "pages", "selected_pages", "page_numbers"):
                        if isinstance(obj.get(key), list):
                            parsed_list = obj[key]
                            break
                elif isinstance(obj, list):
                    parsed_list = obj
                if parsed_list:
                    break
            except json.JSONDecodeError:
                continue

    if not parsed_list:
        parsed_list = [int(m) for m in re.findall(r"\b\d+\b", text)]

    selected: List[int] = []
    seen: set[int] = set()
    for item in parsed_list:
        try:
            p_num = int(item)
        except (TypeError, ValueError):
            continue
        if p_num in valid_pages and p_num not in seen:
            seen.add(p_num)
            selected.append(p_num)
            if len(selected) >= max_pages:
                break
    return sorted(selected)
