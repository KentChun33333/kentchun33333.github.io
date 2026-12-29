#!/usr/bin/env python3
"""Experiment 06: Cross-Architecture Validation on occ-ai/OCC-4B (Qwen3.5-4B Hybrid 3:1).

Tests Pool-8x Two-Tier KV + Loop-2 (with upgraded 3-Token SDPA Hook: first + mean + last)
on a frontier Hybrid Linear + Full Attention model (`occ-ai/OCC-4B`, 24 linear_attention
O(1) layers + 8 full_attention O(N) layers with `attn_output_gate=True` and
`partial_rotary_factor=0.25`).

Only the 8 full_attention layers (`[3, 7, 11, 15, 19, 23, 27, 31]`) have O(N) KV caches;
all 24 linear_attention recurrent/conv states are preserved untouched (`O(1)` memory).
Evaluates the exact same 48-task public benchmark pack (`LongBench x3 + BABILong-4K`)
plus controlled output-length E2E timing (`16, 32, 64, 128` tokens) for an apples-to-apples
Pareto frontier comparison against Qwen3-4B (Experiments 04 & 05).
"""

from __future__ import annotations

import argparse
import copy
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


class _EarlyExitRouteDone(Exception):
    """Sentinel to stop Loop-1 forward immediately after the last routed full-attention layer."""


