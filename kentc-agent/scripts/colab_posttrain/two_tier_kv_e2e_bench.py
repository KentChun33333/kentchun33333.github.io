#!/usr/bin/env python3
"""Experiment 05 (M2): True End-to-End Latency + Quality Benchmark on Qwen3-4B.

Closes the end-to-end wall-clock loop without eager attention:
  - Loop 1 (Zero-Generation Lightweight Routing):
      Runs 100% under fast SDPA with early exit after layer `l_end` (skipping
      top layers & lm_head). A lightweight forward_pre_hook projects ONLY 2 query
      tokens (`first_q` and `last_q`) through `q_proj + q_norm + RoPE` and computes
      exact `Q_2 @ K_coarse.T` against the 1/8 compressed Tier-1 keys.
  - Splice:
      Builds the spliced DynamicCache (Top-k exact FP16 blocks + 92% Pool-8x).
  - Loop 2 (Fast Sparse Decode):
      Runs query + autoregressive greedy generation on the ~4.7x smaller KV cache.

Reports exact `torch.cuda.synchronize()` wall-clock breakdowns:
    t_e2e_total = t_loop1_route + t_splice + t_loop2_decode
directly against `Full FP16` (`t_full_total`) across:
  (A) All 48 real public tasks (LongBench HotpotQA / MultiFieldQA / RepoBench-P + BABILong-4K)
  (B) Controlled output-length scaling curve (16, 32, 64, 128 generated tokens at ~5K context).
"""

from __future__ import annotations

import argparse
import gc
import json
import math
import os
import time
from pathlib import Path
from typing import Any

import torch
import torch.nn.functional as F

import two_tier_kv_eval as core
import two_tier_kv_public_eval as pub


# ---------------------------------------------------------------------------
# 1. Exact 2-Token Lightweight Q*K_coarse Hook (100% SDPA, Early Exit)
# ---------------------------------------------------------------------------

class _EarlyExitRouteDone(Exception):
    """Control-flow sentinel to stop Loop-1 forward immediately after layer `l_end - 1`."""


