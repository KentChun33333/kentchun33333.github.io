"""File-by-file LLM semantic evaluator for reconciling noisy labels with predictions.

Used as Stage 2 in `validator/evaluate.py` (enabled via `--use-llm`) AFTER Stage 1
deterministic normalization, alias mapping, and column projection.

For each file that still has unresolved (`missed` or `wrong_value`) label rows:
  - Sends ONLY that file's unresolved label rows alongside that file's prediction
    rows (with `document_type`, `section_or_sheet`, `entity_or_ticker`, `metric_key`,
    `value_raw`, `currency`, `notes`).
  - Explicitly instructs the LLM to handle:
      * Unaligned / melted / out-of-order label rows (e.g., `moomoo.webp` where
        multiple `Currency`, `Investment product`, `Investment name`, and
        `Indicative market value` rows appear in separate blocks without row IDs)
      * Cross-key and cross-document_type equivalence (e.g., `Property` loan vs
        `liabilities`, `Insurance payout / Investment name='Critical Illness'` vs
        `insurance / coverage='Critical Illness'`, bank/insurer in `notes`)
      * Abbreviations, truncated names (`Acc...`), and label OCR typos (`Jnit Trusts`,
        `:quities`, `Critical Iliness`, `OA` vs `CPF Ordinary Account (OA)`)
  - Returns validated match decisions plus a concise high-level mapping note to
    append onto the original prediction `notes` in `merge_pred.csv`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence

import httpx

from solutions.qwen_client import QwenClient, _extract_content_from_chat_response
from utils import load_config

logger = logging.getLogger(__name__)

_JSON_BLOCK_RE = re.compile(r"\{.*\}", re.DOTALL)


@dataclass
class LLMJudgeDecision:
    """Validated per-label decision returned by the file-by-file LLM evaluator."""

    label_index: int
    pred_index: Optional[int]
    status: str  # "correct" | "wrong_value" | "missed"
    matched_value: str = ""
    mapping_note: str = ""


LLMFileJudgeFn = Callable[
    [str, List[Dict[str, Any]], List[Dict[str, Any]]],
    Awaitable[List[LLMJudgeDecision]],
]

_SYSTEM_PROMPT = """\
You are a precision financial-extraction evaluation judge.
You receive ONE file's unresolved ground-truth label rows (`labels`) and ALL model prediction rows (`predictions`) for that same file.

Important domain context:
- Labels may come from column-melted spreadsheets where rows are OUT OF ORDER and NOT aligned across keys (e.g., 10 `Investment product` rows, then 9 `Investment name` rows, then 4 `Indicative market value` rows, without entity IDs). Match by semantic meaning and value, NOT by row order.
- A single prediction row holds multiple fields (`document_type`, `entity_or_ticker`, `metric_key`, `value_raw`, `currency`, `notes`). A label for `Currency`, `Account name`, `Investment name`, `Plan name`, `Bank/ insurer name`, `Coverage`, or `Interest rate` may be satisfied by `entity_or_ticker`, `currency`, `notes`, OR `value_raw` of a prediction row.
- Label `document_type` may use finer sub-categories (e.g., `Property` = housing loan -> `liabilities`, `Investment income` / `Rental Income` / `Insurance payout` -> `income`, `Monthly expenses` -> `expenses`).
- Labels may contain abbreviations, truncated strings (`...`), or OCR typos (e.g., `OA` = `CPF Ordinary Account (OA)`, `Great Eastern` = `The Great Eastern Life Assurance Company Limited`, `Jnit Trusts` = `Unit Trusts`, `:quities` = `Equities`, `Critical Iliness` = `Critical Illness`).
- NEVER invent matches when the value genuinely differs or is missing.

For EACH label row `l`, decide:
- `"correct"`: a prediction row clearly extracted this same item/value (even under a different `metric_key`, `document_type`, abbreviation, OCR typo, or inside `entity_or_ticker`/`currency`/`notes`).
- `"wrong_value"`: a prediction row clearly corresponds to the same field/entity, but extracted a materially different value.
- `"missed"`: no prediction row extracted this field/value (`p` must be `null`).

