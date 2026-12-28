#!/usr/bin/env python3
"""Run 2: Two-Tier KV Compression + Loop-2 Sparse Residual Retrieval Benchmark.

Evaluates a zero-shot, training-free Two-Tier KV + 2-Loop attention routing
architecture on real Qwen3 KV caches across a multi-domain, long-context
fine-grained needle-in-a-haystack benchmark (audit codes, exact decimal
amounts, Lean 4 theorem identifiers, and hex firmware digests).

Two independent Tier-1 compression axes are benchmarked against Full FP16 KV
and matched-budget Random Top-k controls:
  - Codec A (Axis 2+3, Time-Space Transform Coding):
      Haar / norm-preserved mean pooling by stride s (default s=8 -> ~7-8x
      fewer KV slots & attention FLOPs). Loop 1 scans Tier-1 coarse KV to
      locate Top-k salient blocks; Loop 2 splices exact FP16 Tier-2 KV ONLY
      for those Top-k blocks (~5x net active KV & FLOPs reduction).
  - Codec B (Axis 1, Extreme Bit-Width Compression):
      Asymmetric 2-bit per-group quantization (INT2, group_size=64 -> ~6x
      active byte reduction). Loop 1 scans dequantized INT2 Tier-1 KV to
      locate Top-k salient blocks; Loop 2 restores exact FP16 Tier-2 KV ONLY
      for those Top-k blocks (~4.5x net active KV byte reduction).
"""

from __future__ import annotations

import argparse
import gc
import json
import math
import os
import random
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import torch
import torch.nn.functional as F


# ---------------------------------------------------------------------------
# 1. Deterministic Long-Context Multi-Domain Needle Benchmark Generator
# ---------------------------------------------------------------------------

DOMAINS = ("audit_id", "exact_amount", "lean_theorem", "sys_secret")
DEPTH_FRACS = (0.12, 0.26, 0.40, 0.54, 0.68, 0.82)

ENTITY_PREFIXES = [
    "Meridian", "Helios", "Vanguard", "Polaris", "Solstice", "Aegis",
    "Cascade", "Obsidian", "Zenith", "Aurora", "Cinder", "Halcyon",
    "Boreal", "Cobalt", "Kestrel", "Vesper", "Tundra", "Vertex",
    "Orchid", "Quasar", "Saffron", "Talon", "Umbra", "Zephyr",
]
ENTITY_SUFFIXES = [
    "Alpha", "Beta", "Gamma", "Delta", "Ridge", "Sector",
    "Prime", "Core", "Node", "Vault", "Bridge", "Vector",
]


@dataclass
class NeedleSample:
    sample_id: int
    domain: str
    depth_frac: float
    entity_name: str
    needle_text: str
    question: str
    answer: str
    document: str


def _rand_code(rng: random.Random) -> str:
    digits = "".join(str(rng.randint(0, 9)) for _ in range(4))
    alnum = "".join(rng.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(4))
    return f"VER-{digits}-{alnum}"


def _rand_amount(rng: random.Random) -> str:
    dollars = rng.randint(12000, 985000)
    cents = rng.randint(10, 99)
    return f"${dollars:,}.{cents:02d}"


def _rand_lemma(rng: random.Random) -> str:
    stems = ["zeta_bound", "cauchy_lift", "euler_tail", "prime_gap", "spectral_norm", "haar_decay"]
    num = rng.randint(1100, 9899)
    ver = rng.randint(2, 9)
    return f"{rng.choice(stems)}_{num}_v{ver}"


def _rand_hex(rng: random.Random) -> str:
    return "0x" + "".join(rng.choice("0123456789ABCDEF") for _ in range(8))


def _make_filler_record(rng: random.Random, idx: int, domain: str, used_entities: set[str]) -> str:
    while True:
        ent = f"{rng.choice(ENTITY_PREFIXES)}-{rng.choice(ENTITY_SUFFIXES)}-{rng.randint(10, 99)}"
        if ent not in used_entities:
            used_entities.add(ent)
            break

    if domain == "audit_id":
        return (
            f"[AUDIT LOG #{idx:03d} | Entity: {ent}] "
            f"Regional clearing batch reconciled across custody rails with latency {rng.randint(14, 92)}ms; "
            f"Primary Settlement Verification Code: {_rand_code(rng)} "
            f"(counterparty tier {rng.randint(1, 3)}, status: ARCHIVED, review window Q{rng.randint(1, 4)})."
        )
    if domain == "exact_amount":
        return (
            f"[LEDGER ENTRY #{idx:03d} | Project: {ent}] "
            f"Quarterly treasury roll-forward adjusted for FX basis spread {rng.randint(2, 38)} bps; "
            f"Approved Net Reconciliation Balance: {_rand_amount(rng)} USD "
            f"(reserve ratio 0.{rng.randint(12, 48)}, audit trail sealed)."
        )
    if domain == "lean_theorem":
        thm = _rand_lemma(rng)
        return (
            f"-- Lean 4 Formalization Log #{idx:03d} | Module: {ent}\n"
            f"-- Verified lemma for {ent}: theorem {thm} (n : Nat) (h : n >= {rng.randint(3, 19)}) : "
            f"Real.log (n : Real) <= (n : Real) := by linarith\n"
            f"-- Proof term checked by kernel in {rng.randint(110, 890)}ms with zero sorry."
        )
    return (
        f"[TELEMETRY #{idx:03d} | Cluster: {ent.lower()}] "
        f"Periodic attestation completed across {rng.randint(4, 16)} GPU workers; "
        f"Active Firmware Integrity Digest: {_rand_hex(rng)} "
        f"(HBM temp {rng.randint(44, 71)}C, ECC errors: 0)."
    )


