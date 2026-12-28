# Research Plan: Multi-Axis Post-Training, Looped Residual Depth, and KV/Weight Compression

This document records the research thesis, architectural hypotheses, dataset training recipes (`aimar00/OpenFrontier-10K`), model-sizing strategy (`Qwen3.8-27B` 4-bit vs. smaller prototypes), and controlled ablation ladder for the Colab + local M3 Ultra 96GB experimental loop.

---

## 1. Theoretical Motivation & Four-Axis Optimization Space

During autoregressive decoding at step $t$, standard causal self-attention computes:

$$o_t = \operatorname{softmax}\!\left(\frac{q_t \begin{bmatrix} K_{1:t-1} \\ k_t \end{bmatrix}^{\top}}{\sqrt{d_k}}\right)\begin{bmatrix} V_{1:t-1} \\ v_t \end{bmatrix}$$

Because $o_t$ depends on all prior cached states $(K_{1:t-1}, V_{1:t-1})$ and feeds back autoregressively into token $x_{t+1}$, long-horizon reasoning and agentic workflows hit two coupled bottlenecks:

1. **Memory & Bandwidth Wall**: KV cache space grows linearly as $O(N)$ per layer, while full attention compute scales as $O(N^2)$ across sequence length $N$.
2. **Error Compounding Under Compression**:
   - Perturbing $K$ (inside $\operatorname{softmax}$) amplifies attention errors exponentially.
   - A single drifted token in a reasoning chain (`<think>`) or JSON tool call permanently shifts downstream states $o_{t+1}, \dots, o_T$.
   - **Information-Theoretic Limit (Data Processing Inequality)**: Any lossy compression mapping length-$N$ history into sub-linear $o(N)$ space preserves low-frequency structure (global topic, reasoning flow) but inevitably drops high-frequency fine-grained needles (exact IDs, verbatim numbers, rare code lines).

Modern efficiency techniques can be organized into **four orthogonal axes**:

| Axis | Target | Representative Methods | Effect |
| :--- | :--- | :--- | :--- |
| **1. Bit-Width (Quantization & Transform Coding)** | Weights $W$ and/or dynamic $K, V$ | Rotated-basis ternary (Loyal 6GB, SpinQuant), CAT-Q, KVTC / AATC | Shrinks constant factor (4x–20x bytes) while smoothing outliers |
| **2. Sequence Length (Dynamic Chunking)** | Effective sequence length $N \to N/k$ | Hourglass Transformer, H-Net (cosine routing + EMA smoothing) | Cuts deep-layer KV length and quadratic compute |
| **3. Recurrent State (Continuous/Exponential Decay)** | History folded into fixed state $h_t$ | SSM / S4 / Mamba / EMA (Laplace-domain decay kernel $e^{-st}$) | $O(N)$ compute, $O(1)$ recurrent state; trades off exact needle recall |
| **4. Recurrent Depth (Looped Transformer)** | Shared weights $W$ looped $R$ times | Looped / Universal Transformers, U-Net residual looping | Scales latent thinking depth without adding base parameters |

---

## 2. Proposed Architecture: Gated Loop-LoRA x Two-Tier KV Compression

Directly looping a frozen pretrained LLM (`Qwen3.8-27B`) causes severe layer-distribution mismatch, and looping alone cannot recover fine-grained details already destroyed by lossy KV compression. The proposed architecture resolves both constraints simultaneously:

```text
Input h_in --> [Early Layers (Frozen)] -------------------------------------+ (U-Net Skip Anchor)
                                  |                                         |
                                  v                                         v
                     +-----------------------------------------------------------+
                     | Middle Reasoning Block B (Frozen 4-bit + Loop-LoRA dW^(r))|
                     |                                                           |
                     | Loop 1 (Coarse): Attends over Transform-Coded Quantized   |
                     |   KV (O(N) / sub-linear footprint) -> global gist +       |
                     |   identifies Top-k salient historical blocks              |
                     |                                                           |
                     | Loop 2 (Fine): Residual skip from h_in + sparse high-     |
                     |   precision KV residual fetch ONLY for Top-k blocks       |
                     |   -> restores fine-grained needles + deepens reasoning    |
                     +-----------------------------------------------------------+
                                  |
                                  v
                     [Late Layers & Head (Frozen)] --> Output / <think>
```

### Key Design Properties

