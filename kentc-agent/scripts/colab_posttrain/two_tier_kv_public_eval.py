#!/usr/bin/env python3
"""Run 2-Public: Evaluate Pool-8x Two-Tier KV + Loop-2 Diff-Halo on 4 Public Benchmarks.

Evaluates a curated `.jsonl.gz` pack from `prepare_public_eval.py`:
  1. LongBench / HotpotQA       (Multi-hop Wikipedia QA -> Official Token F1)
  2. LongBench / MultiFieldQA   (Real-world multi-domain QA -> Official Token F1)
  3. BABILong-4K / QA2          (NeurIPS 2024 multi-fact novel reasoning -> Official EM)
  4. LongBench / RepoBench-P    (Cross-file repository code completion -> Official EditSim)

Apples-to-apples 5-way comparison on every real public task:
  - full_fp16             (1.00x Oracle ceiling)
  - pool8_tier1           (~7.0x single-pass compressed baseline)
  - pool8_random_k        (~4.8x matched-budget random control)
  - pool8_loop2_vanilla   (~4.8x unsupervised Loop-1 last_q routing)
  - pool8_loop2_diff_halo (~4.8x Differential Attention + Boundary Halo, exact same budget)
"""

from __future__ import annotations

import argparse
import difflib
import gc
import gzip
import json
import math
import os
import random
import re
import string
import time
from collections import Counter
from pathlib import Path
from typing import Any

import torch

import two_tier_kv_eval as core


# ---------------------------------------------------------------------------
# 1. Official Public Benchmark Metrics (LongBench QA F1, BABILong EM, Code Sim)
# ---------------------------------------------------------------------------

def _normalize_qa(text: str) -> str:
    s = text.lower()
    s = "".join(ch for ch in s if ch not in set(string.punctuation))
    s = re.sub(r"\b(a|an|the)\b", " ", s)
    return " ".join(s.split())


def qa_f1_score(pred: str, answers: list[str]) -> float:
    """Official LongBench / SQuAD normalized token F1 (max over reference answers)."""
    first_line = pred.strip().splitlines()[0] if pred.strip() else ""
    p_toks = _normalize_qa(first_line).split()
    if not p_toks or not answers:
        return 0.0
    best = 0.0
    for ans in answers:
        g_toks = _normalize_qa(ans).split()
        if not g_toks:
            continue
        common = sum((Counter(p_toks) & Counter(g_toks)).values())
        if common == 0:
            continue
        prec = common / len(p_toks)
        rec = common / len(g_toks)
        best = max(best, 2.0 * prec * rec / (prec + rec))
    return best


def babilong_em_score(pred: str, answers: list[str]) -> float:
    """Official BABILong exact location match (case/punctuation-insensitive word match)."""
    p_norm = _normalize_qa(pred.strip().splitlines()[0] if pred.strip() else "")
    if not p_norm or not answers:
        return 0.0
    for ans in answers:
        g_norm = _normalize_qa(ans)
        if not g_norm:
            continue
        if p_norm == g_norm or re.search(rf"\b{re.escape(g_norm)}\b", p_norm):
            return 1.0
    return 0.0


def code_sim_score(pred: str, answers: list[str]) -> float:
    """Official LongBench RepoBench-P code edit similarity on first non-comment code line."""
    lines = [ln.strip() for ln in pred.splitlines() if ln.strip()]
    clean_line = ""
    for ln in lines:
        if ln.startswith("```") or ln.startswith("#") or ln.startswith("//"):
            continue
        clean_line = ln
        break
    if not clean_line and lines:
        clean_line = lines[0]
    if not clean_line or not answers:
        return 0.0
    return max(difflib.SequenceMatcher(None, clean_line, ans.strip()).ratio() for ans in answers)


def score_task(metric_type: str, pred: str, answers: list[str]) -> float:
    if metric_type == "qa_f1":
        return qa_f1_score(pred, answers)
    if metric_type == "em":
        return babilong_em_score(pred, answers)
    if metric_type == "code_sim":
        return code_sim_score(pred, answers)
    raise ValueError(f"Unknown metric_type: {metric_type}")