def build_benchmark(
    num_samples: int = 24,
    num_distractors: int = 56,
    seed: int = 3407,
) -> list[NeedleSample]:
    """Generate deterministic multi-domain long-context needle tasks with realistic distractors."""
    rng = random.Random(seed)
    samples: list[NeedleSample] = []

    for i in range(num_samples):
        domain = DOMAINS[i % len(DOMAINS)]
        depth_frac = DEPTH_FRACS[(i // len(DOMAINS)) % len(DEPTH_FRACS)]
        # Balance token length (~3,400-3,900 tokens) across all 4 domains (Lean 4 blocks are 3 lines)
        domain_distractors = max(24, int(round(num_distractors * 0.72))) if domain == "lean_theorem" else num_distractors
        used_entities: set[str] = set()

        target_ent = f"{rng.choice(ENTITY_PREFIXES)}-{rng.choice(ENTITY_SUFFIXES)}-{rng.randint(100, 999)}"
        used_entities.add(target_ent)

        if domain == "audit_id":
            answer = _rand_code(rng)
            needle = (
                f"[AUDIT LOG #TARGET | Entity: {target_ent}] "
                f"Regional clearing batch reconciled across custody rails with latency 21ms; "
                f"Primary Settlement Verification Code: {answer} "
                f"(counterparty tier 1, status: CONFIRMED, review window Q4)."
            )
            question = f"What is the exact Primary Settlement Verification Code for Entity {target_ent}?"
        elif domain == "exact_amount":
            answer = _rand_amount(rng)
            needle = (
                f"[LEDGER ENTRY #TARGET | Project: {target_ent}] "
                f"Quarterly treasury roll-forward adjusted for FX basis spread 11 bps; "
                f"Approved Net Reconciliation Balance: {answer} USD "
                f"(reserve ratio 0.25, audit trail sealed)."
            )
            question = (
                f"What is the exact Approved Net Reconciliation Balance (including $ and cents) "
                f"for Project {target_ent}?"
            )
        elif domain == "lean_theorem":
            answer = _rand_lemma(rng)
            needle = (
                f"-- Lean 4 Formalization Log #TARGET | Module: {target_ent}\n"
                f"-- Verified lemma for {target_ent}: theorem {answer} (n : Nat) (h : n >= 7) : "
                f"Real.log (n : Real) <= (n : Real) := by linarith\n"
                f"-- Proof term checked by kernel in 240ms with zero sorry."
            )
            question = f"What is the exact Lean 4 theorem identifier verified for Module {target_ent}?"
        else:
            cluster = target_ent.lower()
            answer = _rand_hex(rng)
            needle = (
                f"[TELEMETRY #TARGET | Cluster: {cluster}] "
                f"Periodic attestation completed across 8 GPU workers; "
                f"Active Firmware Integrity Digest: {answer} "
                f"(HBM temp 58C, ECC errors: 0)."
            )
            question = f"What is the exact Active Firmware Integrity Digest for Cluster {cluster}?"

        fillers = [
            _make_filler_record(rng, j + 1, domain, used_entities)
            for j in range(domain_distractors)
        ]
        insert_idx = max(4, min(len(fillers) - 4, int(round(depth_frac * len(fillers)))))
        records = fillers[:insert_idx] + [needle] + fillers[insert_idx:]
        header = (
            "System Archive Document — Read all entries carefully. "
            "Each entry belongs to a distinct entity/project/module/cluster.\n\n"
        )
        footer = "\n\nEnd of Archive Document."
        document = header + "\n".join(records) + footer

        samples.append(
            NeedleSample(
                sample_id=i,
                domain=domain,
                depth_frac=depth_frac,
                entity_name=target_ent,
                needle_text=needle,
                question=question,
                answer=answer,
                document=document,
            )
        )
    return samples


# ---------------------------------------------------------------------------
# 2. Version-Agnostic DynamicCache Helpers & Two-Tier KV Codecs
# ---------------------------------------------------------------------------

def extract_kv_pairs(past_key_values: Any) -> list[tuple[torch.Tensor, torch.Tensor]]:
    """Extract [(K_l, V_l), ...] from HuggingFace DynamicCache across transformers 4.x/5.x."""
    if hasattr(past_key_values, "layers") and len(past_key_values.layers) > 0:
        first = past_key_values.layers[0]
        if hasattr(first, "keys") and hasattr(first, "values"):
            return [(layer.keys, layer.values) for layer in past_key_values.layers]
    if hasattr(past_key_values, "key_cache") and hasattr(past_key_values, "value_cache"):
        return list(zip(past_key_values.key_cache, past_key_values.value_cache))
    if isinstance(past_key_values, (tuple, list)):
        return [(k, v) for (k, v) in past_key_values]
    raise TypeError(f"Unsupported past_key_values type: {type(past_key_values)!r}")


def build_dynamic_cache(kv_pairs: list[tuple[torch.Tensor, torch.Tensor]]) -> Any:
    """Build a fresh HuggingFace DynamicCache from [(K_l, V_l), ...] without mutating inputs."""
    from transformers.cache_utils import DynamicCache

    cache = DynamicCache()
    for layer_idx, (k, v) in enumerate(kv_pairs):
        cache.update(k.clone(), v.clone(), layer_idx)
    return cache


def quantize_dequantize_asymmetric(
    x: torch.Tensor,
    bits: int = 2,
    group_size: int = 64,
) -> torch.Tensor:
    """Simulate exact per-group asymmetric k-bit quantization along the last dimension."""
    orig_dtype = x.dtype
    orig_shape = x.shape
    last_dim = orig_shape[-1]
    assert last_dim % group_size == 0, f"head_dim={last_dim} must be divisible by group_size={group_size}"

    xf = x.float().reshape(*orig_shape[:-1], last_dim // group_size, group_size)
    qmax = float((1 << bits) - 1)
    x_min = xf.amin(dim=-1, keepdim=True)
    x_max = xf.amax(dim=-1, keepdim=True)
    scale = (x_max - x_min).clamp(min=1e-6) / qmax
    q = torch.round((xf - x_min) / scale).clamp(0.0, qmax)
    deq = q * scale + x_min
    return deq.reshape(orig_shape).to(orig_dtype)


def pool_chunk_norm_preserved(
    k_chunk: torch.Tensor,
    v_chunk: torch.Tensor,
    stride: int,
) -> tuple[torch.Tensor, torch.Tensor]:
    """Compress a [B, H, L, D] block by Haar/mean pooling along L with norm preservation on K."""
    b, h, length, d = k_chunk.shape
    num_sub = math.ceil(length / stride)
    k_out = []
    v_out = []
    for s_idx in range(num_sub):
        st = s_idx * stride
        ed = min(length, st + stride)
        ks = k_chunk[:, :, st:ed, :].float()
        vs = v_chunk[:, :, st:ed, :].float()
        k_mean = ks.mean(dim=-2, keepdim=True)
        # Preserve average L2 norm so post-RoPE phase cancellation does not attenuate K logits.
        avg_norm = ks.norm(dim=-1, keepdim=True).mean(dim=-2, keepdim=True)
        cur_norm = k_mean.norm(dim=-1, keepdim=True).clamp(min=1e-6)
        k_scaled = k_mean * (avg_norm / cur_norm)
        v_mean = vs.mean(dim=-2, keepdim=True)
        k_out.append(k_scaled.to(k_chunk.dtype))
        v_out.append(v_mean.to(v_chunk.dtype))
    return torch.cat(k_out, dim=-2), torch.cat(v_out, dim=-2)


@dataclass
class TwoTierLayout:
    n_ctx: int
    sink_tokens: int
    local_tokens: int
    block_size: int
    num_blocks: int
    block_ranges: list[tuple[int, int]]  # exact token [start, end) in original context per block


def compute_layout(n_ctx: int, sink_tokens: int, local_tokens: int, block_size: int) -> TwoTierLayout:
    body_start = sink_tokens
    body_end = max(body_start, n_ctx - local_tokens)
    ranges: list[tuple[int, int]] = []
    pos = body_start
    while pos < body_end:
        nxt = min(body_end, pos + block_size)
        ranges.append((pos, nxt))
        pos = nxt
    return TwoTierLayout(
        n_ctx=n_ctx,
        sink_tokens=sink_tokens,
        local_tokens=local_tokens,
        block_size=block_size,
        num_blocks=len(ranges),
        block_ranges=ranges,
    )


def build_pool_tier1_kv(
    full_kv: list[tuple[torch.Tensor, torch.Tensor]],
    layout: TwoTierLayout,
    stride: int = 8,
) -> tuple[list[tuple[torch.Tensor, torch.Tensor]], list[tuple[int, int]]]:
    """Compress body blocks via time-space pooling; return compressed KV and slot ranges per block."""
    compressed_kv: list[tuple[torch.Tensor, torch.Tensor]] = []
    block_slot_ranges: list[tuple[int, int]] = []

    for layer_idx, (k_full, v_full) in enumerate(full_kv):
        k_parts = [k_full[:, :, : layout.sink_tokens, :]]
        v_parts = [v_full[:, :, : layout.sink_tokens, :]]
        cur_slot = layout.sink_tokens

        for (st, ed) in layout.block_ranges:
            kc, vc = pool_chunk_norm_preserved(k_full[:, :, st:ed, :], v_full[:, :, st:ed, :], stride)
            k_parts.append(kc)
            v_parts.append(vc)
            if layer_idx == 0:
                block_slot_ranges.append((cur_slot, cur_slot + kc.shape[-2]))
            cur_slot += kc.shape[-2]

        body_end = layout.n_ctx - layout.local_tokens
        if layout.local_tokens > 0:
            k_parts.append(k_full[:, :, body_end:, :])
            v_parts.append(v_full[:, :, body_end:, :])

        compressed_kv.append((torch.cat(k_parts, dim=-2), torch.cat(v_parts, dim=-2)))

    return compressed_kv, block_slot_ranges


def build_pool_loop2_kv(
    full_kv: list[tuple[torch.Tensor, torch.Tensor]],
    pool_tier1_kv: list[tuple[torch.Tensor, torch.Tensor]],
    layout: TwoTierLayout,
    block_slot_ranges: list[tuple[int, int]],
    selected_blocks: set[int],
) -> list[tuple[torch.Tensor, torch.Tensor]]:
    """Splice exact FP16 Tier-2 KV ONLY for selected Top-k blocks; keep all other blocks pooled."""
    spliced_kv: list[tuple[torch.Tensor, torch.Tensor]] = []
    body_end = layout.n_ctx - layout.local_tokens

    for (k_full, v_full), (k_t1, v_t1) in zip(full_kv, pool_tier1_kv):
        k_parts = [k_full[:, :, : layout.sink_tokens, :]]
        v_parts = [v_full[:, :, : layout.sink_tokens, :]]

        for b_idx, ((orig_st, orig_ed), (t1_st, t1_ed)) in enumerate(
            zip(layout.block_ranges, block_slot_ranges)
        ):
            if b_idx in selected_blocks:
                k_parts.append(k_full[:, :, orig_st:orig_ed, :])
                v_parts.append(v_full[:, :, orig_st:orig_ed, :])
            else:
                k_parts.append(k_t1[:, :, t1_st:t1_ed, :])
                v_parts.append(v_t1[:, :, t1_st:t1_ed, :])

        if layout.local_tokens > 0:
            k_parts.append(k_full[:, :, body_end:, :])
            v_parts.append(v_full[:, :, body_end:, :])

        spliced_kv.append((torch.cat(k_parts, dim=-2), torch.cat(v_parts, dim=-2)))

    return spliced_kv


def build_quant_tier1_kv(
    full_kv: list[tuple[torch.Tensor, torch.Tensor]],
    layout: TwoTierLayout,
    k_bits: int = 4,
    v_bits: int = 2,
    group_size: int = 64,
) -> list[tuple[torch.Tensor, torch.Tensor]]:
    """Asymmetric k-bit Keys / v-bit Values per-group quantization; keep sink & local exact."""
    quant_kv: list[tuple[torch.Tensor, torch.Tensor]] = []
    body_start = layout.sink_tokens
    body_end = layout.n_ctx - layout.local_tokens

    for k_full, v_full in full_kv:
        k_q = k_full.clone()
        v_q = v_full.clone()
        k_q[:, :, body_start:body_end, :] = quantize_dequantize_asymmetric(
            k_full[:, :, body_start:body_end, :], bits=k_bits, group_size=group_size
        )
        v_q[:, :, body_start:body_end, :] = quantize_dequantize_asymmetric(
            v_full[:, :, body_start:body_end, :], bits=v_bits, group_size=group_size
        )
        quant_kv.append((k_q, v_q))
    return quant_kv


def build_quant_loop2_kv(
    full_kv: list[tuple[torch.Tensor, torch.Tensor]],
    quant_tier1_kv: list[tuple[torch.Tensor, torch.Tensor]],
    layout: TwoTierLayout,
    selected_blocks: set[int],
) -> list[tuple[torch.Tensor, torch.Tensor]]:
    """Restore exact FP16 Tier-2 KV ONLY for selected Top-k blocks; keep all others quantized."""
    restored_kv: list[tuple[torch.Tensor, torch.Tensor]] = []
    for (k_full, v_full), (k_q, v_q) in zip(full_kv, quant_tier1_kv):
        k_out = k_q.clone()
        v_out = v_q.clone()
        for b_idx in selected_blocks:
            st, ed = layout.block_ranges[b_idx]
            k_out[:, :, st:ed, :] = k_full[:, :, st:ed, :]
            v_out[:, :, st:ed, :] = v_full[:, :, st:ed, :]
        restored_kv.append((k_out, v_out))
    return restored_kv


def score_blocks_from_attentions(
    attentions: tuple[torch.Tensor, ...],
    block_slot_ranges: list[tuple[int, int]],
    top_heads: int = 4,
    layer_start_frac: float = 0.33,
    layer_end_frac: float = 0.85,
    differential: bool = False,
) -> list[float]:
    """Unsupervised Loop-1 block salience scoring from real Q*K softmax attention maps.

    When `differential=True`, subtracts the query-prefix baseline (`att[:, 0, :]`,
    before the entity/question is read) from the final answer-predicting token
    (`att[:, -1, :]`) via ReLU, canceling query-independent attention-sink spillover
    without hardcoded position exclusions or labels.
    """
    num_layers = len(attentions)
    l_start = max(0, int(round(num_layers * layer_start_frac)))
    l_end = min(num_layers, max(l_start + 1, int(round(num_layers * layer_end_frac))))
    num_blocks = len(block_slot_ranges)
    scores = torch.zeros(num_blocks, dtype=torch.float32)

    for layer_idx in range(l_start, l_end):
        # att shape: [1, H, q_len, kv_len]
        att = attentions[layer_idx][0].float()
        if differential and att.shape[1] >= 2:
            # Query token 0 ("Question:") captures query-independent sinks; last token queries the needle.
            att_h = F.relu(att[:, -1, :] - att[:, 0, :])
        else:
            att_h = att[:, -1, :] + 0.2 * att.mean(dim=1)
        block_mass = torch.zeros((att_h.shape[0], num_blocks), dtype=torch.float32, device=att_h.device)
        for b_idx, (st, ed) in enumerate(block_slot_ranges):
            block_mass[:, b_idx] = att_h[:, st:ed].sum(dim=-1)
        # Keep top retrieval heads per block so sink/syntax heads do not drown retrieval heads.
        k_h = min(top_heads, block_mass.shape[0])
        top_vals, _ = torch.topk(block_mass, k=k_h, dim=0)
        scores += top_vals.mean(dim=0).cpu()

    return scores.tolist()


def select_topk_blocks(scores: list[float], top_k: int, halo_expand: bool = False) -> list[int]:
    """Return top-k block indices sorted by descending salience score.

    When `halo_expand=True`, greedily expands each top anchor block `b` with its
    immediate forward/backward boundary neighbors (`b+1`, `b-1`) while strictly
    capping total selected blocks at `top_k` (zero extra KV budget).
    """
    n = len(scores)
    k = min(top_k, n)
    ranked = sorted(range(n), key=lambda idx: scores[idx], reverse=True)
    if not halo_expand:
        return ranked[:k]

    selected: list[int] = []
    seen: set[int] = set()
    for b in ranked:
        # Add anchor b, then its immediate forward neighbor b+1 (catches entity->value splits),
        # then b-1 if budget allows.
        for cand in (b, b + 1, b - 1):
            if 0 <= cand < n and cand not in seen:
                selected.append(cand)
                seen.add(cand)
                if len(selected) >= k:
                    return selected
    return selected


def compute_active_kv_compression_pool(
    n_ctx: int,
    active_kv_len: int,
) -> float:
    """Exact active KV token/byte compression ratio for FP16 Pool codecs."""
    return float(n_ctx) / max(1.0, float(active_kv_len))


def compute_active_kv_compression_quant(
    layout: TwoTierLayout,
    num_exact_blocks: int,
    k_bits: int = 4,
    v_bits: int = 2,
    group_size: int = 64,
) -> float:
    """Exact active KV byte compression ratio for asymmetric K/V quantization + FP16 Top-k blocks."""
    fp16_bytes_per_elem = 2.0
    # Asymmetric quantization: bits per value + 2 FP16 params (min, scale = 32 bits) per group_size.
    k_bytes = (k_bits + 32.0 / group_size) / 8.0
    v_bytes = (v_bits + 32.0 / group_size) / 8.0
    quant_bytes_per_elem = 0.5 * (k_bytes + v_bytes)
    exact_tokens = layout.sink_tokens + layout.local_tokens + min(
        layout.n_ctx - layout.sink_tokens - layout.local_tokens,
        num_exact_blocks * layout.block_size,
    )
    quant_tokens = max(0, layout.n_ctx - exact_tokens)
    full_units = layout.n_ctx * fp16_bytes_per_elem
    active_units = exact_tokens * fp16_bytes_per_elem + quant_tokens * quant_bytes_per_elem
    return full_units / max(1e-6, active_units)


# ---------------------------------------------------------------------------
# 3. Exact RoPE-Preserving Greedy Generation & Answer NLL Evaluation
# ---------------------------------------------------------------------------

def set_attn_impl(model: Any, impl: str) -> None:
    """Switch HuggingFace attention implementation cleanly between sdpa and eager."""
    if hasattr(model, "set_attn_implementation"):
        try:
            model.set_attn_implementation(impl)
            return
        except Exception:
            pass
    model.config._attn_implementation = impl
    for module in model.modules():
        if hasattr(module, "config") and hasattr(module.config, "_attn_implementation"):
            module.config._attn_implementation = impl


@torch.no_grad()
def chunked_prefill_kv(
    model: Any,
    ctx_tensor: torch.Tensor,
    chunk_size: int = 1024,
) -> list[tuple[torch.Tensor, torch.Tensor]]:
    """Prefill long context in chunks so Turing/T4 SDPA never allocates an O(N^2) attention matrix."""
    set_attn_impl(model, "sdpa")
    past = None
    seq_len = ctx_tensor.shape[1]
    for st in range(0, seq_len, chunk_size):
        chunk = ctx_tensor[:, st : st + chunk_size]
        out = model(input_ids=chunk, past_key_values=past, use_cache=True, output_attentions=False)
        past = out.past_key_values
    return extract_kv_pairs(past)


@torch.no_grad()
def run_query_and_decode(
    model: Any,
    tokenizer: Any,
    kv_pairs: list[tuple[torch.Tensor, torch.Tensor]],
    query_ids: torch.Tensor,
    answer_ids: torch.Tensor,
    n_ctx_orig: int,
    max_new_tokens: int = 20,
    need_attentions: bool = False,
) -> dict[str, Any]:
    """Run query pass + greedy generation + exact answer teacher-forcing NLL on a given KV cache.

    Explicitly passes global `position_ids` starting at `n_ctx_orig` so RoPE relative
    distances remain 100% faithful even when the KV cache length is compressed.
    """
    device = query_ids.device
    q_len = query_ids.shape[1]
    cache_len = kv_pairs[0][0].shape[-2]

    if torch.cuda.is_available():
        torch.cuda.synchronize()
    t0 = time.perf_counter()

    # 1. Query forward pass (optionally capturing eager attention maps for Loop 1)
    if need_attentions:
        set_attn_impl(model, "eager")
    else:
        set_attn_impl(model, "sdpa")

    cache = build_dynamic_cache(kv_pairs)
    q_pos = torch.arange(n_ctx_orig, n_ctx_orig + q_len, device=device, dtype=torch.long).unsqueeze(0)
    q_cache_pos = torch.arange(cache_len, cache_len + q_len, device=device, dtype=torch.long)

    out = model(
        input_ids=query_ids,
        past_key_values=cache,
        position_ids=q_pos,
        cache_position=q_cache_pos,
        use_cache=True,
        output_attentions=need_attentions,
    )
    attentions = out.attentions if need_attentions else None

    if need_attentions:
        # Switch back to SDPA for fast decoding
        set_attn_impl(model, "sdpa")

    # 2. Compute exact teacher-forcing answer NLL on a clean copy of the post-query cache
    ans_nll = float("nan")
    if answer_ids.numel() > 0:
        a_len = answer_ids.shape[1]
        # First answer token is predicted by the last query logit
        first_logits = out.logits[:, -1:, :].float()
        if a_len == 1:
            ans_nll = float(
                F.cross_entropy(first_logits.reshape(-1, first_logits.shape[-1]), answer_ids.reshape(-1)).item()
            )
        else:
            # Feed answer[:-1] using a cloned cache so greedy generation stays isolated
            post_q_kv = extract_kv_pairs(out.past_key_values)
            nll_cache = build_dynamic_cache(post_q_kv)
            post_q_len = post_q_kv[0][0].shape[-2]
            ans_in = answer_ids[:, :-1]
            a_pos = torch.arange(
                n_ctx_orig + q_len, n_ctx_orig + q_len + ans_in.shape[1], device=device, dtype=torch.long
            ).unsqueeze(0)
            a_cpos = torch.arange(post_q_len, post_q_len + ans_in.shape[1], device=device, dtype=torch.long)
            a_out = model(
                input_ids=ans_in,
                past_key_values=nll_cache,
                position_ids=a_pos,
                cache_position=a_cpos,
                use_cache=False,
                output_attentions=False,
            )
            all_logits = torch.cat([first_logits, a_out.logits.float()], dim=1)
            ans_nll = float(
                F.cross_entropy(all_logits.reshape(-1, all_logits.shape[-1]), answer_ids.reshape(-1)).item()
            )

    # 3. Deterministic greedy decoding
    gen_tokens: list[int] = []
    next_tok = torch.argmax(out.logits[:, -1, :], dim=-1, keepdim=True)
    cur_cache = out.past_key_values
    eos_ids = {tokenizer.eos_token_id}
    im_end = tokenizer.convert_tokens_to_ids("<|im_end|>")
    if isinstance(im_end, int) and im_end >= 0:
        eos_ids.add(im_end)

    for step in range(max_new_tokens):
        tok_id = int(next_tok.item())
        if tok_id in eos_ids:
            break
        gen_tokens.append(tok_id)
        cur_cache_len = extract_kv_pairs(cur_cache)[0][0].shape[-2]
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
        next_tok = torch.argmax(step_out.logits[:, -1, :], dim=-1, keepdim=True)

    if torch.cuda.is_available():
        torch.cuda.synchronize()
    latency_ms = (time.perf_counter() - t0) * 1000.0

    pred_text = tokenizer.decode(gen_tokens, skip_special_tokens=True).strip()
    return {
        "pred_text": pred_text,
        "answer_nll": ans_nll,
        "latency_ms": latency_ms,
        "attentions": attentions,
        "cache_len": cache_len,
    }


def normalize_answer(text: str) -> str:
    s = text.strip().splitlines()[0].strip() if text.strip() else ""
    s = s.strip("`\"' .,;:")
    return s


def compute_exact_and_char_f1(pred: str, gold: str) -> tuple[float, float]:
    p_norm = normalize_answer(pred)
    g_norm = normalize_answer(gold)
    # Exact match if gold appears verbatim as the extracted value (handles brief prefixes cleanly)
    em = 1.0 if (g_norm == p_norm or g_norm in p_norm) else 0.0
    # Character-level F1 (strict bag-of-chars / LCS-like overlap for partial digit corruption)
    if not p_norm or not g_norm:
        return em, 0.0
    # Pick closest substring token if model output a short sentence
    tokens = re.findall(r"[A-Za-z0-9_$.,-]+", p_norm)
    best_cand = p_norm
    if tokens:
        best_cand = max(tokens, key=lambda t: _char_f1(t, g_norm))
    return em, max(_char_f1(p_norm, g_norm), _char_f1(best_cand, g_norm))


def _char_f1(a: str, b: str) -> float:
    from collections import Counter

    ca = Counter(a)
    cb = Counter(b)
    overlap = sum((ca & cb).values())
    if overlap == 0:
        return 0.0
    prec = overlap / len(a)
    rec = overlap / len(b)
    return 2.0 * prec * rec / (prec + rec)


def find_needle_blocks(
    context_ids: list[int],
    tokenizer: Any,
    needle_text: str,
    answer_text: str,
    layout: TwoTierLayout,
) -> list[int]:
    """Post-hoc diagnostic ONLY: find which compressed body blocks contain the needle answer."""
    candidates = [
        tokenizer.encode(f" {answer_text}", add_special_tokens=False),
        tokenizer.encode(answer_text, add_special_tokens=False),
        tokenizer.encode(needle_text, add_special_tokens=False),
    ]
    n = len(context_ids)
    hit_span: tuple[int, int] | None = None
    for cand in candidates:
        core = cand[1:-1] if len(cand) >= 4 else cand
        m = len(core)
        if m == 0:
            continue
        for i in range(n - m + 1):
            if context_ids[i : i + m] == core:
                hit_span = (i, i + m)
                break
        if hit_span is not None:
            break
    if hit_span is None:
        return []
    st_tok, ed_tok = hit_span
    blocks = []
    for b_idx, (bst, bed) in enumerate(layout.block_ranges):
        if max(st_tok, bst) < min(ed_tok, bed):
            blocks.append(b_idx)
    return blocks


# ---------------------------------------------------------------------------
# 4. Self-Test (Local Unit Test with Synthetic KV Tensors — Zero GPU Needed)
# ---------------------------------------------------------------------------

def run_unit_test() -> None:
    torch.manual_seed(0)
    n_ctx = 3840
    sink, local, block_size, stride, top_k = 8, 32, 32, 8, 8
    layout = compute_layout(n_ctx, sink, local, block_size)
    assert layout.num_blocks == math.ceil((n_ctx - sink - local) / block_size)

    # Synthetic 4-layer KV cache [1, 8, n_ctx, 128]
    full_kv = [
        (torch.randn(1, 8, n_ctx, 128, dtype=torch.float16), torch.randn(1, 8, n_ctx, 128, dtype=torch.float16))
        for _ in range(4)
    ]

    # 1. Pool-8x Tier-1 & Loop-2 splicing
    pool_t1, slot_ranges = build_pool_tier1_kv(full_kv, layout, stride=stride)
    assert len(slot_ranges) == layout.num_blocks
    t1_len = pool_t1[0][0].shape[-2]
    pool_comp_t1 = compute_active_kv_compression_pool(n_ctx, t1_len)
    assert pool_comp_t1 > 7.0, f"Expected >7x Pool-8x compression, got {pool_comp_t1:.2f}x"

    # Synthetic attention spike on block 42
    attentions = []
    for _ in range(4):
        att = torch.full((1, 16, 12, t1_len), 1e-4)
        s0, s1 = slot_ranges[42]
        att[:, :4, :, s0:s1] = 0.20
        att = att / att.sum(dim=-1, keepdim=True)
        attentions.append(att)

    scores = score_blocks_from_attentions(tuple(attentions), slot_ranges, top_heads=4, layer_start_frac=0.0, layer_end_frac=1.0)
    top_blocks = select_topk_blocks(scores, top_k=top_k)
    assert top_blocks[0] == 42, f"Expected block 42 ranked #1, got {top_blocks[0]}"

    pool_l2 = build_pool_loop2_kv(full_kv, pool_t1, layout, slot_ranges, set(top_blocks))
    l2_len = pool_l2[0][0].shape[-2]
    pool_comp_l2 = compute_active_kv_compression_pool(n_ctx, l2_len)
    assert pool_comp_l2 > 4.5, f"Expected >4.5x Pool-8x Loop-2 compression, got {pool_comp_l2:.2f}x"

    # 2. K4V2-g64 Tier-1 & Loop-2 restoration
    k4v2_t1 = build_quant_tier1_kv(full_kv, layout, k_bits=4, v_bits=2, group_size=64)
    k4v2_l2 = build_quant_loop2_kv(full_kv, k4v2_t1, layout, set(top_blocks))
    # Verify selected block 42 is bit-exact FP16 while unselected block 10 stays quantized
    st42, ed42 = layout.block_ranges[42]
    st10, ed10 = layout.block_ranges[10]
    assert torch.equal(k4v2_l2[0][0][:, :, st42:ed42, :], full_kv[0][0][:, :, st42:ed42, :])
    assert not torch.equal(k4v2_l2[0][0][:, :, st10:ed10, :], full_kv[0][0][:, :, st10:ed10, :])

    k4v2_comp_t1 = compute_active_kv_compression_quant(layout, num_exact_blocks=0, k_bits=4, v_bits=2, group_size=64)
    k4v2_comp_l2 = compute_active_kv_compression_quant(layout, num_exact_blocks=top_k, k_bits=4, v_bits=2, group_size=64)
    assert k4v2_comp_t1 > 4.2 and k4v2_comp_l2 > 3.5

    # 3. Benchmark generator sanity check
    samples = build_benchmark(num_samples=24, num_distractors=56, seed=3407)
    assert len(samples) == 24
    assert all(s.answer in s.document for s in samples)

    print(
        f"TWO_TIER_KV_UNIT_TEST_PASSED "
        f"| pool_t1={pool_comp_t1:.2f}x pool_l2={pool_comp_l2:.2f}x "
        f"| k4v2_t1={k4v2_comp_t1:.2f}x k4v2_l2={k4v2_comp_l2:.2f}x "
        f"| top1_block={top_blocks[0]}"
    )


# ---------------------------------------------------------------------------
# 5. Main Real-LLM Benchmark Runner
# ---------------------------------------------------------------------------

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Run 2: Two-Tier KV Compression + Loop-2 Benchmark")
    p.add_argument("--unit-test", action="store_true", help="Run fast CPU unit test and exit.")
    p.add_argument("--model-id", default="unsloth/Qwen3-4B-unsloth-bnb-4bit")
    p.add_argument("--num-samples", type=int, default=24)
    p.add_argument("--num-distractors", type=int, default=56)
    p.add_argument("--prefill-chunk-size", type=int, default=1024)
    p.add_argument("--sink-tokens", type=int, default=32)
    p.add_argument("--local-tokens", type=int, default=32)
    p.add_argument("--block-size", type=int, default=32)
    p.add_argument("--pool-stride", type=int, default=8)
    p.add_argument("--quant-k-bits", type=int, default=4)
    p.add_argument("--quant-v-bits", type=int, default=2)
    p.add_argument("--quant-group-size", type=int, default=64)
    p.add_argument("--top-k", type=int, default=8)
    p.add_argument("--top-heads", type=int, default=4)
    p.add_argument("--max-new-tokens", type=int, default=20)
    p.add_argument("--skip-quant", action="store_true", help="Skip K4V2 methods (run Full + Pool-8x + Diff-Halo only).")
    p.add_argument("--seed", type=int, default=3407)
    p.add_argument("--output-json", default="/content/outputs/run2_two_tier_kv_results.json")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    if args.unit_test:
        run_unit_test()
        return

    os.environ.setdefault("HF_XET_HIGH_PERFORMANCE", "1")
    from transformers import AutoModelForCausalLM, AutoTokenizer

    print(f"[run2] Loading model={args.model_id} ...", flush=True)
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
    print(f"[run2] Loaded in {time.perf_counter() - t_load:.1f}s on {device}", flush=True)

    samples = build_benchmark(
        num_samples=args.num_samples,
        num_distractors=args.num_distractors,
        seed=args.seed,
    )

    methods = [
        "full_fp16",
        "pool8_tier1",
        "pool8_random_k",
        "pool8_loop2",
        "pool8_loop2_diff_halo",
    ]
    if not args.skip_quant:
        methods.extend(["k4v2_tier1", "k4v2_random_k", "k4v2_loop2"])
    agg: dict[str, dict[str, list[float]]] = {
        m: {"em": [], "f1": [], "nll": [], "comp": [], "latency_ms": []} for m in methods
    }
    pool8_hit_list: list[float] = []
    pool8_dh_hit_list: list[float] = []
    k4v2_hit_list: list[float] = []
    ctx_lens: list[int] = []
    per_sample_records: list[dict[str, Any]] = []

    ctrl_rng = random.Random(args.seed + 999)

    for s in samples:
        # Format cleanly with Qwen3 chat template (non-thinking direct extraction mode)
        system_msg = (
            "You are a precise data extraction assistant. "
            "Reply with ONLY the exact requested code, amount, theorem identifier, or hex digest "
            "from the document—no explanation, no extra words."
        )
        # Split context vs query at the exact boundary so prefill KV covers ONLY the document
        ctx_prompt = (
            f"<|im_start|>system\n{system_msg}<|im_end|>\n"
            f"<|im_start|>user\n{s.document}\n\n"
        )
        query_prompt = (
            f"Question: {s.question}\n"
            f"Answer with ONLY the exact value.<|im_end|>\n"
            f"<|im_start|>assistant\n<think>\n\n</think>\n\n"
        )

        ctx_ids = tokenizer.encode(ctx_prompt, add_special_tokens=False)
        qry_ids = tokenizer.encode(query_prompt, add_special_tokens=False)
        ans_ids = tokenizer.encode(s.answer, add_special_tokens=False)

        n_ctx = len(ctx_ids)
        ctx_lens.append(n_ctx)
        layout = compute_layout(n_ctx, args.sink_tokens, args.local_tokens, args.block_size)
        gold_blocks = find_needle_blocks(ctx_ids, tokenizer, s.needle_text, s.answer, layout)

        ctx_tensor = torch.tensor([ctx_ids], device=device, dtype=torch.long)
        qry_tensor = torch.tensor([qry_ids], device=device, dtype=torch.long)
        ans_tensor = torch.tensor([ans_ids], device=device, dtype=torch.long)

        # Chunked prefill so Turing/T4 never hits O(N^2) math-SDPA OOM
        full_kv = chunked_prefill_kv(model, ctx_tensor, chunk_size=args.prefill_chunk_size)

        # Build Tier-1 caches
        pool_t1, pool_slot_ranges = build_pool_tier1_kv(full_kv, layout, stride=args.pool_stride)
        k4v2_t1 = None
        if not args.skip_quant:
            k4v2_t1 = build_quant_tier1_kv(
                full_kv,
                layout,
                k_bits=args.quant_k_bits,
                v_bits=args.quant_v_bits,
                group_size=args.quant_group_size,
            )
        k4v2_slot_ranges = layout.block_ranges

        # Random matched-budget control blocks (deterministic per sample)
        rand_blocks = set(ctrl_rng.sample(range(layout.num_blocks), k=min(args.top_k, layout.num_blocks)))

        sample_out: dict[str, Any] = {
            "sample_id": s.sample_id,
            "domain": s.domain,
            "depth_frac": s.depth_frac,
            "n_ctx": n_ctx,
            "num_blocks": layout.num_blocks,
            "gold_blocks": gold_blocks,
            "gold_answer": s.answer,
            "methods": {},
        }

        # 1. Full FP16 KV (Oracle Upper Bound)
        r_full = run_query_and_decode(
            model, tokenizer, full_kv, qry_tensor, ans_tensor, n_ctx, args.max_new_tokens, need_attentions=False
        )
        # 2. Pool-8x Tier-1 (Loop 1 -> captures attention salience for BOTH Vanilla & Diff-Halo Loop 2!)
        r_p1 = run_query_and_decode(
            model, tokenizer, pool_t1, qry_tensor, ans_tensor, n_ctx, args.max_new_tokens, need_attentions=True
        )
        p1_scores = score_blocks_from_attentions(
            r_p1["attentions"], pool_slot_ranges, top_heads=args.top_heads, differential=False
        )
        p1_topk = select_topk_blocks(p1_scores, args.top_k, halo_expand=False)
        p1_hit = 1.0 if all(b in p1_topk for b in gold_blocks) and len(gold_blocks) > 0 else 0.0
        pool8_hit_list.append(p1_hit)

        p1_diff_scores = score_blocks_from_attentions(
            r_p1["attentions"], pool_slot_ranges, top_heads=args.top_heads, differential=True
        )
        p1_dh_topk = select_topk_blocks(p1_diff_scores, args.top_k, halo_expand=True)
        p1_dh_hit = 1.0 if all(b in p1_dh_topk for b in gold_blocks) and len(gold_blocks) > 0 else 0.0
        pool8_dh_hit_list.append(p1_dh_hit)
        del r_p1["attentions"]

        # 3. Pool-8x + Random Top-k (Matched-budget control)
        pool_rand_kv = build_pool_loop2_kv(full_kv, pool_t1, layout, pool_slot_ranges, rand_blocks)
        r_prand = run_query_and_decode(
            model, tokenizer, pool_rand_kv, qry_tensor, ans_tensor, n_ctx, args.max_new_tokens, need_attentions=False
        )
        del pool_rand_kv

        # 4. Pool-8x + Loop-2 Vanilla Top-k
        pool_l2_kv = build_pool_loop2_kv(full_kv, pool_t1, layout, pool_slot_ranges, set(p1_topk))
        r_pl2 = run_query_and_decode(
            model, tokenizer, pool_l2_kv, qry_tensor, ans_tensor, n_ctx, args.max_new_tokens, need_attentions=False
        )
        r_pl2["latency_ms_e2e"] = r_p1["latency_ms"] + r_pl2["latency_ms"]
        del pool_l2_kv

        # 5. Pool-8x + Loop-2 Differential Attention + Boundary Halo (EXACT same k=8 budget!)
        pool_dh_kv = build_pool_loop2_kv(full_kv, pool_t1, layout, pool_slot_ranges, set(p1_dh_topk))
        r_pdh = run_query_and_decode(
            model, tokenizer, pool_dh_kv, qry_tensor, ans_tensor, n_ctx, args.max_new_tokens, need_attentions=False
        )
        r_pdh["latency_ms_e2e"] = r_p1["latency_ms"] + r_pdh["latency_ms"]
        del pool_dh_kv

        comp_map = {
            "full_fp16": 1.0,
            "pool8_tier1": compute_active_kv_compression_pool(n_ctx, r_p1["cache_len"]),
            "pool8_random_k": compute_active_kv_compression_pool(n_ctx, r_prand["cache_len"]),
            "pool8_loop2": compute_active_kv_compression_pool(n_ctx, r_pl2["cache_len"]),
            "pool8_loop2_diff_halo": compute_active_kv_compression_pool(n_ctx, r_pdh["cache_len"]),
        }
        res_map = {
            "full_fp16": r_full,
            "pool8_tier1": r_p1,
            "pool8_random_k": r_prand,
            "pool8_loop2": r_pl2,
            "pool8_loop2_diff_halo": r_pdh,
        }

        q1_topk: list[int] = []
        q1_hit = 0.0
        if not args.skip_quant and k4v2_t1 is not None:
            r_q1 = run_query_and_decode(
                model, tokenizer, k4v2_t1, qry_tensor, ans_tensor, n_ctx, args.max_new_tokens, need_attentions=True
            )
            q1_scores = score_blocks_from_attentions(
                r_q1["attentions"], k4v2_slot_ranges, top_heads=args.top_heads, differential=False
            )
            q1_topk = select_topk_blocks(q1_scores, args.top_k, halo_expand=False)
            q1_hit = 1.0 if all(b in q1_topk for b in gold_blocks) and len(gold_blocks) > 0 else 0.0
            k4v2_hit_list.append(q1_hit)
            del r_q1["attentions"]

            q_rand_kv = build_quant_loop2_kv(full_kv, k4v2_t1, layout, rand_blocks)
            r_qrand = run_query_and_decode(
                model, tokenizer, q_rand_kv, qry_tensor, ans_tensor, n_ctx, args.max_new_tokens, need_attentions=False
            )
            del q_rand_kv

            q_l2_kv = build_quant_loop2_kv(full_kv, k4v2_t1, layout, set(q1_topk))
            r_ql2 = run_query_and_decode(
                model, tokenizer, q_l2_kv, qry_tensor, ans_tensor, n_ctx, args.max_new_tokens, need_attentions=False
            )
            r_ql2["latency_ms_e2e"] = r_q1["latency_ms"] + r_ql2["latency_ms"]
            del q_l2_kv

            comp_map.update({
                "k4v2_tier1": compute_active_kv_compression_quant(
                    layout, 0, args.quant_k_bits, args.quant_v_bits, args.quant_group_size
                ),
                "k4v2_random_k": compute_active_kv_compression_quant(
                    layout, len(rand_blocks), args.quant_k_bits, args.quant_v_bits, args.quant_group_size
                ),
                "k4v2_loop2": compute_active_kv_compression_quant(
                    layout, len(q1_topk), args.quant_k_bits, args.quant_v_bits, args.quant_group_size
                ),
            })
            res_map.update({
                "k4v2_tier1": r_q1,
                "k4v2_random_k": r_qrand,
                "k4v2_loop2": r_ql2,
            })

        for m in methods:
            r = res_map[m]
            em, f1 = compute_exact_and_char_f1(r["pred_text"], s.answer)
            agg[m]["em"].append(em)
            agg[m]["f1"].append(f1)
            agg[m]["nll"].append(r["answer_nll"])
            agg[m]["comp"].append(comp_map[m])
            agg[m]["latency_ms"].append(r["latency_ms"])
            sample_out["methods"][m] = {
                "pred": r["pred_text"],
                "em": em,
                "f1": round(f1, 4),
                "nll": round(r["answer_nll"], 4),
                "comp_x": round(comp_map[m], 3),
                "latency_ms": round(r["latency_ms"], 1),
            }

        sample_out["pool8_topk"] = p1_topk
        sample_out["pool8_loop1_full_hit"] = p1_hit
        sample_out["pool8_diff_halo_topk"] = p1_dh_topk
        sample_out["pool8_diff_halo_full_hit"] = p1_dh_hit
        if not args.skip_quant:
            sample_out["k4v2_topk"] = q1_topk
            sample_out["k4v2_loop1_full_hit"] = q1_hit
        per_sample_records.append(sample_out)

        print(
            f"[run2] #{s.sample_id:02d} ({s.domain:12s} d={s.depth_frac:.2f} ctx={n_ctx}) "
            f"gold={s.answer} | "
            f"Full={int(sample_out['methods']['full_fp16']['em'])} "
            f"P8_T1={int(sample_out['methods']['pool8_tier1']['em'])} "
            f"P8_Rand={int(sample_out['methods']['pool8_random_k']['em'])} "
            f"P8_L2={int(sample_out['methods']['pool8_loop2']['em'])}(fullhit={int(p1_hit)}) "
            f"P8_DiffHalo={int(sample_out['methods']['pool8_loop2_diff_halo']['em'])}(fullhit={int(p1_dh_hit)})",
            flush=True,
        )

        del full_kv, pool_t1, k4v2_t1
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()

    summary: dict[str, Any] = {
        "config": vars(args),
        "gpu": torch.cuda.get_device_name(0) if torch.cuda.is_available() else "cpu",
        "peak_vram_gb": round(torch.cuda.max_memory_allocated() / 1e9, 2) if torch.cuda.is_available() else 0.0,
        "avg_ctx_tokens": round(sum(ctx_lens) / max(1, len(ctx_lens)), 1),
        "loop1_full_span_hit_rate": {
            "pool8_vanilla_pct": round(100.0 * sum(pool8_hit_list) / max(1, len(pool8_hit_list)), 2),
            "pool8_diff_halo_pct": round(100.0 * sum(pool8_dh_hit_list) / max(1, len(pool8_dh_hit_list)), 2),
            "k4v2_vanilla_pct": round(100.0 * sum(k4v2_hit_list) / max(1, len(k4v2_hit_list)), 2) if k4v2_hit_list else None,
        },
        "methods": {},
        "by_depth": {},
        "by_domain": {},
        "samples": per_sample_records,
    }

    print("\n================ RUN 2 SUMMARY ================", flush=True)
    print(
        f"Avg ctx={summary['avg_ctx_tokens']} tok | Peak VRAM={summary['peak_vram_gb']} GB | "
        f"Loop-1 Full-Span Top-{args.top_k} Hit Rate: "
        f"Vanilla={summary['loop1_full_span_hit_rate']['pool8_vanilla_pct']:.1f}%, "
        f"Diff-Halo={summary['loop1_full_span_hit_rate']['pool8_diff_halo_pct']:.1f}%",
        flush=True,
    )
    for m in methods:
        n = len(agg[m]["em"])
        em_pct = 100.0 * sum(agg[m]["em"]) / n
        f1_pct = 100.0 * sum(agg[m]["f1"]) / n
        avg_nll = sum(agg[m]["nll"]) / n
        avg_comp = sum(agg[m]["comp"]) / n
        avg_lat = sum(agg[m]["latency_ms"]) / n
        summary["methods"][m] = {
            "exact_match_pct": round(em_pct, 2),
            "char_f1_pct": round(f1_pct, 2),
            "answer_nll": round(avg_nll, 4),
            "answer_ppl": round(math.exp(min(20.0, avg_nll)), 4),
            "active_kv_compression_x": round(avg_comp, 2),
            "avg_decode_latency_ms": round(avg_lat, 1),
        }
        print(
            f"  {m:16s} | EM={em_pct:6.2f}% | F1={f1_pct:6.2f}% | "
            f"AnsNLL={avg_nll:6.4f} | ActiveKV={avg_comp:4.2f}x | Lat={avg_lat:6.1f}ms",
            flush=True,
        )

    # Breakdown by depth & domain
    for d in DEPTH_FRACS:
        sub = [r for r in per_sample_records if abs(r["depth_frac"] - d) < 1e-6]
        if sub:
            summary["by_depth"][f"{int(round(d * 100))}%"] = {
                m: round(100.0 * sum(r["methods"][m]["em"] for r in sub) / len(sub), 1)
                for m in methods
            }
    for dom in DOMAINS:
        sub = [r for r in per_sample_records if r["domain"] == dom]
        if sub:
            summary["by_domain"][dom] = {
                m: round(100.0 * sum(r["methods"][m]["em"] for r in sub) / len(sub), 1)
                for m in methods
            }

    out_path = Path(args.output_json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[run2] Saved full JSON results to {out_path}", flush=True)


if __name__ == "__main__":
    main()