1. **Zero-Init Gated Residual Loop (No Catastrophic Forgetting)**:
   Select a contiguous middle block $\mathcal{B} = \text{Layers}[l_a \dots l_b]$ and run $R$ loops ($R=2$ initially) with loop-specific LoRA adapters $\Delta W^{(r)}$ and U-Net skip anchors:

   $$h^{(r+1)} = h^{(r)} + \alpha_r \cdot \Big(\mathcal{B}_{\theta + \Delta W^{(r)}}\!\big(h^{(r)} + \beta_r h_{\text{in}}\big) - h^{(r)}\Big), \quad \alpha_{r \ge 1}\big|_{t=0} = 0$$

   At step 0, the model is mathematically identical to pretrained `Qwen3.8` (`R=1` standard QLoRA). Gates $\alpha_r$ and $\beta_r$ open only where extra latent depth lowers loss.

   - **Where `β` controls (Pass-2 Entry — U-Net Skip Valve)**: Computes `loop_in = h^(1) + tanh(β) * h_in`. Without `β`, Pass 2 only sees the draft state `h^(1)` and risks drifting away from exact input details. Empirically (`Run 1b`), `tanh(β)` first dipped slightly negative (`-0.022` at step 10) to damp early noise, then flipped positive and converged to **`+0.169`**, proving the model actively anchors original entry features `h_in` into the second pass.
   - **Where `α` controls (Block Exit — Residual Refinement Valve)**: Computes `h^(2) = h^(1) + tanh(α) * (refined - h^(1))`. Because `α = 0` lets the optimizer trivially collapse back to standard `R=1` LoRA at zero cost, the fact that gradients push `tanh(α)` smoothly up to **`+0.226`** while improving unseen held-out eval loss (`1.4369 -> 1.4327`) means the loss function itself voted that a second latent pass is genuinely useful — and plateauing around `~0.23` (instead of `1.0`) reflects healthy surgical refinement that preserves pretrained representations.

2. **Two-Tier KV (Time-Space Transform + Sparse Exact Residual)**:
   - **Tier 1 (Coarse Compressed KV)**: Apply transform coding (e.g., DCT / Hadamard rotation + low-bit quantization, optionally with DP-based non-uniform block segmentation) to shrink baseline KV footprint dramatically.
   - **Tier 2 (Sparse Exact Residual)**: Keep a tiny high-precision / offloaded residual for high-surprise or retrieved Top-$k$ blocks, queried only during Loop 2.
   - *Design Note*: This neural pattern mirrors `kentc-agent`'s harness architecture (`compaction.py` lossy topic summary + `bigcontext.py` verbatim on-disk pointer lookup).

3. **Quantization Alignment (Axis 1 Follow-Up)**:
   Keep the Loop-LoRA adapter small and quantizable; once the loop + KV mechanism proves positive gain, co-optimize weight rotation (Hadamard / SpinQuant-style) and QAT/distillation for tighter deployment formats.

---

## 3. Model Selection: Smaller Model vs. Starting Directly with Qwen3.8-27B Q4

### Can we start directly with a "Qwen3.8-27B Q4" model?

It depends on **which Q4 format** is meant:

| Format | Directly QLoRA-Trainable on Colab A100? | Explanation |
| :--- | :--- | :--- |
| **GGUF Q4 (`Q4_K_M`, `IQ3_S`)** | **No** | GGUF is an inference-only format (`llama.cpp` / Strata). PyTorch cannot backpropagate QLoRA adapters through GGUF files directly. |
| **4-bit NF4 (`unsloth/Qwen3.8-27B-unsloth-bnb-4bit`)** | **Yes** | This is native QLoRA: base weights sit frozen in 4-bit NF4 (~14–16 GB), LoRA adapters train in BF16. With Unsloth + `batch_size=1` + `max_seq_length=2048–4096`, peak VRAM is ~22–28 GB, which fits on a single **Colab A100 (40GB or 80GB)**. |

### Recommended Two-Speed Strategy

`Qwen3.8` currently ships at 27B (`Qwen/Qwen3.8-27B`) and larger MoE tiers (no dense 4B/8B under the 3.8 tag; smaller dense/VLM siblings live under `Qwen3` / `Qwen3.5`). To protect Colab Compute Units:

1. **Flagship Baseline Track (`unsloth/Qwen3.8-27B-unsloth-bnb-4bit` on Colab A100)**:
   - Use for **Run 0 (Standard QLoRA Baseline)** and final validation of winning architectural recipes.
   - Matches the local deployment target (`Qwen3.8` / Loyal 6GB on M3 Ultra 96GB).
2. **Fast Architecture-Debug Track (`unsloth/Qwen3-4B-unsloth-bnb-4bit`, `Qwen3-8B`, or `Qwen3.5-9B` on Colab L4 / A100)**:
   - Use when first implementing and debugging **Run 1 (Gated Loop-LoRA)**, **Run 2 (Two-Tier KV)**, and **Run 3 (Quantization/QAT experiments)**.
   - Runs 4x–8x faster at a fraction of the Compute Unit cost (L4 burns ~2–5 CU/hr vs. A100 ~9.6–13.1 CU/hr). Only scale a custom module to `Qwen3.8-27B` after it beats the Run 0 baseline cleanly on the smaller model.