Output ONLY compact minified JSON (no markdown fences, no commentary):
{"m":[{"l":<label_id>,"p":<pred_id_or_null>,"s":"correct"|"wrong_value"|"missed","v":"<matched_value_from_pred_or_empty>","n":"<concise high-level mapping note, e.g. label(doc_type/key)->pred(doc_type/field): reason>"}]}
"""


def _build_file_user_prompt(
    file_name: str,
    unresolved_labels: List[Dict[str, Any]],
    file_predictions: List[Dict[str, Any]],
) -> str:
    payload = {
        "file_name": file_name,
        "labels": unresolved_labels,
        "predictions": file_predictions,
    }
    return (
        "Compare unresolved `labels` against `predictions` for this file and return JSON `{\"m\":[...]}`.\n"
        + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    )


def parse_llm_judge_response(
    raw_content: str,
    valid_label_ids: set[int],
    valid_pred_ids: set[int],
) -> List[LLMJudgeDecision]:
    """Parse and strictly validate LLM judge JSON output."""
    if not raw_content:
        return []
    text = raw_content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)

    obj: Any = None
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        m = _JSON_BLOCK_RE.search(text)
        if m:
            try:
                obj = json.loads(m.group(0))
            except json.JSONDecodeError:
                return []

    if not isinstance(obj, dict):
        return []
    items = obj.get("m") or obj.get("matches") or []
    if not isinstance(items, list):
        return []

    decisions: List[LLMJudgeDecision] = []
    seen_labels: set[int] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            l_id = int(item.get("l"))
        except (TypeError, ValueError):
            continue
        if l_id not in valid_label_ids or l_id in seen_labels:
            continue

        status = str(item.get("s") or "").strip().lower()
        if status not in {"correct", "wrong_value", "missed"}:
            continue

        p_raw = item.get("p")
        p_id: Optional[int] = None
        if p_raw not in (None, "", "null"):
            try:
                cand = int(p_raw)
                if cand in valid_pred_ids:
                    p_id = cand
            except (TypeError, ValueError):
                p_id = None

        if status in {"correct", "wrong_value"} and p_id is None:
            status = "missed"
        if status == "missed":
            p_id = None

        matched_val = str(item.get("v") or "").strip()
        note = str(item.get("n") or "").strip()
        seen_labels.add(l_id)
        decisions.append(
            LLMJudgeDecision(
                label_index=l_id,
                pred_index=p_id,
                status=status,
                matched_value=matched_val,
                mapping_note=note,
            )
        )
    return decisions


class LLMFileJudge:
    """Async file-by-file LLM evaluator reusing `config.yaml` / `QwenClient` settings."""

    def __init__(
        self,
        *,
        config_path: Optional[Path | str] = None,
        max_concurrent: int = 2,
        timeout_sec: float = 45.0,
        max_tokens: int = 1200,
        max_labels_per_batch: int = 25,
        max_preds_per_call: int = 80,
    ) -> None:
        cfg = load_config(config_path=Path(config_path) if config_path else None)
        self.qwen = QwenClient(cfg.llm)
        self.semaphore = asyncio.Semaphore(max(1, int(max_concurrent)))
        self.timeout_sec = float(timeout_sec)
        self.max_tokens = int(max_tokens)
        self.max_labels_per_batch = max(5, int(max_labels_per_batch))
        self.max_preds_per_call = max(20, int(max_preds_per_call))

    async def _call_chat(self, user_prompt: str) -> str:
        payload: Dict[str, Any] = {
            "model": self.qwen.model,
            "temperature": 0.0,
            "max_tokens": self.max_tokens,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        }
        if self.qwen.send_thinking_flag and not bool(self.qwen.cfg.get("enable_thinking", False)):
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        if self.qwen.stream:
            payload["stream"] = True

        async with self.semaphore:
            async with httpx.AsyncClient(
                timeout=self.timeout_sec,
                verify=self.qwen.verify_ssl,
                follow_redirects=True,
            ) as client:
                resp = await client.post(self.qwen.chat_url, headers=self.qwen._headers(), json=payload)
                if resp.status_code == 400 and "chat_template_kwargs" in payload:
                    payload.pop("chat_template_kwargs", None)
                    resp = await client.post(self.qwen.chat_url, headers=self.qwen._headers(), json=payload)
                resp.raise_for_status()
                return _extract_content_from_chat_response(
                    resp.text,
                    resp.headers.get("content-type", ""),
                )

    async def judge_file(
        self,
        file_name: str,
        unresolved_labels: List[Dict[str, Any]],
        file_predictions: List[Dict[str, Any]],
    ) -> List[LLMJudgeDecision]:
        """Judge all unresolved labels for a single file (batching if a file is very large)."""
        if not unresolved_labels or not file_predictions:
            return []

        trimmed_preds = file_predictions[: self.max_preds_per_call]
        valid_pred_ids = {int(p["p"]) for p in trimmed_preds}
        all_decisions: List[LLMJudgeDecision] = []

        for start in range(0, len(unresolved_labels), self.max_labels_per_batch):
            batch = unresolved_labels[start : start + self.max_labels_per_batch]
            valid_label_ids = {int(lb["l"]) for lb in batch}
            prompt = _build_file_user_prompt(file_name, batch, trimmed_preds)
            try:
                raw = await self._call_chat(prompt)
                batch_decisions = parse_llm_judge_response(raw, valid_label_ids, valid_pred_ids)
                all_decisions.extend(batch_decisions)
            except Exception as exc:
                logger.warning("LLM judge failed for %s (batch %d): %s", file_name, start, exc)
        return all_decisions


async def run_llm_judging_by_file(
    file_jobs: Sequence[tuple[str, List[Dict[str, Any]], List[Dict[str, Any]]]],
    judge_fn: LLMFileJudgeFn,
) -> Dict[int, LLMJudgeDecision]:
    """Run file-by-file LLM judging concurrently and return `{label_index: decision}`."""
    if not file_jobs:
        return {}
    results = await asyncio.gather(
        *(judge_fn(fname, labels, preds) for fname, labels, preds in file_jobs),
        return_exceptions=True,
    )
    merged: Dict[int, LLMJudgeDecision] = {}
    for (fname, _, _), res in zip(file_jobs, results):
        if isinstance(res, Exception):
            logger.warning("LLM judge job failed for %s: %s", fname, res)
            continue
        for dec in res:
            merged[dec.label_index] = dec
    return merged
