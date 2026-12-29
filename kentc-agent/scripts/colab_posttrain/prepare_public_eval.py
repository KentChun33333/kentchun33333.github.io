#!/usr/bin/env python3
"""Curate a unified 4-suite public long-context evaluation pack locally (0 GPU CU).

Downloads official public long-context benchmarks from Hugging Face Hub:
  1. LongBench / HotpotQA       (multi-hop Wikipedia QA, Token F1)
  2. LongBench / MultiFieldQA   (real-world multi-domain document QA, Token F1)
  3. BABILong-4K / QA2          (NeurIPS 2024 two-supporting-facts reasoning in novels, EM)
  4. LongBench / RepoBench-P    (multi-file code completion, Code Edit Similarity)

Filters to genuine long-context items fitting comfortably on 14.6 GB T4 (~2K-5.5K tokens)
and writes a compact `.jsonl.gz` ready for `two_tier_kv_public_eval.py`.
"""

from __future__ import annotations

import argparse
import gzip
import json
import random
import urllib.request
from pathlib import Path
from typing import Any


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Prepare 4-suite public long-context evaluation pack.")
    p.add_argument("--per-suite", type=int, default=12, help="Number of tasks sampled per suite.")
    p.add_argument("--min-chars", type=int, default=6000, help="Minimum context char length.")
    p.add_argument("--max-chars", type=int, default=22000, help="Maximum context char length (fits T4 cleanly).")
    p.add_argument("--seed", type=int, default=3407)
    p.add_argument(
        "--output",
        default="artifacts/datasets/public_longctx_eval_48.jsonl.gz",
        help="Destination .jsonl.gz file.",
    )
    return p.parse_args(argv)


def _fetch_json(url: str) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "kc2-lab/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def load_longbench_subset(subset: str) -> list[dict[str, Any]]:
    from datasets import load_dataset

    ds = load_dataset("Xnhyacinth/LongBench", subset, split="test")
    return [dict(row) for row in ds]


def load_babilong_qa2_4k() -> list[dict[str, Any]]:
    # Try direct parquet/json via HF Hub resolve URL
    url = "https://huggingface.co/datasets/RMT-team/babilong/resolve/main/data/qa2/4k.json"
    raw = _fetch_json(url)
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        # Some BABILong files store {"input": [...], "question": [...], "target": [...]}
        keys = list(raw.keys())
        if keys and isinstance(raw[keys[0]], list):
            n = len(raw[keys[0]])
            return [{k: raw[k][i] for k in keys} for i in range(n)]
    raise ValueError(f"Unexpected BABILong JSON structure: {type(raw)!r}")