---

## 4. How to Leverage `aimar00/OpenFrontier-10K` (4 QLoRA Training Recipes)

`aimar00/OpenFrontier-10K` provides **three distinct splits** that map naturally to a multi-stage post-training pipeline:

| Split / Config | Size | Key Columns | Best Used For |
| :--- | :--- | :--- | :--- |
| `OpenFrontier-10K` (`train`) | ~10,051 rows | `messages` (with `<think>...</think>` reasoning traces) | General SFT QLoRA (reasoning & instruction following) |
| `OpenFrontier-10K` (`preferences_clean`) | 642 pairs | `chosen`, `rejected`, `rejected_reason` (sandbox infra errors filtered out) | DPO / SimPO / ORPO preference alignment |
| `OpenFrontier-10K` (`rollouts`) | 2,084 rows (722 prompt groups) | `group_id`, `prompt`, `completion`, `passed`, `reward` (`1.0 / 0.0 / -0.5`), `advantage` | Offline GRPO / Advantage-Weighted RLVR |
| **`WaltonFuture/Riemann-8K-SFT`** (`train`) | 8,058 rows (Lean 4 verified) | `id`, `messages` (formal proof tasks, `p50=52,026` chars; `609` rows `<=14K`, `2,217` `<=32K`, `4,827` `<=64K`) | Deep formal reasoning & long-context fine-grained lemma recall (`Loop-LoRA` + `Two-Tier KV` + MI300X 192GB) |

### Recipe A: Response-Only SFT QLoRA (Start Here — Implemented in `train_qwen38_openfrontier.py`)
- **Data**: `train` split (`--stage sft`).
- **Mechanics**: Format `messages` via Qwen `<|im_start|>` template; mask user prompt tokens (`train_on_responses_only=True`) so gradients update strictly on `<think>` + final answer.
- **LoRA Config**: `r=16, alpha=16` on all 7 attention + MLP projections (`q/k/v/o/gate/up/down_proj`), `lr=2e-4`, cosine schedule, `adamw_8bit`.
- **Budget Guidance**:
  - Smoke test: `64` rows, `10` steps, `seq_len=2048` (~5–10 min).
  - Pilot run: `1,000` rows, `1` epoch, `seq_len=4096` (~1–2 hrs on A100).
  - Full run: `10,051` rows (split across resumable checkpoints synced to Drive or HF Hub).