def load_tasks(path: Path) -> list[dict[str, Any]]:
    opener = gzip.open if path.suffix == ".gz" else open
    tasks = []
    with opener(path, "rt", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                tasks.append(json.loads(line))
    return tasks


# ---------------------------------------------------------------------------
# 2. CPU Unit Test
# ---------------------------------------------------------------------------

def run_unit_test() -> None:
    assert abs(qa_f1_score("The Eiffel Tower", ["Eiffel Tower"]) - 1.0) < 1e-6
    assert qa_f1_score("Paris, France", ["Paris"]) > 0.6
    assert babilong_em_score("kitchen.", ["kitchen"]) == 1.0
    assert babilong_em_score("bedroom", ["kitchen"]) == 0.0
    assert code_sim_score("```python\nreturn self.client.fetch(url)\n```", ["return self.client.fetch(url)"]) == 1.0
    assert code_sim_score("return self.client.get(url)", ["return self.client.fetch(url)"]) > 0.8
    print("PUBLIC_EVAL_UNIT_TEST_PASSED")


# ---------------------------------------------------------------------------
# 3. Main Evaluation Runner
# ---------------------------------------------------------------------------

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Evaluate Pool-8x Two-Tier KV + Loop-2 on 4 Public Benchmarks")
    p.add_argument("--unit-test", action="store_true")
    p.add_argument("--eval-file", default="/content/public_longctx_eval_48.jsonl.gz")
    p.add_argument("--model-id", default="unsloth/Qwen3-4B-unsloth-bnb-4bit")
    p.add_argument("--max-ctx-tokens", type=int, default=5600, help="Safe token ceiling for T4 14.6 GB VRAM.")
    p.add_argument("--prefill-chunk-size", type=int, default=1024)
    p.add_argument("--sink-tokens", type=int, default=32)
    p.add_argument("--local-tokens", type=int, default=32)
    p.add_argument("--block-size", type=int, default=32)
    p.add_argument("--pool-stride", type=int, default=8)
    p.add_argument(
        "--exact-ratio",
        type=float,
        default=0.08,
        help="Fraction of body blocks restored to exact FP16 in Loop 2 (min 8 blocks -> ~4.8-5.0x Active KV).",
    )
    p.add_argument("--top-heads", type=int, default=4)
    p.add_argument("--seed", type=int, default=3407)
    p.add_argument("--output-json", default="/content/outputs/run2_public_benchmarks.json")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    if args.unit_test:
        run_unit_test()
        return

    os.environ.setdefault("HF_XET_HIGH_PERFORMANCE", "1")
    from transformers import AutoModelForCausalLM, AutoTokenizer

    tasks = load_tasks(Path(args.eval_file))
    print(f"[pub-eval] Loaded {len(tasks)} public tasks from {args.eval_file}", flush=True)

    t0 = time.perf_counter()
    tokenizer = AutoTokenizer.from_pretrained(args.model_id)
    model = AutoModelForCausalLM.from_pretrained(
        args.model_id,
        device_map="auto",
        dtype=torch.float16,
        attn_implementation="sdpa",
    )
    model.eval()
    device = next(model.parameters()).device
    print(f"[pub-eval] Loaded {args.model_id} in {time.perf_counter() - t0:.1f}s on {device}", flush=True)

    methods = [
        "full_fp16",
        "pool8_tier1",
        "pool8_random_k",
        "pool8_loop2_vanilla",
        "pool8_loop2_diff_halo",
    ]
    ctrl_rng = random.Random(args.seed + 777)
    records: list[dict[str, Any]] = []

    for idx, task in enumerate(tasks):
        suite = task["suite"]
        metric_type = task["metric_type"]
        answers = task["answers"]
        max_new = int(task.get("max_new_tokens", 32))

        ctx_prompt = (
            f"<|im_start|>system\n{task['system_prompt']}<|im_end|>\n"
            f"<|im_start|>user\n{task['context']}\n\n"
        )
        qry_prompt = (
            f"{task['question']}<|im_end|>\n"
            f"<|im_start|>assistant\n<think>\n\n</think>\n\n"
        )

        ctx_ids = tokenizer.encode(ctx_prompt, add_special_tokens=False)
        if len(ctx_ids) > args.max_ctx_tokens:
            # Middle-preserving head+tail truncation standard in LongBench when over budget
            half = args.max_ctx_tokens // 2
            ctx_ids = ctx_ids[:half] + ctx_ids[-(args.max_ctx_tokens - half) :]

        qry_ids = tokenizer.encode(qry_prompt, add_special_tokens=False)
        ans_ids = tokenizer.encode(answers[0], add_special_tokens=False) if answers else []
        if len(ans_ids) > 48:
            ans_ids = ans_ids[:48]

        n_ctx = len(ctx_ids)
        layout = core.compute_layout(n_ctx, args.sink_tokens, args.local_tokens, args.block_size)
        top_k = min(layout.num_blocks, max(8, int(round(layout.num_blocks * args.exact_ratio))))

        ctx_t = torch.tensor([ctx_ids], device=device, dtype=torch.long)
        qry_t = torch.tensor([qry_ids], device=device, dtype=torch.long)
        ans_t = torch.tensor([ans_ids], device=device, dtype=torch.long) if ans_ids else torch.empty((1, 0), device=device, dtype=torch.long)

        # 1. Chunked SDPA prefill
        full_kv = core.chunked_prefill_kv(model, ctx_t, chunk_size=args.prefill_chunk_size)
        pool_t1, slot_ranges = core.build_pool_tier1_kv(full_kv, layout, stride=args.pool_stride)
        rand_blocks = set(ctrl_rng.sample(range(layout.num_blocks), k=top_k))

        # 2. Full FP16 ceiling
        r_full = core.run_query_and_decode(model, tokenizer, full_kv, qry_t, ans_t, n_ctx, max_new, need_attentions=False)

        # 3. Pool-8x Tier-1 (Loop 1 -> captures attention for both Vanilla and Diff-Halo)
        r_t1 = core.run_query_and_decode(model, tokenizer, pool_t1, qry_t, ans_t, n_ctx, max_new, need_attentions=True)
        sc_van = core.score_blocks_from_attentions(r_t1["attentions"], slot_ranges, top_heads=args.top_heads, differential=False)
        topk_van = core.select_topk_blocks(sc_van, top_k, halo_expand=False)
        sc_dh = core.score_blocks_from_attentions(r_t1["attentions"], slot_ranges, top_heads=args.top_heads, differential=True)
        topk_dh = core.select_topk_blocks(sc_dh, top_k, halo_expand=True)
        del r_t1["attentions"]

        # 4. Matched-budget Random Top-k
        kv_rand = core.build_pool_loop2_kv(full_kv, pool_t1, layout, slot_ranges, rand_blocks)
        r_rand = core.run_query_and_decode(model, tokenizer, kv_rand, qry_t, ans_t, n_ctx, max_new, need_attentions=False)
        del kv_rand

        # 5. Loop-2 Vanilla Top-k
        kv_van = core.build_pool_loop2_kv(full_kv, pool_t1, layout, slot_ranges, set(topk_van))
        r_van = core.run_query_and_decode(model, tokenizer, kv_van, qry_t, ans_t, n_ctx, max_new, need_attentions=False)
        del kv_van

        # 6. Loop-2 Diff-Halo Top-k
        kv_dh = core.build_pool_loop2_kv(full_kv, pool_t1, layout, slot_ranges, set(topk_dh))
        r_dh = core.run_query_and_decode(model, tokenizer, kv_dh, qry_t, ans_t, n_ctx, max_new, need_attentions=False)
        del kv_dh

        res_map = {
            "full_fp16": r_full,
            "pool8_tier1": r_t1,
            "pool8_random_k": r_rand,
            "pool8_loop2_vanilla": r_van,
            "pool8_loop2_diff_halo": r_dh,
        }

        rec: dict[str, Any] = {
            "task_id": task["task_id"],
            "suite": suite,
            "metric_type": metric_type,
            "n_ctx": n_ctx,
            "num_blocks": layout.num_blocks,
            "top_k": top_k,
            "answers": answers,
            "methods": {},
        }
        for m in methods:
            r = res_map[m]
            sc = score_task(metric_type, r["pred_text"], answers)
            comp = 1.0 if m == "full_fp16" else core.compute_active_kv_compression_pool(n_ctx, r["cache_len"])
            rec["methods"][m] = {
                "pred": r["pred_text"],
                "score": round(100.0 * sc, 2),
                "nll": round(r["answer_nll"], 4) if not math.isnan(r["answer_nll"]) else None,
                "comp_x": round(comp, 3),
                "latency_ms": round(r["latency_ms"], 1),
            }
        records.append(rec)

        print(
            f"[pub-eval] {idx+1:02d}/{len(tasks)} {task['task_id']:18s} ctx={n_ctx:4d} k={top_k:2d} | "
            f"Full={rec['methods']['full_fp16']['score']:5.1f} "
            f"T1={rec['methods']['pool8_tier1']['score']:5.1f} "
            f"Rand={rec['methods']['pool8_random_k']['score']:5.1f} "
            f"Van={rec['methods']['pool8_loop2_vanilla']['score']:5.1f} "
            f"DiffHalo={rec['methods']['pool8_loop2_diff_halo']['score']:5.1f} "
            f"(KV={rec['methods']['pool8_loop2_diff_halo']['comp_x']:.2f}x)",
            flush=True,
        )

        del full_kv, pool_t1
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()

    # Aggregate overall & per-suite metrics
    suites = sorted({r["suite"] for r in records})

    def _agg(sub: list[dict[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {
            "count": len(sub),
            "avg_ctx_tokens": round(sum(r["n_ctx"] for r in sub) / max(1, len(sub)), 1),
            "methods": {},
        }
        for m in methods:
            sc_vals = [r["methods"][m]["score"] for r in sub]
            nll_vals = [r["methods"][m]["nll"] for r in sub if r["methods"][m]["nll"] is not None]
            comp_vals = [r["methods"][m]["comp_x"] for r in sub]
            lat_vals = [r["methods"][m]["latency_ms"] for r in sub]
            avg_nll = sum(nll_vals) / max(1, len(nll_vals))
            out["methods"][m] = {
                "score": round(sum(sc_vals) / max(1, len(sc_vals)), 2),
                "answer_nll": round(avg_nll, 4),
                "answer_ppl": round(math.exp(min(20.0, avg_nll)), 3),
                "active_kv_compression_x": round(sum(comp_vals) / max(1, len(comp_vals)), 2),
                "avg_decode_latency_ms": round(sum(lat_vals) / max(1, len(lat_vals)), 1),
            }
        return out

    summary = {
        "config": vars(args),
        "gpu": torch.cuda.get_device_name(0) if torch.cuda.is_available() else "cpu",
        "peak_vram_gb": round(torch.cuda.max_memory_allocated() / 1e9, 2) if torch.cuda.is_available() else 0.0,
        "overall": _agg(records),
        "by_suite": {st: _agg([r for r in records if r["suite"] == st]) for st in suites},
        "tasks": records,
    }

    print("\n================ PUBLIC 4-BENCHMARK SUMMARY ================", flush=True)
    print(f"Peak VRAM={summary['peak_vram_gb']} GB | Avg ctx={summary['overall']['avg_ctx_tokens']} tok", flush=True)
    for st in suites:
        sdata = summary["by_suite"][st]
        mm = sdata["methods"]
        print(
            f"  {st:22s} (ctx={sdata['avg_ctx_tokens']:6.1f}) | "
            f"Full={mm['full_fp16']['score']:5.1f} | "
            f"T1={mm['pool8_tier1']['score']:5.1f} | "
            f"Rand={mm['pool8_random_k']['score']:5.1f} | "
            f"Van={mm['pool8_loop2_vanilla']['score']:5.1f} | "
            f"DiffHalo={mm['pool8_loop2_diff_halo']['score']:5.1f} "
            f"(KV={mm['pool8_loop2_diff_halo']['active_kv_compression_x']:.2f}x)",
            flush=True,
        )
    om = summary["overall"]["methods"]
    print(
        f"  {'OVERALL MACRO AVG':22s} (n={len(records):2d})       | "
        f"Full={om['full_fp16']['score']:5.1f} | "
        f"T1={om['pool8_tier1']['score']:5.1f} | "
        f"Rand={om['pool8_random_k']['score']:5.1f} | "
        f"Van={om['pool8_loop2_vanilla']['score']:5.1f} | "
        f"DiffHalo={om['pool8_loop2_diff_halo']['score']:5.1f} "
        f"(KV={om['pool8_loop2_diff_halo']['active_kv_compression_x']:.2f}x)",
        flush=True,
    )

    out_path = Path(args.output_json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[pub-eval] Saved results -> {out_path}", flush=True)


if __name__ == "__main__":
    main()