def _rotate_half(x: torch.Tensor) -> torch.Tensor:
    x1 = x[..., : x.shape[-1] // 2]
    x2 = x[..., x.shape[-1] // 2 :]
    return torch.cat((-x2, x1), dim=-1)


def _apply_rope_q(q: torch.Tensor, cos: torch.Tensor, sin: torch.Tensor) -> torch.Tensor:
    # q: [B, H_q, T, D], cos/sin: [B, T, D] -> unsqueeze head dim
    cos_u = cos.unsqueeze(1)
    sin_u = sin.unsqueeze(1)
    return (q * cos_u) + (_rotate_half(q) * sin_u)


def _compute_2tok_block_mass(
    q_2: torch.Tensor,         # [1, H_q, 2, D] (already normed & RoPE'd)
    k_coarse: torch.Tensor,    # [1, H_kv, L_t1, D]
    scaling: float,
    block_slot_ranges: list[tuple[int, int]],
    top_heads: int = 4,
) -> tuple[torch.Tensor, torch.Tensor]:
    """Compute exact 2-token (first_q, last_q) softmax attention block scores against K_coarse.

    Returns `(vanilla_scores, diff_scores)` of shape `[num_blocks]` on CPU float32.
    """
    _, h_q, _, d = q_2.shape
    _, h_kv, l_t1, _ = k_coarse.shape
    g = h_q // h_kv

    # Group-broadcast matmul without expanding K_coarse in memory:
    # q_g: [H_kv, g, 2, D], k_g: [H_kv, 1, D, L_t1] -> logits: [H_kv, g, 2, L_t1]
    q_g = q_2[0].float().view(h_kv, g, 2, d)
    k_g = k_coarse[0].float().unsqueeze(1).transpose(-1, -2)
    logits = torch.matmul(q_g, k_g) * scaling
    probs = torch.softmax(logits, dim=-1).view(h_q, 2, l_t1)

    att_first = probs[:, 0, :]
    att_last = probs[:, 1, :]
    att_diff = F.relu(att_last - att_first)

    num_blocks = len(block_slot_ranges)
    bm_last = torch.empty((h_q, num_blocks), dtype=torch.float32, device=probs.device)
    bm_diff = torch.empty((h_q, num_blocks), dtype=torch.float32, device=probs.device)
    for b_idx, (st, ed) in enumerate(block_slot_ranges):
        bm_last[:, b_idx] = att_last[:, st:ed].sum(dim=-1)
        bm_diff[:, b_idx] = att_diff[:, st:ed].sum(dim=-1)

    kh = min(top_heads, h_q)
    sc_last = torch.topk(bm_last, k=kh, dim=0).values.mean(dim=0).cpu()
    sc_diff = torch.topk(bm_diff, k=kh, dim=0).values.mean(dim=0).cpu()
    return sc_last, sc_diff


def select_adaptive_blocks(
    scores_last: list[float],
    scores_diff: list[float],
    top_k: int,
    concentration_threshold: float = 0.28,
) -> tuple[list[int], str, float]:
    """Entropy/concentration-adaptive router:
    - If Diff-Attn salience is sharply concentrated in the top 3 blocks (code/needle/Lean 4),
      use Diff-Halo (`radius=1`, contiguous `{b, b+1, b-1}`).
    - If salience is dispersed across many passages (multi-hop QA), use Vanilla wide anchors
      (`radius=0`) so every slot covers a distinct evidence hop.
    """
    t = torch.tensor(scores_diff, dtype=torch.float32).clamp(min=0.0)
    total = float(t.sum().item())
    if total <= 1e-8:
        return core.select_topk_blocks(scores_last, top_k, halo_expand=False), "vanilla", 0.0
    top3_mass = float(torch.topk(t, k=min(3, len(scores_diff))).values.sum().item()) / total
    if top3_mass >= concentration_threshold:
        return core.select_topk_blocks(scores_diff, top_k, halo_expand=True), "diff_halo", top3_mass
    return core.select_topk_blocks(scores_last, top_k, halo_expand=False), "vanilla", top3_mass


@torch.no_grad()
def run_lightweight_loop1_route(
    model: Any,
    pool_t1_kv: list[tuple[torch.Tensor, torch.Tensor]],
    slot_ranges: list[tuple[int, int]],
    query_ids: torch.Tensor,
    n_ctx_orig: int,
    top_heads: int = 4,
    layer_start_frac: float = 0.33,
    layer_end_frac: float = 0.85,
) -> tuple[list[float], list[float], float]:
    """Zero-generation, 100%-SDPA Loop-1 router with early exit after `l_end - 1`.

    Returns `(scores_last, scores_diff, route_ms)`.
    """
    device = query_ids.device
    q_len = query_ids.shape[1]
    cache_len = pool_t1_kv[0][0].shape[-2]
    layers = model.model.layers
    num_layers = len(layers)
    l_start = max(0, int(round(num_layers * layer_start_frac)))
    l_end = min(num_layers, max(l_start + 1, int(round(num_layers * layer_end_frac))))
    num_blocks = len(slot_ranges)

    scores_last = torch.zeros(num_blocks, dtype=torch.float32)
    scores_diff = torch.zeros(num_blocks, dtype=torch.float32)

    handles = []

    def _make_pre_hook(layer_idx: int):
        k_coarse = pool_t1_kv[layer_idx][0]

        def _pre_hook(module: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
            hidden_states = kwargs.get("hidden_states", args[0] if args else None)
            pos_emb = kwargs.get("position_embeddings", None)
            if hidden_states is None or pos_emb is None:
                return
            cos, sin = pos_emb
            # Slice ONLY 2 query tokens: token 0 (query-independent sink baseline) & token -1 (answer query)
            if hidden_states.shape[1] >= 2:
                idx2 = [0, hidden_states.shape[1] - 1]
                h2 = hidden_states[:, idx2, :]
                cos2 = cos[:, idx2, :]
                sin2 = sin[:, idx2, :]
            else:
                h2 = hidden_states.expand(-1, 2, -1)
                cos2 = cos.expand(-1, 2, -1)
                sin2 = sin.expand(-1, 2, -1)

            q_raw = module.q_proj(h2)
            head_dim = getattr(module, "head_dim", k_coarse.shape[-1])
            num_q_heads = q_raw.shape[-1] // head_dim
            q_2 = q_raw.view(1, 2, num_q_heads, head_dim)
            if hasattr(module, "q_norm") and module.q_norm is not None:
                q_2 = module.q_norm(q_2)
            q_2 = q_2.transpose(1, 2)  # [1, H_q, 2, head_dim]
            q_2 = _apply_rope_q(q_2, cos2, sin2)

            scaling = float(getattr(module, "scaling", head_dim ** -0.5))
            sc_l, sc_d = _compute_2tok_block_mass(q_2, k_coarse, scaling, slot_ranges, top_heads=top_heads)
            scores_last.add_(sc_l)
            scores_diff.add_(sc_d)

        return _pre_hook

    def _early_exit_post_hook(module: Any, args: tuple[Any, ...], output: Any) -> None:
        raise _EarlyExitRouteDone()

    # Sync before starting the Loop-1 wall-clock timer
    core.set_attn_impl(model, "sdpa")
    if torch.cuda.is_available():
        torch.cuda.synchronize()
    t0 = time.perf_counter()

    # Build lightweight read-only cache view for Loop 1 (no extra clone needed since use_cache=False!)
    # Wait: transformers DynamicCache.update() appends new query K/V in-place, so clone ONLY layers 0..l_end-1!
    from transformers.cache_utils import DynamicCache

    route_cache = DynamicCache()
    for li in range(l_end):
        k_t1, v_t1 = pool_t1_kv[li]
        route_cache.update(k_t1.clone(), v_t1.clone(), li)

    for li in range(l_start, l_end):
        handles.append(layers[li].self_attn.register_forward_pre_hook(_make_pre_hook(li), with_kwargs=True))
    if l_end < num_layers:
        handles.append(layers[l_end - 1].register_forward_hook(_early_exit_post_hook))

    q_pos = torch.arange(n_ctx_orig, n_ctx_orig + q_len, device=device, dtype=torch.long).unsqueeze(0)
    q_cpos = torch.arange(cache_len, cache_len + q_len, device=device, dtype=torch.long)

    try:
        model.model(
            input_ids=query_ids,
            past_key_values=route_cache,
            position_ids=q_pos,
            cache_position=q_cpos,
            use_cache=True,
            output_attentions=False,
        )
    except _EarlyExitRouteDone:
        pass
    finally:
        for h in handles:
            h.remove()

    if torch.cuda.is_available():
        torch.cuda.synchronize()
    route_ms = (time.perf_counter() - t0) * 1000.0
    return scores_last.tolist(), scores_diff.tolist(), route_ms


@torch.no_grad()
def timed_decode_only(
    model: Any,
    tokenizer: Any,
    kv_pairs: list[tuple[torch.Tensor, torch.Tensor]],
    query_ids: torch.Tensor,
    n_ctx_orig: int,
    max_new_tokens: int,
    force_exact_len: bool = False,
) -> tuple[str, int, float]:
    """Production-clean query prefill + greedy decode (NO teacher-forcing NLL overhead inside timer!).

    Returns `(pred_text, num_generated_tokens, latency_ms)`.
    """
    device = query_ids.device
    q_len = query_ids.shape[1]
    cache_len = kv_pairs[0][0].shape[-2]
    core.set_attn_impl(model, "sdpa")

    if torch.cuda.is_available():
        torch.cuda.synchronize()
    t0 = time.perf_counter()

    cache = core.build_dynamic_cache(kv_pairs)
    q_pos = torch.arange(n_ctx_orig, n_ctx_orig + q_len, device=device, dtype=torch.long).unsqueeze(0)
    q_cpos = torch.arange(cache_len, cache_len + q_len, device=device, dtype=torch.long)

    out = model(
        input_ids=query_ids,
        past_key_values=cache,
        position_ids=q_pos,
        cache_position=q_cpos,
        use_cache=True,
        output_attentions=False,
    )

    gen_tokens: list[int] = []
    next_tok = torch.argmax(out.logits[:, -1, :], dim=-1, keepdim=True)
    cur_cache = out.past_key_values

    eos_ids = set()
    if not force_exact_len:
        eos_ids.add(tokenizer.eos_token_id)
        im_end = tokenizer.convert_tokens_to_ids("<|im_end|>")
        if isinstance(im_end, int) and im_end >= 0:
            eos_ids.add(im_end)

    cur_cache_len = cache_len + q_len
    for step in range(max_new_tokens):
        tok_id = int(next_tok.item())
        if tok_id in eos_ids:
            break
        gen_tokens.append(tok_id)
        step_pos = torch.tensor([[n_ctx_orig + q_len + step]], device=device, dtype=torch.long)
        step_cpos = torch.tensor([cur_cache_len], device=device, dtype=torch.long)
        step_out = model(
            input_ids=next_tok,
            past_key_values=cur_cache,
            position_ids=step_pos,
            cache_position=step_cpos,
            use_cache=True,
            output_attentions=False,
        )
        cur_cache = step_out.past_key_values
        cur_cache_len += 1
        next_tok = torch.argmax(step_out.logits[:, -1, :], dim=-1, keepdim=True)

    if torch.cuda.is_available():
        torch.cuda.synchronize()
    latency_ms = (time.perf_counter() - t0) * 1000.0
    pred_text = tokenizer.decode(gen_tokens, skip_special_tokens=True).strip()
    return pred_text, len(gen_tokens), latency_ms


# ---------------------------------------------------------------------------
# 2. Local CPU Unit Test (Verifies Exact Math Equivalence vs Full Eager!)
# ---------------------------------------------------------------------------

def run_unit_test() -> None:
    torch.manual_seed(42)
    h_q, h_kv, l_t1, d = 16, 4, 128, 64
    q_2 = torch.randn(1, h_q, 2, d, dtype=torch.float16)
    k_c = torch.randn(1, h_kv, l_t1, d, dtype=torch.float16)
    scaling = d ** -0.5
    slot_ranges = [(i * 4, (i + 1) * 4) for i in range(l_t1 // 4)]

    # Reference full expanded eager matmul
    k_rep = k_c.repeat_interleave(h_q // h_kv, dim=1).float()
    logits_ref = torch.matmul(q_2.float(), k_rep.transpose(-1, -2)) * scaling
    probs_ref = torch.softmax(logits_ref, dim=-1)  # [1, H_q, 2, l_t1]
    ref_last = core.score_blocks_from_attentions((probs_ref[:, :, 1:2, :],), slot_ranges, top_heads=4, layer_start_frac=0.0, layer_end_frac=1.0, differential=False)
    # Note: score_blocks_from_attentions with differential=False uses last + 0.2*mean -> for 1-token seq that's 1.2 * last
    ref_diff = core.score_blocks_from_attentions((probs_ref,), slot_ranges, top_heads=4, layer_start_frac=0.0, layer_end_frac=1.0, differential=True)

    sc_last, sc_diff = _compute_2tok_block_mass(q_2, k_c, scaling, slot_ranges, top_heads=4)
    max_err_diff = max(abs(a - b) for a, b in zip(sc_diff.tolist(), ref_diff))
    max_err_last = max(abs(1.2 * a - b) for a, b in zip(sc_last.tolist(), ref_last))
    assert max_err_diff < 1e-5, f"Diff-Attn mismatch: {max_err_diff}"
    assert max_err_last < 1e-5, f"Last-Attn mismatch: {max_err_last}"

    # Verify adaptive router picks diff_halo on sharp spike and vanilla on flat multi-hop
    sharp = [0.01] * 32
    sharp[10] = 0.80
    _, mode_s, conc_s = select_adaptive_blocks(sharp, sharp, top_k=8)
    assert mode_s == "diff_halo" and conc_s > 0.5

    flat = [0.05] * 32
    flat[2] = flat[9] = flat[18] = flat[25] = 0.12
    _, mode_f, conc_f = select_adaptive_blocks(flat, flat, top_k=8)
    assert mode_f == "vanilla" and conc_f < 0.28

    print(
        f"E2E_HOOK_UNIT_TEST_PASSED | max_err_diff={max_err_diff:.2e} max_err_last={max_err_last:.2e} "
        f"| adaptive_sharp={mode_s}({conc_s:.2f}) adaptive_flat={mode_f}({conc_f:.2f})"
    )


# ---------------------------------------------------------------------------
# 3. Main E2E Latency + Public Benchmark Runner
# ---------------------------------------------------------------------------

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Experiment 05 (M2): End-to-End Timing + Quality Benchmark")
    p.add_argument("--unit-test", action="store_true")
    p.add_argument("--eval-file", default="/content/public_longctx_eval_48.jsonl.gz")
    p.add_argument("--model-id", default="unsloth/Qwen3-4B-unsloth-bnb-4bit")
    p.add_argument("--max-ctx-tokens", type=int, default=5600)
    p.add_argument("--prefill-chunk-size", type=int, default=1024)
    p.add_argument("--sink-tokens", type=int, default=32)
    p.add_argument("--local-tokens", type=int, default=32)
    p.add_argument("--block-size", type=int, default=32)
    p.add_argument("--pool-stride", type=int, default=8)
    p.add_argument("--exact-ratio", type=float, default=0.08)
    p.add_argument("--top-heads", type=int, default=4)
    p.add_argument("--conc-threshold", type=float, default=0.28)
    p.add_argument("--output-json", default="/content/outputs/exp05_e2e_timing_results.json")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    if args.unit_test:
        run_unit_test()
        return

    os.environ.setdefault("HF_XET_HIGH_PERFORMANCE", "1")
    from transformers import AutoModelForCausalLM, AutoTokenizer

    tasks = pub.load_tasks(Path(args.eval_file))
    print(f"[e2e] Loaded {len(tasks)} public tasks from {args.eval_file}", flush=True)

    t_load = time.perf_counter()
    tokenizer = AutoTokenizer.from_pretrained(args.model_id)
    model = AutoModelForCausalLM.from_pretrained(
        args.model_id,
        device_map="auto",
        dtype=torch.float16,
        attn_implementation="sdpa",
    )
    model.eval()
    device = next(model.parameters()).device
    print(f"[e2e] Loaded {args.model_id} in {time.perf_counter() - t_load:.1f}s on {device}", flush=True)

    # Warmup GPU kernels so Task #00 timing is never skewed by cuBLAS/SDPA JIT
    warm_ids = torch.tensor([[tokenizer.eos_token_id] * 64], device=device, dtype=torch.long)
    with torch.no_grad():
        _ = model(input_ids=warm_ids, use_cache=True)
    if torch.cuda.is_available():
        torch.cuda.synchronize()

    # ------------------------------------------------------------------
    # PART A: Full 48-Task Public Benchmark (Honest End-to-End Timing!)
    # ------------------------------------------------------------------
    methods = ["full_fp16", "loop2_vanilla_e2e", "loop2_diff_halo_e2e", "loop2_adaptive_e2e"]
    records: list[dict[str, Any]] = []
    scaling_sample_cache: dict[str, Any] | None = None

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
            half = args.max_ctx_tokens // 2
            ctx_ids = ctx_ids[:half] + ctx_ids[-(args.max_ctx_tokens - half) :]
        qry_ids = tokenizer.encode(qry_prompt, add_special_tokens=False)

        n_ctx = len(ctx_ids)
        layout = core.compute_layout(n_ctx, args.sink_tokens, args.local_tokens, args.block_size)
        top_k = min(layout.num_blocks, max(8, int(round(layout.num_blocks * args.exact_ratio))))

        ctx_t = torch.tensor([ctx_ids], device=device, dtype=torch.long)
        qry_t = torch.tensor([qry_ids], device=device, dtype=torch.long)

        # Shared document prefill (happens once per document in real serving)
        full_kv = core.chunked_prefill_kv(model, ctx_t, chunk_size=args.prefill_chunk_size)
        pool_t1, slot_ranges = core.build_pool_tier1_kv(full_kv, layout, stride=args.pool_stride)

        # Save one ~5,000-token context for Part B (output-length scaling curve)
        if scaling_sample_cache is None and n_ctx >= 4800 and suite == "longbench_repobench":
            scaling_sample_cache = {
                "task_id": task["task_id"],
                "n_ctx": n_ctx,
                "layout": layout,
                "top_k": top_k,
                "qry_t": qry_t.clone(),
                "slot_ranges": slot_ranges,
                "full_kv": [(k.clone(), v.clone()) for (k, v) in full_kv],
                "pool_t1": [(k.clone(), v.clone()) for (k, v) in pool_t1],
            }

        # 1. Full FP16 E2E (Query + Decode, pure SDPA, zero NLL overhead)
        pred_full, ntok_full, lat_full = timed_decode_only(model, tokenizer, full_kv, qry_t, n_ctx, max_new)

        # 2. Lightweight Loop-1 Routing (0 generation, 100% SDPA, early exit at layer 29)
        sc_last, sc_diff, route_ms = run_lightweight_loop1_route(
            model, pool_t1, slot_ranges, qry_t, n_ctx, top_heads=args.top_heads
        )

        # Evaluate Vanilla, Diff-Halo, and Entropy-Adaptive — timing Splice + Loop-2 Decode cleanly
        topk_van = core.select_topk_blocks(sc_last, top_k, halo_expand=False)
        topk_dh = core.select_topk_blocks(sc_diff, top_k, halo_expand=True)
        topk_ad, ad_choice, ad_conc = select_adaptive_blocks(sc_last, sc_diff, top_k, args.conc_threshold)

        def _run_spliced(selected_list: list[int]) -> dict[str, Any]:
            if torch.cuda.is_available():
                torch.cuda.synchronize()
            ts0 = time.perf_counter()
            spliced_kv = core.build_pool_loop2_kv(full_kv, pool_t1, layout, slot_ranges, set(selected_list))
            if torch.cuda.is_available():
                torch.cuda.synchronize()
            splice_ms = (time.perf_counter() - ts0) * 1000.0
            active_len = spliced_kv[0][0].shape[-2]
            comp_x = core.compute_active_kv_compression_pool(n_ctx, active_len)
            pred, ntok, dec_ms = timed_decode_only(model, tokenizer, spliced_kv, qry_t, n_ctx, max_new)
            del spliced_kv
            return {
                "pred": pred,
                "score": round(100.0 * pub.score_task(metric_type, pred, answers), 2),
                "gen_tokens": ntok,
                "comp_x": round(comp_x, 3),
                "route_ms": round(route_ms, 2),
                "splice_ms": round(splice_ms, 2),
                "decode_ms": round(dec_ms, 2),
                "e2e_ms": round(route_ms + splice_ms + dec_ms, 2),
            }

        res_van = _run_spliced(topk_van)
        res_dh = _run_spliced(topk_dh)
        # Adaptive picks either Vanilla or Diff-Halo based solely on Loop-1 concentration
        res_ad = dict(res_dh if ad_choice == "diff_halo" else res_van)
        res_ad["selected_mode"] = ad_choice
        res_ad["top3_conc"] = round(ad_conc, 4)

        res_full = {
            "pred": pred_full,
            "score": round(100.0 * pub.score_task(metric_type, pred_full, answers), 2),
            "gen_tokens": ntok_full,
            "comp_x": 1.0,
            "route_ms": 0.0,
            "splice_ms": 0.0,
            "decode_ms": round(lat_full, 2),
            "e2e_ms": round(lat_full, 2),
        }

        rec = {
            "task_id": task["task_id"],
            "suite": suite,
            "n_ctx": n_ctx,
            "top_k": top_k,
            "methods": {
                "full_fp16": res_full,
                "loop2_vanilla_e2e": res_van,
                "loop2_diff_halo_e2e": res_dh,
                "loop2_adaptive_e2e": res_ad,
            },
        }
        records.append(rec)

        print(
            f"[e2e] {idx+1:02d}/{len(tasks)} {task['task_id']:16s} ctx={n_ctx:4d} tok={ntok_full:2d} | "
            f"Full={res_full['score']:5.1f} ({res_full['e2e_ms']:6.0f}ms) | "
            f"Van={res_van['score']:5.1f} ({res_van['e2e_ms']:6.0f}ms: r={route_ms:4.0f}+s={res_van['splice_ms']:3.0f}+d={res_van['decode_ms']:5.0f}) | "
            f"DH={res_dh['score']:5.1f} ({res_dh['e2e_ms']:6.0f}ms) | "
            f"Adap={res_ad['score']:5.1f} [{ad_choice}:{ad_conc:.2f}]",
            flush=True,
        )

        del full_kv, pool_t1
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()

    # ------------------------------------------------------------------
    # PART B: Controlled Output-Length Scaling Curve (16, 32, 64, 128 tok)
    # ------------------------------------------------------------------
    scaling_curve: list[dict[str, Any]] = []
    if scaling_sample_cache is not None:
        print("\n[e2e] Running Part B: Controlled Output-Length Scaling Curve (16, 32, 64, 128 tokens)...", flush=True)
        sc = scaling_sample_cache
        sc_l, sc_d, route_ms_b = run_lightweight_loop1_route(
            model, sc["pool_t1"], sc["slot_ranges"], sc["qry_t"], sc["n_ctx"], top_heads=args.top_heads
        )
        topk_b = core.select_topk_blocks(sc_d, sc["top_k"], halo_expand=True)
        if torch.cuda.is_available():
            torch.cuda.synchronize()
        ts0 = time.perf_counter()
        spliced_b = core.build_pool_loop2_kv(sc["full_kv"], sc["pool_t1"], sc["layout"], sc["slot_ranges"], set(topk_b))
        if torch.cuda.is_available():
            torch.cuda.synchronize()
        splice_ms_b = (time.perf_counter() - ts0) * 1000.0
        comp_b = core.compute_active_kv_compression_pool(sc["n_ctx"], spliced_b[0][0].shape[-2])

        for gen_len in (16, 32, 64, 128):
            _, _, full_ms = timed_decode_only(
                model, tokenizer, sc["full_kv"], sc["qry_t"], sc["n_ctx"], gen_len, force_exact_len=True
            )
            _, _, dec_ms = timed_decode_only(
                model, tokenizer, spliced_b, sc["qry_t"], sc["n_ctx"], gen_len, force_exact_len=True
            )
            e2e_ms = route_ms_b + splice_ms_b + dec_ms
            speedup_pct = 100.0 * (full_ms - e2e_ms) / full_ms
            row = {
                "gen_tokens": gen_len,
                "ctx_tokens": sc["n_ctx"],
                "active_kv_x": round(comp_b, 2),
                "full_e2e_ms": round(full_ms, 1),
                "loop1_route_ms": round(route_ms_b, 1),
                "splice_ms": round(splice_ms_b, 1),
                "loop2_decode_ms": round(dec_ms, 1),
                "ours_e2e_ms": round(e2e_ms, 1),
                "e2e_time_saved_pct": round(speedup_pct, 2),
                "e2e_speedup_x": round(full_ms / e2e_ms, 3),
            }
            scaling_curve.append(row)
            print(
                f"  gen={gen_len:3d} tok (ctx={sc['n_ctx']}) | Full={full_ms:7.1f}ms | "
                f"Ours E2E={e2e_ms:7.1f}ms (route={route_ms_b:.1f} + splice={splice_ms_b:.1f} + dec={dec_ms:.1f}) | "
                f"E2E Saved={speedup_pct:+5.1f}% ({full_ms/e2e_ms:.2f}x)",
                flush=True,
            )
        del spliced_b, scaling_sample_cache
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()

    # Aggregate Part A results
    suites = sorted({r["suite"] for r in records})

    def _agg(sub: list[dict[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {
            "count": len(sub),
            "avg_ctx_tokens": round(sum(r["n_ctx"] for r in sub) / max(1, len(sub)), 1),
            "avg_gen_tokens": round(sum(r["methods"]["full_fp16"]["gen_tokens"] for r in sub) / max(1, len(sub)), 1),
            "methods": {},
        }
        for m in methods:
            n = max(1, len(sub))
            out["methods"][m] = {
                "score": round(sum(r["methods"][m]["score"] for r in sub) / n, 2),
                "active_kv_x": round(sum(r["methods"][m]["comp_x"] for r in sub) / n, 2),
                "avg_route_ms": round(sum(r["methods"][m]["route_ms"] for r in sub) / n, 1),
                "avg_splice_ms": round(sum(r["methods"][m]["splice_ms"] for r in sub) / n, 1),
                "avg_decode_ms": round(sum(r["methods"][m]["decode_ms"] for r in sub) / n, 1),
                "avg_e2e_ms": round(sum(r["methods"][m]["e2e_ms"] for r in sub) / n, 1),
            }
        return out

    summary = {
        "config": vars(args),
        "gpu": torch.cuda.get_device_name(0) if torch.cuda.is_available() else "cpu",
        "peak_vram_gb": round(torch.cuda.max_memory_allocated() / 1e9, 2) if torch.cuda.is_available() else 0.0,
        "overall": _agg(records),
        "by_suite": {st: _agg([r for r in records if r["suite"] == st]) for st in suites},
        "gen_length_scaling": scaling_curve,
        "tasks": records,
    }

    print("\n================ EXP 05 END-TO-END SUMMARY ================", flush=True)
    om = summary["overall"]["methods"]
    full_e2e = om["full_fp16"]["avg_e2e_ms"]
    full_sc = om["full_fp16"]["score"]
    for m in methods:
        v = om[m]
        saved = 100.0 * (full_e2e - v["avg_e2e_ms"]) / full_e2e
        ret = 100.0 * v["score"] / full_sc
        print(
            f"  {m:22s} | Score={v['score']:5.2f} ({ret:5.1f}%) | KV={v['active_kv_x']:4.2f}x | "
            f"E2E={v['avg_e2e_ms']:6.1f}ms (route={v['avg_route_ms']:4.1f} + splice={v['avg_splice_ms']:4.1f} + dec={v['avg_decode_ms']:6.1f}) | "
            f"E2E Saved={saved:+5.1f}%",
            flush=True,
        )

    out_path = Path(args.output_json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[e2e] Saved full results -> {out_path}", flush=True)


if __name__ == "__main__":
    main()