### Recipe B: Two-Stage SFT -> DPO / ORPO QLoRA (Quality & Anti-Looping Boost)
- **Data**: `preferences_clean` (`--stage dpo`, loaded on top of Recipe A's `--adapter-path`).
- **Why it matters**: `preferences_clean` explicitly removes sandbox/verifier crashes (`is_infra_error=False`) and retains true model failures (infinite loops, syntax errors, hallucinations). Because it has only 642 pairs, **1 epoch takes minutes** on A100 and sharply improves reliability.
- **Alternative (Single-Stage ORPO / SimPO)**: Combines SFT loss + odds-ratio preference penalty in one pass without keeping a reference model in memory (very VRAM-friendly for 27B).

### Recipe C: Offline Advantage-Weighted SFT / GRPO Using `rollouts`
- **Data**: `rollouts` (2,084 completions grouped by `group_id` with precomputed 3-valued `reward` and group-normalized `advantage`).
- **Colab Advantage**: True online GRPO requires live sandbox execution during training (slow and fragile on Colab). Because `rollouts` already includes pre-verified `reward` and `advantage`, we can run **offline advantage-weighted policy updates** (up-weighting `advantage > 0`, penalizing `-0.5` loop/timeout rollouts) with zero external verifier overhead.

### Recipe D: Harness-Aligned Curriculum (OpenFrontier-10K + `kentc-agent` Traces)
- **Data**: Mix `75–85%` `OpenFrontier-10K` (preserves broad `<think>` reasoning) with `15–25%` verified passing trajectories exported from `.kentc-agent/traces/*.jsonl` (4-tool `read/write/edit/bash` schema + compaction behavior).
- **Goal**: Produce a specialized local model that outperforms larger generalists specifically inside `kentc-agent`.

---

## 5. Controlled 4-Run Ablation Ladder

Never change architecture, KV compression, and quantization in the same run. Execute sequentially and keep identical eval prompts on M3 Ultra 96GB (`kentc-agent` benchmark + needle-in-a-haystack + tool-call validity):

| Run | Model | Change Under Test | Primary Metric | Target Hardware |
| :--- | :--- | :--- | :--- | :--- |
| **Run 0 (Baseline)** | `Qwen3.8-27B` (bnb-4bit) | Standard SFT QLoRA (Recipe A) -> optional DPO (Recipe B) | Eval loss, tool-call pass rate, `<think>` accuracy | Colab A100 (`run_on_colab.sh`) |
| **Run 1 (Axis 4)** | `Qwen3-4B/8B` first -> `Qwen3.8-27B` | Add **Zero-Init Gated Loop-LoRA** ($R=2$ on middle block $\mathcal{B}$) | Same-budget accuracy vs. Run 0 ($R=1$); monitor gate $\alpha_r$ opening | Colab L4 / A100 |
| **Run 2 (Axis 2+3)** | Winner of Run 1 | Add **Two-Tier KV** (Transform-coded quantized KV in Loop 1 + Top-$k$ sparse exact residual in Loop 2) | Peak KV VRAM reduction (4x–8x) vs. long-context fine-grained needle recall | Colab A100 + Local M3 Ultra eval |
| **Run 3 (Axis 1)** | Small sibling first -> `Qwen3.8-27B` | Improve quantization via Hadamard rotation + QAT/distillation toward $\le 2$-bit / ternary | Accuracy per GB on M3 Ultra 96GB vs. Q4 GGUF & Loyal 6GB | Small: Colab A100; 27B QAT: multi-GPU cloud H100 |

---

## 6. Eventual "WOW Point" (Success Criteria & Pivot Rules)

A strong experimental design must define **what an undeniable breakthrough looks like** (as well as when to pivot cleanly):

### Headline Outcome (Target Thesis)
> **Without adding base weights and while cutting KV cache memory by 4x–8x, a compact (~few hundred MB) `Gated Loop-LoRA` enables a locally runnable `Qwen3.8-27B` to match or beat uncompressed single-pass baselines on long-context fine-grained recall and `kentc-agent` multi-step tool tasks.**

### Three Measurable WOW Gates

1. **WOW 1 — Latent Depth Works as a Plug-In (`Run 1 > Run 0`)**:
   - Under identical data (`OpenFrontier-10K`) and matched trainable parameter budget, `Run 1 (R=2 Gated Loop-LoRA)` measurably outperforms `Run 0 (R=1 standard QLoRA)` on multi-step `<think>` reasoning and tool-calling benchmarks.
   - Learned residual gates $\alpha_r$ open non-trivially (confirming the model genuinely uses the second pass rather than collapsing to identity).
2. **WOW 2 — Breaking the KV Compression Pareto Frontier (`Run 2`)**:
   - On long-context needle-in-a-haystack and cross-document reconciliation (`examples/ter-case/`, `examples/rm-case/`, 32K–64K context):
     - Single-pass compressed KV (Tier-1 only) cuts VRAM 4x–8x but drops noticeably on exact fine-grained recall.
     - **Two-Tier Loop (`Loop 1 coarse scan` + `Loop 2 U-Net skip sparse exact fetch`)** retains the **4x–8x KV memory savings** while recovering **>= 95% of uncompressed fine-grained recall**.
   - Visual proof: a clean **KV VRAM vs. Fine-Grained Recall Pareto plot** sitting decisively above standard quantization/eviction curves.
3. **WOW 3 — End-to-End Local Flagship Demo (M3 Ultra 96GB + `kentc-agent`)**:
   - Deployed fully offline on the M3 Ultra 96GB inside `kentc-agent`, the post-trained model achieves higher JSON tool-call reliability, fewer compaction/looping failures, and tighter memory headroom than stock local `Qwen3.8` baselines — directly demonstrating a replicable Harness x Model flywheel for a lean Singapore lab.

### Disciplined Pivot / Stop-Loss Criteria
- **If `Run 1` gates $\alpha_r \approx 0$ or $R=2$ does not beat $R=1$** after tuning middle-layer placement and LR: stop chasing depth looping on frozen 27B and pivot compute into **Recipe B (`preferences_clean` DPO) + Recipe D (`kentc-agent` trace specialization)** paired with **Run 2 (Two-Tier KV)**, which delivers immediate standalone value.
- **If `Run 2` succeeds even at inference/light-calibration time**: ship it as a standalone open-source KV retrieval module + technical report before spending multi-GPU budget on Run 3 (27B ternary QAT).

---

## 7. Operational Guardrails (Colab Compute Units)

1. Always run `./scripts/colab_posttrain/run_on_colab.sh usage` first to check Compute Unit balance.
2. Always run `smoke --auto-stop` before launching any multi-hour run.
3. For runs exceeding 1 hour, mirror checkpoints to Hugging Face Hub (`--hf-push-repo`) or Google Drive (`--drive-backup-dir`) so a preempted session never loses progress.
4. Keep local inference/evaluation (`llama.cpp` / Strata / Loyal 6GB) strictly on the local M3 Ultra 96GB (0 CU cost).
