# Colab Post-Training Pipeline: Qwen3.8-27B on OpenFrontier-10K

Config-driven QLoRA post-training pipeline (SFT or DPO) for
`unsloth/Qwen3.8-27B-unsloth-bnb-4bit` using `aimar00/OpenFrontier-10K`.

- **Local Mac (0 Colab CU)**: downloads, cleans, deduplicates, filters by length, and packs the dataset into a small `.jsonl.gz`.
- **Google Colab GPU**: pulls the 16 GB 4-bit base model over Google's datacenter network (`hf_transfer`), uploads your small `.jsonl.gz` in seconds, persists checkpoints to Google Drive (`colab drivemount`), downloads the trained LoRA adapter back locally, and stops the VM.

## Files

- `colab_config.env`: **Single config file** — edit hyperparameters, dataset size, Drive persistence, and optional upload/export targets here.
- `prepare_dataset.py`: Local (0-CU) dataset downloader, curator, length profiler, and `.jsonl.gz` packer.
- `run_on_colab.sh`: Local controller wrapping Google's official `google-colab-cli`.
- `train_qwen38_openfrontier.py`: Remote GPU training script (`unsloth.FastModel` + TRL `SFTTrainer` / `DPOTrainer`, supports `--train-file` and `--resume-from-checkpoint`).
- `research_plan.html`: Single-file interactive Traditional Chinese research blueprint (ink light-green theme, offline-ready; includes `R=1` vs. `R=2` X-ray diagram).
- `result_01.html`: Standalone interactive HTML report for Experiment 01 (`Run 0` vs. `Run 1a/1b` metrics & `α / β` gate opening trajectory).
- `review_result_01.html`: Peer-review & ablation audit of Experiment 01 (open-source `Looped-Qwen3.8` comparison, `T=1..3` math check, 4 bias audits, and Experiment 02 unbiased protocol).
- `result_02.html`: Standalone interactive HTML report for Experiment 02 (unbiased `Ref_T1` vs. pure `+2`-scalar `rank=0` vs. shared `r=16` across `T=1, 2, 3`).
- `two_tier_kv_eval.py`: Run 2 zero-shot Two-Tier KV compression (`Pool-8×` & `K4V2`) + Loop-2 sparse residual retrieval benchmark (`--unit-test` for CPU verification).
- `result_03.html`: Standalone interactive HTML report for Experiment 03 / Run 2 (`5.00×` Active KV compression, `0% → 91.67%` verbatim recall, `-32.1%` faster decode, plus interactive KV layout visualizer & PyTorch code).
- `review_result_03.html`: Architecture review & forensics for Run 2 (EM vs. Hit Rate audit, 24-sample `K4V2` forensics, GPU HBM vs. Host RAM memory hierarchy boundary, and decomposable Two-Tier KV + Loop-LoRA roadmap).
- `prepare_public_eval.py`: Local (0-CU) curator for the 48-task public long-context benchmark pack (`LongBench` HotpotQA / MultiFieldQA / RepoBench-P + `BABILong-4K` QA2).
- `two_tier_kv_public_eval.py`: Public 4-benchmark evaluator using official QA F1, BABILong EM, and Code EditSim metrics.
- `result_04.html`: Standalone interactive HTML report for Experiment 04 (97.0% Full-KV retention at `4.71×` Active KV and `-44.0%` faster decode across 48 public tasks).
- `two_tier_kv_e2e_bench.py`: Experiment 05 (M2) true end-to-end wall-clock benchmark (`100%` SDPA, 2-token `Q·K_coarse` hook + Layer-29 early exit, `route + splice + decode` timing + `16..128` output scaling).
- `result_05.html`: Standalone interactive HTML report for Experiment 05 (M2) showing `1.89×` true E2E speedup at 128 tokens, `2.05×` marginal decode speed, and `~9.4`-token break-even curve.
- `review_result_05.html`: Consolidated review of Exp 01–05 (4-bit weights vs. FP16 compute vs. FP16 pooled KV clarification, 4K–128K Effective KV VRAM scaling, and 5-track next-stage roadmap: KV upgrades, `occ-ai/OCC-4B` hybrid attention, Run 2+1 joint training, multi-dataset scaling, and original Run 3 weight QAT/ternary).
- `two_tier_kv_occ4b_eval.py`: Experiment 06 cross-architecture evaluator for `occ-ai/OCC-4B` (`Qwen3.5-4B` Hybrid 3:1 Linear + Full Attention) with upgraded 3-Token SDPA Hook (`first + mean + last`).
- `result_06.html`: Standalone interactive HTML report for Experiment 06 showing `99.93%` lossless retention on `OCC-4B` (`HotpotQA 84.62` = `107.0%`) and **`21.24×`** smaller $O(N)$ KV vs. `Qwen3-4B` (`0.85 GB` @ 128K).
- `EXPERIMENTS.md`: Structured Markdown experiment log.
- `RESEARCH_PLAN.md`: Markdown version of the multi-axis research plan and Run 0–3 ablation ladder.

## Quick Start

### 1. Tune `colab_config.env` (optional; safe defaults already set)

Key parameters you may tune in `scripts/colab_posttrain/colab_config.env`:

| Group | Key Parameters | What to Tune / Upload |
| :--- | :--- | :--- |
| **Colab & Persistence** | `COLAB_GPU`, `MOUNT_DRIVE`, `DRIVE_WORK_DIR`, `AUTO_STOP` | Keep `MOUNT_DRIVE="1"` so checkpoints survive Colab disconnects. |
| **Local Data Prep (0 CU)** | `STAGE`, `PREP_MAX_SAMPLES`, `PREP_MAX_CHARS`, `KENTC_TRACES_GLOB`, `LOCAL_CURATED_DATA` | Curates `.jsonl.gz` locally; automatically uploaded to Colab during `smoke` / `train`. |
| **QLoRA Training** | `MODEL_ID`, `MAX_SEQ_LENGTH`, `MAX_STEPS`, `NUM_EPOCHS`, `GRAD_ACCUM`, `LORA_R`, `LORA_ALPHA`, `SAVE_STEPS`, `RESUME_FROM_CHECKPOINT` | Set `MAX_STEPS` to hard-cap CU spend; `RESUME_FROM_CHECKPOINT="auto"` resumes from Drive checkpoints. |
| **Optional Exports** | `HF_PUSH_REPO`, `EXPORT_GGUF` | Leave blank to download LoRA locally only; pass `HF_TOKEN` via shell env if pushing to HF Hub. |

### 2. Curate dataset locally (0 Colab Compute Units)

```bash
./scripts/colab_posttrain/run_on_colab.sh prepare
```

Creates `artifacts/datasets/openfrontier_sft_1000.jsonl.gz` plus a `.stats.json` length report.

### 3. Sign in and check Colab Compute Units (0 CU)

```bash
./scripts/colab_posttrain/run_on_colab.sh usage
```

### 4. Provision A100, run smoke test, then run pilot training

```bash
# Provision A100 + mount Google Drive + install Unsloth/TRL/hf_transfer
./scripts/colab_posttrain/run_on_colab.sh start

# Keep VM alive after 10-step smoke test so the 16 GB model stays cached in /root/.cache
./scripts/colab_posttrain/run_on_colab.sh smoke --no-auto-stop

# Run configured training, download adapter_bundle.tar.gz locally, and stop the VM
./scripts/colab_posttrain/run_on_colab.sh train --auto-stop
```

### 5. Verify teardown

```bash
./scripts/colab_posttrain/run_on_colab.sh stop
./scripts/colab_posttrain/run_on_colab.sh status
```