def _rotate_half(x: torch.Tensor) -> torch.Tensor:
    x1 = x[..., : x.shape[-1] // 2]
    x2 = x[..., x.shape[-1] // 2 :]
    return torch.cat((-x2, x1), dim=-1)


def apply_partial_rope_q(q: torch.Tensor, cos: torch.Tensor, sin: torch.Tensor) -> torch.Tensor:
    """Apply (possibly partial) RoPE to query tensor `q: [B, H_q, T, D]`."""
    rot_dim = cos.shape[-1]
    cos_u = cos.unsqueeze(1)
    sin_u = sin.unsqueeze(1)
    if rot_dim == q.shape[-1]:
        return (q * cos_u) + (_rotate_half(q) * sin_u)
    q_rot = q[..., :rot_dim]
    q_pass = q[..., rot_dim:]
    q_rot = (q_rot * cos_u) + (_rotate_half(q_rot) * sin_u)
    return torch.cat((q_rot, q_pass), dim=-1)


def get_full_attn_indices(model: Any) -> list[int]:
    layers = model.model.layers
    return [i for i, layer in enumerate(layers) if hasattr(layer, "self_attn")]


def extract_hybrid_full_kv(cache: Any, full_indices: list[int]) -> list[tuple[torch.Tensor, torch.Tensor]]:
    """Extract [(K, V), ...] ONLY for the full-attention DynamicLayer entries."""
    out: list[tuple[torch.Tensor, torch.Tensor]] = []
    for li in full_indices:
        layer_cache = cache.layers[li]
        out.append((layer_cache.keys, layer_cache.values))
    return out


def clone_hybrid_cache(
    base_cache: Any,
    full_indices: list[int],
    full_kv_override: list[tuple[torch.Tensor, torch.Tensor]] | None = None,
    max_layer_exclusive: int | None = None,
) -> Any:
    """Fast clone of a hybrid transformers 5.x DynamicCache (24 Linear + 8 Full layers).

    Deep-clones all tensor states on LinearAttentionLayers and swaps in `full_kv_override`
    on the 8 full-attention DynamicLayers without mutating `base_cache`.
    """
    new_cache = copy.copy(base_cache)
    new_layers = []
    override_map = (
        {li: kv for li, kv in zip(full_indices, full_kv_override)}
        if full_kv_override is not None
        else {}
    )
    limit = len(base_cache.layers) if max_layer_exclusive is None else min(len(base_cache.layers), max_layer_exclusive)

    for li, orig_layer in enumerate(base_cache.layers):
        lc = copy.copy(orig_layer)
        if li < limit:
            if li in override_map:
                k_new, v_new = override_map[li]
                lc.keys = k_new.clone()
                lc.values = v_new.clone()
            else:
                for attr, val in list(orig_layer.__dict__.items()):
                    if torch.is_tensor(val):
                        setattr(lc, attr, val.clone())
        new_layers.append(lc)

    new_cache.layers = new_layers
    return new_cache


def compute_3tok_block_mass(
    q_3: torch.Tensor,         # [1, H_q, 3, D] -> [first_q, mean_q, last_q]
    k_coarse: torch.Tensor,    # [1, H_kv, L_t1, D]
    scaling: float,
    block_slot_ranges: list[tuple[int, int]],
    top_heads: int = 4,
) -> tuple[torch.Tensor, torch.Tensor]:
    """Exact 3-token (`first`, `mean`, `last`) softmax block scores against K_coarse.

    - `vanilla_scores` uses `att_last + 0.2 * att_mean` (recovers Exp 04's 97% routing!).
    - `diff_scores` uses `ReLU(att_last - att_first)` (cancels query-independent sinks).
    """
    _, h_q, _, d = q_3.shape
    _, h_kv, l_t1, _ = k_coarse.shape
    g = h_q // h_kv

    q_g = q_3[0].float().view(h_kv, g, 3, d)
    k_g = k_coarse[0].float().unsqueeze(1).transpose(-1, -2)
    logits = torch.matmul(q_g, k_g) * scaling
    probs = torch.softmax(logits, dim=-1).view(h_q, 3, l_t1)

    att_first = probs[:, 0, :]
    att_mean = probs[:, 1, :]
    att_last = probs[:, 2, :]

    att_van = att_last + 0.2 * att_mean
    att_diff = F.relu(att_last - att_first)

    num_blocks = len(block_slot_ranges)
    bm_van = torch.empty((h_q, num_blocks), dtype=torch.float32, device=probs.device)
    bm_diff = torch.empty((h_q, num_blocks), dtype=torch.float32, device=probs.device)
    for b_idx, (st, ed) in enumerate(block_slot_ranges):
        bm_van[:, b_idx] = att_van[:, st:ed].sum(dim=-1)
        bm_diff[:, b_idx] = att_diff[:, st:ed].sum(dim=-1)

    kh = min(top_heads, h_q)
    sc_van = torch.topk(bm_van, k=kh, dim=0).values.mean(dim=0).cpu()
    sc_diff = torch.topk(bm_diff, k=kh, dim=0).values.mean(dim=0).cpu()
    return sc_van, sc_diff


def select_adaptive_blocks(
    scores_van: list[float],
    scores_diff: list[float],
    top_k: int,
    concentration_threshold: float = 0.28,
) -> tuple[list[int], str, float]:
    t = torch.tensor(scores_diff, dtype=torch.float32).clamp(min=0.0)
    total = float(t.sum().item())
    if total <= 1e-8:
        return core.select_topk_blocks(scores_van, top_k, halo_expand=False), "vanilla", 0.0
    top3_mass = float(torch.topk(t, k=min(3, len(scores_diff))).values.sum().item()) / total
    if top3_mass >= concentration_threshold:
        return core.select_topk_blocks(scores_diff, top_k, halo_expand=True), "diff_halo", top3_mass
    return core.select_topk_blocks(scores_van, top_k, halo_expand=False), "vanilla", top3_mass


@torch.no_grad()
def chunked_prefill_hybrid(
    model: Any,
    ctx_tensor: torch.Tensor,
    chunk_size: int = 512,
) -> Any:
    """Chunked prefill returning the intact hybrid DynamicCache (24 linear + 8 full layers)."""
    core.set_attn_impl(model, "sdpa")
    past = None
    seq_len = ctx_tensor.shape[1]
    for st in range(0, seq_len, chunk_size):
        chunk = ctx_tensor[:, st : st + chunk_size]
        out = model(input_ids=chunk, cache=past, use_cache=True, output_attentions=False)
        past = out.past_key_values
    return past


@torch.no_grad()
def run_hybrid_loop1_route(
    model: Any,
    base_cache: Any,
    full_indices: list[int],
    pool_t1_kv: list[tuple[torch.Tensor, torch.Tensor]],
    slot_ranges: list[tuple[int, int]],
    query_ids: torch.Tensor,
    n_ctx_orig: int,
    top_heads: int = 4,
) -> tuple[list[float], list[float], float]:
    """Zero-generation, 100%-SDPA Loop-1 router across the middle-upper full-attention layers.

    In OCC-4B (`full_indices = [3, 7, 11, 15, 19, 23, 27, 31]`), routes using
    `[7, 11, 15, 19, 23, 27]` and exits early right after layer `27` (skipping layers 28..31 + lm_head!).
    Handles Qwen3.5's gated `q_proj` (`head_dim * 2` -> `query_states, gate`) and partial RoPE (`0.25`).
    """
    device = query_ids.device
    q_len = query_ids.shape[1]
    cache_len = pool_t1_kv[0][0].shape[-2]
    layers = model.model.layers

    # Use middle-upper full-attention layers (skip earliest layer 3 and final layer 31 when >= 4 full layers)
    if len(full_indices) >= 4:
        routed_full = full_indices[1:-1]
    else:
        routed_full = full_indices
    last_routed_layer = routed_full[-1]
    full_pos_map = {li: idx for idx, li in enumerate(full_indices)}

    num_blocks = len(slot_ranges)
    scores_van = torch.zeros(num_blocks, dtype=torch.float32)
    scores_diff = torch.zeros(num_blocks, dtype=torch.float32)
    handles = []

    def _make_pre_hook(layer_idx: int):
        k_coarse = pool_t1_kv[full_pos_map[layer_idx]][0]

        def _pre_hook(module: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
            hidden_states = kwargs.get("hidden_states", args[0] if args else None)
            pos_emb = kwargs.get("position_embeddings", None)
            if hidden_states is None or pos_emb is None:
                return
            cos, sin = pos_emb
            # Build 3 routing query vectors: [first_q, mean_q, last_q]
            h_first = hidden_states[:, 0:1, :]
            h_mean = hidden_states.mean(dim=1, keepdim=True)
            h_last = hidden_states[:, -1:, :]
            h3 = torch.cat([h_first, h_mean, h_last], dim=1)  # [1, 3, hidden]

            mid_idx = hidden_states.shape[1] // 2
            idx3 = [0, mid_idx, hidden_states.shape[1] - 1]
            cos3 = cos[:, idx3, :]
            sin3 = sin[:, idx3, :]

            # Qwen3_5Attention projects [query_states, gate] with head_dim * 2
            head_dim = getattr(module, "head_dim", k_coarse.shape[-1])
            q_proj_out = module.q_proj(h3)
            if getattr(module.config, "attn_output_gate", False) or q_proj_out.shape[-1] == 2 * module.config.num_attention_heads * head_dim:
                q_states, _ = torch.chunk(q_proj_out.view(1, 3, -1, head_dim * 2), 2, dim=-1)
            else:
                q_states = q_proj_out.view(1, 3, -1, head_dim)

            q_3 = module.q_norm(q_states.reshape(1, 3, -1, head_dim)).transpose(1, 2)  # [1, H_q, 3, head_dim]
            q_3 = apply_partial_rope_q(q_3, cos3, sin3)

            scaling = float(getattr(module, "scaling", head_dim ** -0.5))
            sc_v, sc_d = compute_3tok_block_mass(q_3, k_coarse, scaling, slot_ranges, top_heads=top_heads)
            scores_van.add_(sc_v)
            scores_diff.add_(sc_d)

        return _pre_hook

    def _early_exit_hook(module: Any, args: tuple[Any, ...], output: Any) -> None:
        raise _EarlyExitRouteDone()

    core.set_attn_impl(model, "sdpa")
    if torch.cuda.is_available():
        torch.cuda.synchronize()
    t0 = time.perf_counter()

    route_cache = clone_hybrid_cache(
        base_cache, full_indices, pool_t1_kv, max_layer_exclusive=last_routed_layer + 1
    )
    for li in routed_full:
        handles.append(layers[li].self_attn.register_forward_pre_hook(_make_pre_hook(li), with_kwargs=True))
    if last_routed_layer < len(layers) - 1:
        handles.append(layers[last_routed_layer].register_forward_hook(_early_exit_hook))

    q_pos = torch.arange(n_ctx_orig, n_ctx_orig + q_len, device=device, dtype=torch.long).unsqueeze(0)
    q_cpos = torch.arange(cache_len, cache_len + q_len, device=device, dtype=torch.long)

    try:
        model.model(
            input_ids=query_ids,
            cache=route_cache,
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
    return scores_van.tolist(), scores_diff.tolist(), route_ms


@torch.no_grad()
def timed_hybrid_decode(
    model: Any,
    tokenizer: Any,
    base_cache: Any,
    full_indices: list[int],
    full_kv_override: list[tuple[torch.Tensor, torch.Tensor]] | None,
    query_ids: torch.Tensor,
    n_ctx_orig: int,
    max_new_tokens: int,
    force_exact_len: bool = False,
) -> tuple[str, int, float]:
    """Production-clean query prefill + greedy decode on a hybrid DynamicCache."""
    device = query_ids.device
    q_len = query_ids.shape[1]
    cache_len = (
        full_kv_override[0][0].shape[-2]
        if full_kv_override is not None
        else base_cache.layers[full_indices[0]].keys.shape[-2]
    )
    core.set_attn_impl(model, "sdpa")

    if torch.cuda.is_available():
        torch.cuda.synchronize()
    t0 = time.perf_counter()

    work_cache = clone_hybrid_cache(base_cache, full_indices, full_kv_override)
    q_pos = torch.arange(n_ctx_orig, n_ctx_orig + q_len, device=device, dtype=torch.long).unsqueeze(0)
    q_cpos = torch.arange(cache_len, cache_len + q_len, device=device, dtype=torch.long)

    out = model(
        input_ids=query_ids,
        cache=work_cache,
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
        if tokenizer.eos_token_id is not None:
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
            cache=cur_cache,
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


def run_unit_test() -> None:
    torch.manual_seed(0)
    # Test partial RoPE (rot_dim=64 out of head_dim=256)
    q = torch.randn(1, 16, 3, 256)
    cos = torch.ones(1, 3, 64)
    sin = torch.zeros(1, 3, 64)
    q_out = apply_partial_rope_q(q, cos, sin)
    assert torch.allclose(q, q_out, atol=1e-6)

    # Test 3-token block mass equivalence
    k_c = torch.randn(1, 4, 128, 256, dtype=torch.float16)
    slot_ranges = [(i * 4, (i + 1) * 4) for i in range(32)]
    sc_v, sc_d = compute_3tok_block_mass(q.half(), k_c, 256 ** -0.5, slot_ranges, top_heads=4)
    assert sc_v.shape == (32,) and sc_d.shape == (32,)
    print("OCC4B_HYBRID_UNIT_TEST_PASSED")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Experiment 06: OCC-4B Hybrid Two-Tier KV + Loop-2 Benchmark")
    p.add_argument("--unit-test", action="store_true")
    p.add_argument("--eval-file", default="/content/public_longctx_eval_48.jsonl.gz")
    p.add_argument("--model-id", default="occ-ai/OCC-4B")
    p.add_argument("--max-ctx-tokens", type=int, default=5600)
    p.add_argument("--prefill-chunk-size", type=int, default=512)
    p.add_argument("--sink-tokens", type=int, default=32)
    p.add_argument("--local-tokens", type=int, default=32)
    p.add_argument("--block-size", type=int, default=32)
    p.add_argument("--pool-stride", type=int, default=8)
    p.add_argument("--exact-ratio", type=float, default=0.08)
    p.add_argument("--top-heads", type=int, default=4)
    p.add_argument("--conc-threshold", type=float, default=0.28)
    p.add_argument("--limit", type=int, default=0, help="Optional cap on tasks for fast smoke test.")
    p.add_argument("--output-json", default="/content/outputs/exp06_occ4b_results.json")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    if args.unit_test:
        run_unit_test()
        return

    os.environ.setdefault("HF_XET_HIGH_PERFORMANCE", "1")
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

    tasks = pub.load_tasks(Path(args.eval_file))
    if args.limit > 0:
        tasks = tasks[: args.limit]
    print(f"[occ4b] Loaded {len(tasks)} public tasks from {args.eval_file}", flush=True)

    t_load = time.perf_counter()
    tokenizer = AutoTokenizer.from_pretrained(args.model_id)
    bnb_cfg = BitsAndBytesConfig(
        load_in_4bit=True,
        bnb_4bit_quant_type="nf4",
        bnb_4bit_compute_dtype=torch.float16,
        bnb_4bit_use_double_quant=True,
    )
    model = AutoModelForCausalLM.from_pretrained(
        args.model_id,
        quantization_config=bnb_cfg,
        device_map="auto",
        attn_implementation="sdpa",
    )
    model.eval()
    device = next(model.parameters()).device
    full_indices = get_full_attn_indices(model)
    print(
        f"[occ4b] Loaded {args.model_id} in {time.perf_counter() - t_load:.1f}s on {device} "
        f"| full_attn_layers={full_indices} ({len(full_indices)}/{len(model.model.layers)})",
        flush=True,
    )

    # Warmup
    warm_ids = torch.tensor([[tokenizer.eos_token_id or 1] * 32], device=device, dtype=torch.long)
    with torch.no_grad():
        _ = model(input_ids=warm_ids, use_cache=True)
    if torch.cuda.is_available():
        torch.cuda.synchronize()

    methods = [
        "full_fp16",
        "pool8_tier1",
        "loop2_vanilla_e2e",
        "loop2_diff_halo_e2e",
        "loop2_adaptive_e2e",
    ]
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

        # Shared document prefill -> hybrid cache (24 linear states + 8 full KV caches)
        base_cache = chunked_prefill_hybrid(model, ctx_t, chunk_size=args.prefill_chunk_size)
        full_kv_8 = extract_hybrid_full_kv(base_cache, full_indices)
        pool_t1_8, slot_ranges = core.build_pool_tier1_kv(full_kv_8, layout, stride=args.pool_stride)

        if scaling_sample_cache is None and n_ctx >= 4800 and suite == "longbench_repobench":
            scaling_sample_cache = {
                "task_id": task["task_id"],
                "n_ctx": n_ctx,
                "layout": layout,
                "top_k": top_k,
                "qry_t": qry_t.clone(),
                "slot_ranges": slot_ranges,
                "base_cache": clone_hybrid_cache(base_cache, full_indices),
                "full_kv_8": [(k.clone(), v.clone()) for (k, v) in full_kv_8],
                "pool_t1_8": [(k.clone(), v.clone()) for (k, v) in pool_t1_8],
            }

        # 1. Full FP16 KV ceiling
        pred_full, ntok_full, lat_full = timed_hybrid_decode(
            model, tokenizer, base_cache, full_indices, None, qry_t, n_ctx, max_new
        )

        # 2. Pool-8x Tier-1 Only (T=1 baseline on the 8 full-attn layers)
        pred_t1, ntok_t1, lat_t1 = timed_hybrid_decode(
            model, tokenizer, base_cache, full_indices, pool_t1_8, qry_t, n_ctx, max_new
        )
        t1_comp = core.compute_active_kv_compression_pool(n_ctx, pool_t1_8[0][0].shape[-2])

        # 3. Lightweight 3-Token Loop-1 Route (100% SDPA, early exit after layer 27)
        sc_van, sc_diff, route_ms = run_hybrid_loop1_route(
            model, base_cache, full_indices, pool_t1_8, slot_ranges, qry_t, n_ctx, top_heads=args.top_heads
        )
        topk_van = core.select_topk_blocks(sc_van, top_k, halo_expand=False)
        topk_dh = core.select_topk_blocks(sc_diff, top_k, halo_expand=True)
        _, ad_choice, ad_conc = select_adaptive_blocks(sc_van, sc_diff, top_k, args.conc_threshold)

        def _run_spliced(selected_list: list[int]) -> dict[str, Any]:
            if torch.cuda.is_available():
                torch.cuda.synchronize()
            ts0 = time.perf_counter()
            spliced_8 = core.build_pool_loop2_kv(full_kv_8, pool_t1_8, layout, slot_ranges, set(selected_list))
            if torch.cuda.is_available():
                torch.cuda.synchronize()
            splice_ms = (time.perf_counter() - ts0) * 1000.0
            comp_x = core.compute_active_kv_compression_pool(n_ctx, spliced_8[0][0].shape[-2])
            pred, ntok, dec_ms = timed_hybrid_decode(
                model, tokenizer, base_cache, full_indices, spliced_8, qry_t, n_ctx, max_new
            )
            del spliced_8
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
        res_t1 = {
            "pred": pred_t1,
            "score": round(100.0 * pub.score_task(metric_type, pred_t1, answers), 2),
            "gen_tokens": ntok_t1,
            "comp_x": round(t1_comp, 3),
            "route_ms": 0.0,
            "splice_ms": 0.0,
            "decode_ms": round(lat_t1, 2),
            "e2e_ms": round(lat_t1, 2),
        }

        rec = {
            "task_id": task["task_id"],
            "suite": suite,
            "n_ctx": n_ctx,
            "top_k": top_k,
            "methods": {
                "full_fp16": res_full,
                "pool8_tier1": res_t1,
                "loop2_vanilla_e2e": res_van,
                "loop2_diff_halo_e2e": res_dh,
                "loop2_adaptive_e2e": res_ad,
            },
        }
        records.append(rec)

        print(
            f"[occ4b] {idx+1:02d}/{len(tasks)} {task['task_id']:16s} ctx={n_ctx:4d} tok={ntok_full:2d} | "
            f"Full={res_full['score']:5.1f} ({res_full['e2e_ms']:5.0f}ms) | "
            f"T1={res_t1['score']:5.1f} | "
            f"Van={res_van['score']:5.1f} ({res_van['e2e_ms']:5.0f}ms: r={route_ms:3.0f}+s={res_van['splice_ms']:2.0f}+d={res_van['decode_ms']:4.0f}) | "
            f"DH={res_dh['score']:5.1f} ({res_dh['e2e_ms']:5.0f}ms) | "
            f"Adap={res_ad['score']:5.1f} [{ad_choice}:{ad_conc:.2f}]",
            flush=True,
        )

        del base_cache, full_kv_8, pool_t1_8
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()

    # Part B: Output-length scaling curve (16, 32, 64, 128 tokens)
    scaling_curve: list[dict[str, Any]] = []
    if scaling_sample_cache is not None:
        print("\n[occ4b] Running Part B: Controlled Output-Length Scaling Curve (16, 32, 64, 128 tok)...", flush=True)
        sc = scaling_sample_cache
        _, sc_d, route_ms_b = run_hybrid_loop1_route(
            model, sc["base_cache"], full_indices, sc["pool_t1_8"], sc["slot_ranges"], sc["qry_t"], sc["n_ctx"], top_heads=args.top_heads
        )
        topk_b = core.select_topk_blocks(sc_d, sc["top_k"], halo_expand=True)
        if torch.cuda.is_available():
            torch.cuda.synchronize()
        ts0 = time.perf_counter()
        spliced_b = core.build_pool_loop2_kv(sc["full_kv_8"], sc["pool_t1_8"], sc["layout"], sc["slot_ranges"], set(topk_b))
        if torch.cuda.is_available():
            torch.cuda.synchronize()
        splice_ms_b = (time.perf_counter() - ts0) * 1000.0
        comp_b = core.compute_active_kv_compression_pool(sc["n_ctx"], spliced_b[0][0].shape[-2])

        for gen_len in (16, 32, 64, 128):
            _, _, full_ms = timed_hybrid_decode(
                model, tokenizer, sc["base_cache"], full_indices, None, sc["qry_t"], sc["n_ctx"], gen_len, force_exact_len=True
            )
            _, _, dec_ms = timed_hybrid_decode(
                model, tokenizer, sc["base_cache"], full_indices, spliced_b, sc["qry_t"], sc["n_ctx"], gen_len, force_exact_len=True
            )
            e2e_ms = route_ms_b + splice_ms_b + dec_ms
            saved_pct = 100.0 * (full_ms - e2e_ms) / full_ms
            row = {
                "gen_tokens": gen_len,
                "ctx_tokens": sc["n_ctx"],
                "active_kv_x": round(comp_b, 2),
                "full_e2e_ms": round(full_ms, 1),
                "loop1_route_ms": round(route_ms_b, 1),
                "splice_ms": round(splice_ms_b, 1),
                "loop2_decode_ms": round(dec_ms, 1),
                "ours_e2e_ms": round(e2e_ms, 1),
                "e2e_time_saved_pct": round(saved_pct, 2),
                "e2e_speedup_x": round(full_ms / e2e_ms, 3),
            }
            scaling_curve.append(row)
            print(
                f"  gen={gen_len:3d} tok (ctx={sc['n_ctx']}) | Full={full_ms:7.1f}ms | "
                f"Ours E2E={e2e_ms:7.1f}ms (r={route_ms_b:.1f}+s={splice_ms_b:.1f}+d={dec_ms:.1f}) | "
                f"Saved={saved_pct:+5.1f}% ({full_ms/e2e_ms:.2f}x)",
                flush=True,
            )
        del spliced_b, scaling_sample_cache
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()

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
        "full_attn_layers": full_indices,
        "peak_vram_gb": round(torch.cuda.max_memory_allocated() / 1e9, 2) if torch.cuda.is_available() else 0.0,
        "overall": _agg(records),
        "by_suite": {st: _agg([r for r in records if r["suite"] == st]) for st in suites},
        "gen_length_scaling": scaling_curve,
        "tasks": records,
    }

    print("\n================ EXP 06 OCC-4B HYBRID SUMMARY ================", flush=True)
    om = summary["overall"]["methods"]
    full_e2e = om["full_fp16"]["avg_e2e_ms"]
    full_sc = om["full_fp16"]["score"]
    for m in methods:
        v = om[m]
        saved = 100.0 * (full_e2e - v["avg_e2e_ms"]) / full_e2e
        ret = 100.0 * v["score"] / full_sc if full_sc > 0 else 0.0
        print(
            f"  {m:22s} | Score={v['score']:5.2f} ({ret:5.1f}%) | KV={v['active_kv_x']:4.2f}x | "
            f"E2E={v['avg_e2e_ms']:6.1f}ms (r={v['avg_route_ms']:4.1f}+s={v['avg_splice_ms']:3.1f}+d={v['avg_decode_ms']:6.1f}) | "
            f"Saved={saved:+5.1f}%",
            flush=True,
        )

    out_path = Path(args.output_json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[occ4b] Saved results -> {out_path}", flush=True)


if __name__ == "__main__":
    main()