def sample_filtered(
    rows: list[dict[str, Any]],
    ctx_key: str,
    per_suite: int,
    min_chars: int,
    max_chars: int,
    rng: random.Random,
) -> list[dict[str, Any]]:
    kept = []
    for r in rows:
        ctx = str(r.get(ctx_key, "")).strip()
        if min_chars <= len(ctx) <= max_chars:
            kept.append(r)
    if len(kept) < per_suite:
        # Fallback: relax min_chars slightly if needed while strictly respecting max_chars
        kept = [r for r in rows if 2000 <= len(str(r.get(ctx_key, "")).strip()) <= max_chars]
    rng.shuffle(kept)
    return kept[:per_suite]


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    rng = random.Random(args.seed)
    records: list[dict[str, Any]] = []
    stats: dict[str, Any] = {"per_suite": args.per_suite, "suites": {}}

    # 1. LongBench HotpotQA (Multi-Hop Wikipedia QA)
    print("[prep] Loading LongBench/hotpotqa ...", flush=True)
    hp_rows = load_longbench_subset("hotpotqa")
    hp_sel = sample_filtered(hp_rows, "context", args.per_suite, args.min_chars, args.max_chars, rng)
    for idx, r in enumerate(hp_sel):
        ans = r.get("answers", [])
        if isinstance(ans, str):
            ans = [ans]
        q_raw = str(r.get("question", r.get("input", ""))).strip()
        q_text = q_raw if q_raw.lower().startswith("question:") else f"Question: {q_raw}"
        records.append(
            {
                "task_id": f"hotpotqa_{idx:02d}",
                "suite": "longbench_hotpotqa",
                "metric_type": "qa_f1",
                "system_prompt": (
                    "Answer the question based on the given passages. "
                    "Only give the direct short answer and do not output any other words."
                ),
                "context": str(r["context"]).strip(),
                "question": f"{q_text}\nAnswer:",
                "answers": [str(a).strip() for a in ans if str(a).strip()],
                "max_new_tokens": 32,
            }
        )
    stats["suites"]["longbench_hotpotqa"] = {
        "raw": len(hp_rows),
        "kept": len(hp_sel),
        "avg_chars": round(sum(len(r["context"]) for r in hp_sel) / max(1, len(hp_sel)), 1),
    }

    # 2. LongBench MultiFieldQA-en (Real-World Multi-Domain Single-Doc QA)
    print("[prep] Loading LongBench/multifieldqa_en ...", flush=True)
    mf_rows = load_longbench_subset("multifieldqa_en")
    mf_sel = sample_filtered(mf_rows, "context", args.per_suite, args.min_chars, args.max_chars, rng)
    for idx, r in enumerate(mf_sel):
        ans = r.get("answers", [])
        if isinstance(ans, str):
            ans = [ans]
        q_raw = str(r.get("question", r.get("input", ""))).strip()
        q_text = q_raw if q_raw.lower().startswith("question:") else f"Question: {q_raw}"
        records.append(
            {
                "task_id": f"multifieldqa_{idx:02d}",
                "suite": "longbench_multifieldqa",
                "metric_type": "qa_f1",
                "system_prompt": (
                    "Read the following document and answer the question as concisely as possible "
                    "using ONLY the exact answer from the text."
                ),
                "context": str(r["context"]).strip(),
                "question": f"{q_text}\nAnswer:",
                "answers": [str(a).strip() for a in ans if str(a).strip()],
                "max_new_tokens": 36,
            }
        )
    stats["suites"]["longbench_multifieldqa"] = {
        "raw": len(mf_rows),
        "kept": len(mf_sel),
        "avg_chars": round(sum(len(r["context"]) for r in mf_sel) / max(1, len(mf_sel)), 1),
    }

    # 3. BABILong-4K QA2 (NeurIPS 2024 Two-Supporting-Facts Reasoning in Novels)
    print("[prep] Loading RMT-team/babilong (qa2/4k.json) ...", flush=True)
    bb_rows = load_babilong_qa2_4k()
    bb_sel = sample_filtered(bb_rows, "input", args.per_suite, 4000, args.max_chars, rng)
    for idx, r in enumerate(bb_sel):
        ans = str(r.get("target", "")).strip()
        records.append(
            {
                "task_id": f"babilong_qa2_{idx:02d}",
                "suite": "babilong_qa2_4k",
                "metric_type": "em",
                "system_prompt": (
                    "You are tracking objects and people across a long story. "
                    "Reply with ONLY the single location name (one or two words), no explanation."
                ),
                "context": str(r["input"]).strip(),
                "question": f"Question: {str(r['question']).strip()}\nAnswer (location only):",
                "answers": [ans],
                "max_new_tokens": 12,
            }
        )
    stats["suites"]["babilong_qa2_4k"] = {
        "raw": len(bb_rows),
        "kept": len(bb_sel),
        "avg_chars": round(sum(len(str(r["input"])) for r in bb_sel) / max(1, len(bb_sel)), 1),
    }

    # 4. LongBench RepoBench-P (Real Multi-File Cross-Repo Code Completion)
    print("[prep] Loading LongBench/repobench-p ...", flush=True)
    rb_rows = load_longbench_subset("repobench-p")
    rb_sel = sample_filtered(rb_rows, "context", args.per_suite, args.min_chars, args.max_chars, rng)
    for idx, r in enumerate(rb_sel):
        ans = r.get("answers", [])
        if isinstance(ans, str):
            ans = [ans]
        code_body = str(r.get("question", r.get("input", ""))).rstrip()
        code_lines = code_body.splitlines()
        # Keep cross-file context + earlier lines of target file in prefilled context;
        # keep only the final 12 lines as the active query so Loop-1 eager query remains lightweight.
        if len(code_lines) > 12:
            ctx_extra = "\n".join(code_lines[:-12])
            qry_tail = "\n".join(code_lines[-12:])
            full_ctx = f"{str(r['context']).strip()}\n\n// Current file prefix:\n{ctx_extra}"
        else:
            qry_tail = code_body
            full_ctx = str(r["context"]).strip()
        records.append(
            {
                "task_id": f"repobench_{idx:02d}",
                "suite": "longbench_repobench",
                "metric_type": "code_sim",
                "system_prompt": (
                    "You are a code completion engine. Given cross-file repository context, "
                    "complete ONLY the single next line of code without markdown fences or comments."
                ),
                "context": full_ctx,
                "question": f"Continue from the snippet below and output ONLY the single next line of code:\n{qry_tail}\nNext line:",
                "answers": [str(a).strip() for a in ans if str(a).strip()],
                "max_new_tokens": 36,
            }
        )
    stats["suites"]["longbench_repobench"] = {
        "raw": len(rb_rows),
        "kept": len(rb_sel),
        "avg_chars": round(sum(len(r["context"]) for r in rb_sel) / max(1, len(rb_sel)), 1),
    }

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(out_path, "wt", encoding="utf-8") as gz:
        for rec in records:
            gz.write(json.dumps(rec, ensure_ascii=False) + "\n")

    stats["total_tasks"] = len(records)
    stats["output_bytes"] = out_path.stat().st_size
    stats_path = out_path.with_suffix(".stats.json")
    stats_path.write_text(json.dumps(stats, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[prep] Wrote {len(records)} tasks ({out_path.stat().st_size / 1024:.1f} KB) -> {out_path}")
    print(json.dumps(stats, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
