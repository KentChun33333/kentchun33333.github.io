#!/usr/bin/env python3
"""Post-training script for Qwen3.8-27B on aimar00/OpenFrontier-10K.

Designed to run on a remote Google Colab GPU (A100 40GB/80GB or H100) via
google-colab-cli, or standalone on any CUDA Linux machine with Unsloth + TRL.

Supports:
  - SFT on the default `train` split (~10K reasoning traces in `messages`)
  - DPO on the curated `preferences_clean` split (642 verified pairs)
  - Optional GGUF export for local inference (e.g. llama.cpp / Strata on Mac)
  - Packing the output adapter directory into a single .tar.gz for `colab download`
"""

from __future__ import annotations

import argparse
import inspect
import json
import os
import shutil
import tarfile
import time
from pathlib import Path
from typing import Any

DEFAULT_MODEL_ID = "unsloth/Qwen3.8-27B-unsloth-bnb-4bit"
DEFAULT_DATASET_ID = "aimar00/OpenFrontier-10K"
DEFAULT_OUTPUT_DIR = "/content/outputs/qwen38-27b-openfrontier"
DEFAULT_TARGET_MODULES = [
    "q_proj",
    "k_proj",
    "v_proj",
    "o_proj",
    "gate_proj",
    "up_proj",
    "down_proj",
]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="QLoRA post-training for Qwen3.8-27B on aimar00/OpenFrontier-10K."
    )
    parser.add_argument(
        "--stage",
        choices=["sft", "dpo"],
        default="sft",
        help="Training stage: 'sft' (default train split) or 'dpo' (preferences_clean).",
    )
    parser.add_argument(
        "--model-id",
        default=DEFAULT_MODEL_ID,
        help=f"Base model repo ID (default: {DEFAULT_MODEL_ID}).",
    )
    parser.add_argument(
        "--adapter-path",
        default="",
        help="Optional existing LoRA adapter path to resume or run DPO on top of SFT.",
    )
    parser.add_argument(
        "--dataset-id",
        default=DEFAULT_DATASET_ID,
        help=f"Hugging Face dataset ID (default: {DEFAULT_DATASET_ID}).",
    )
    parser.add_argument(
        "--train-file",
        default="",
        help="Optional pre-curated local/uploaded .jsonl or .jsonl.gz file (skips HF dataset download).",
    )
    parser.add_argument(
        "--resume-from-checkpoint",
        default="",
        help="Checkpoint path, or 'auto' to resume from latest checkpoint-* inside --output-dir.",
    )
    parser.add_argument(
        "--output-dir",
        default=DEFAULT_OUTPUT_DIR,
        help=f"Directory to save checkpoints and final adapter (default: {DEFAULT_OUTPUT_DIR}).",
    )
    parser.add_argument(
        "--max-seq-length",
        type=int,
        default=4096,
        help="Maximum sequence length (use 2048-4096 on A100 40GB, up to 8192+ on 80GB).",
    )
    parser.add_argument(
        "--max-samples",
        type=int,
        default=0,
        help="Limit dataset rows for fast experiments (0 = full split).",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=-1,
        help="Override total optimizer steps (-1 = use --num-epochs).",
    )
    parser.add_argument(
        "--num-epochs",
        type=float,
        default=1.0,
        help="Number of training epochs when --max-steps is -1.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=1,
        help="Per-device train batch size.",
    )
    parser.add_argument(
        "--grad-accum",
        type=int,
        default=8,
        help="Gradient accumulation steps.",
    )
    parser.add_argument(
        "--lr",
        type=float,
        default=None,
        help="Learning rate (defaults to 2e-4 for SFT, 5e-6 for DPO).",
    )
    parser.add_argument(
        "--lora-r",
        type=int,
        default=16,
        help="LoRA rank.",
    )
    parser.add_argument(
        "--lora-alpha",
        type=int,
        default=16,
        help="LoRA alpha.",
    )
    parser.add_argument(
        "--num-loops",
        type=int,
        default=1,
        help="Default recurrent depth T for middle block (1 = baseline, 2/3 = Gated Loop-LoRA).",
    )
    parser.add_argument(
        "--train-loops",
        default="",
        help="Comma-separated T values sampled during training, e.g. '2,3' (default: uses --num-loops).",
    )
    parser.add_argument(
        "--eval-loops",
        default="",
        help="Comma-separated T values to evaluate on held-out set, e.g. '1,2,3' (default: uses --num-loops).",
    )
    parser.add_argument(
        "--loop-layers",
        type=int,
        default=4,
        help="Number of contiguous middle decoder layers included in the looped block.",
    )
    parser.add_argument(
        "--loop-rank",
        type=int,
        default=16,
        help="Rank of the loop-specific low-rank projection ΔW^(r).",
    )
    parser.add_argument(
        "--gate-lr",
        type=float,
        default=0.0,
        help="Optional dedicated learning rate for scalar loop gates alpha/beta (0 = use main --lr).",
    )
    parser.add_argument(
        "--eval-samples",
        type=int,
        default=0,
        help="Number of held-out tail rows reserved for post-training evaluation (0 = skip eval).",
    )
    parser.add_argument(
        "--save-steps",
        type=int,
        default=100,
        help="Checkpoint save interval in steps.",
    )
    parser.add_argument(
        "--logging-steps",
        type=int,
        default=5,
        help="Logging interval in steps.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=3407,
        help="Random seed.",
    )
    parser.add_argument(
        "--responses-only",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Mask prompt tokens so SFT loss is computed on assistant responses only.",
    )
    parser.add_argument(
        "--drive-backup-dir",
        default="",
        help="Optional mounted Google Drive directory to mirror the final adapter.",
    )
    parser.add_argument(
        "--hf-push-repo",
        default="",
        help="Optional Hugging Face repo ID to push the trained LoRA adapter (uses HF_TOKEN).",
    )
    parser.add_argument(
        "--export-gguf",
        default="",
        help="Optional GGUF quantization method (e.g. 'q4_k_m', 'q8_0') to export after training.",
    )
    parser.add_argument(
        "--bundle-path",
        default="/content/outputs/adapter_bundle.tar.gz",
        help="Path for single-file tar.gz archive of the final adapter for colab download.",
    )
    parser.add_argument(
        "--auto-unassign",
        action="store_true",
        help="Disconnect Colab runtime on exit (only for standalone browser Colab runs).",
    )
    return parser.parse_args(argv)


def extract_text_tokenizer(tokenizer_or_processor: Any) -> Any:
    """Return the underlying text tokenizer when FastModel returns a VLM processor."""
    inner = getattr(tokenizer_or_processor, "tokenizer", None)
    return inner if inner is not None else tokenizer_or_processor


def normalize_message_content(content: Any) -> str:
    """Normalize string or multimodal-part message content into plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
        return "\n".join(p for p in parts if p)
    return str(content)


def normalize_messages(messages: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Ensure every message is a clean {role, content} dict with string content."""
    cleaned: list[dict[str, str]] = []
    for msg in messages:
        role = str(msg.get("role", "")).strip()
        if not role:
            continue
        cleaned.append(
            {
                "role": role,
                "content": normalize_message_content(msg.get("content", "")),
            }
        )
    return cleaned


def render_chat_text(text_tokenizer: Any, messages: list[dict[str, Any]]) -> str:
    """Format a conversation list using the model's chat template."""
    cleaned = normalize_messages(messages)
    rendered = text_tokenizer.apply_chat_template(
        cleaned,
        tokenize=False,
        add_generation_prompt=False,
    )
    if not isinstance(rendered, str):
        raise TypeError(f"Expected string from apply_chat_template, got {type(rendered)!r}")
    return rendered


def format_dpo_field(text_tokenizer: Any, value: Any) -> str:
    """Convert a DPO chosen/rejected field (messages list or raw string) to text."""
    if isinstance(value, list):
        return render_chat_text(text_tokenizer, value)
    return normalize_message_content(value)


def find_decoder_layers(model: Any) -> Any:
    """Locate the main decoder nn.ModuleList across PEFT / Unsloth / Qwen3 / Qwen3.8 wrappers."""
    import torch.nn as nn

    candidate_paths = [
        ("base_model", "model", "model", "layers"),
        ("base_model", "model", "model", "language_model", "layers"),
        ("model", "layers"),
        ("model", "language_model", "layers"),
        ("layers",),
    ]
    for path in candidate_paths:
        cur = model
        ok = True
        for attr in path:
            cur = getattr(cur, attr, None)
            if cur is None:
                ok = False
                break
        if ok and isinstance(cur, nn.ModuleList) and len(cur) >= 2:
            return cur

    best: Any = None
    for _, module in model.named_modules():
        if isinstance(module, nn.ModuleList) and len(module) >= 2:
            if best is None or len(module) > len(best):
                best = module
    if best is None:
        raise RuntimeError("Could not locate decoder layers nn.ModuleList in model.")
    return best


def infer_hidden_size(model: Any) -> int:
    cfg = getattr(model, "config", None)
    for attr in ("hidden_size", "n_embd", "d_model"):
        val = getattr(cfg, attr, None)
        if isinstance(val, int) and val > 0:
            return val
    text_cfg = getattr(cfg, "text_config", None)
    if text_cfg is not None:
        val = getattr(text_cfg, "hidden_size", None)
        if isinstance(val, int) and val > 0:
            return val
    raise RuntimeError("Could not infer hidden_size from model.config.")


def parse_loop_choices(spec: str, fallback: int) -> list[int]:
    """Parse comma-separated loop counts like '2,3' into validated positive ints."""
    if not spec.strip():
        return [max(1, int(fallback))]
    vals = [int(tok.strip()) for tok in spec.split(",") if tok.strip()]
    if not vals or any(v < 1 for v in vals):
        raise ValueError(f"Invalid loop specification: {spec!r} (all T must be >= 1)")
    return vals


def attach_gated_loop_lora(
    model: Any,
    num_loops: int,
    loop_layers: int,
    loop_rank: int,
    train_loops: list[int] | None = None,
    seed: int = 3407,
) -> Any:
    """Wrap a centered middle block in a shared-weight Zero-Init Gated Loop-LoRA supporting dynamic T=1..N."""
    effective_train_loops = train_loops if train_loops else [num_loops]
    max_t = max(max(effective_train_loops), num_loops)
    if max_t <= 1:
        return None

    import math
    import random
    import torch
    import torch.nn as nn

    layers = find_decoder_layers(model)
    total_layers = len(layers)
    width = max(1, min(loop_layers, total_layers))
    l_start = (total_layers - width) // 2
    l_end = l_start + width
    hidden_size = infer_hidden_size(model)

    first_param = next(layers[l_start].parameters())
    device = first_param.device
    state: dict[str, Any] = {"in_loop": False, "h_in": None}

    def _capture_entry_hook(_module: Any, inputs: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        if not state["in_loop"]:
            h0 = inputs[0] if inputs else kwargs.get("hidden_states")
            if h0 is not None:
                state["h_in"] = h0

    layers[l_start].register_forward_pre_hook(_capture_entry_hook, with_kwargs=True)

    class GatedLoopTailWrapper(nn.Module):
        """Shared-weight Markov recurrence with single (alpha, beta, loop_down, loop_up) for any T >= 1."""

        def __init__(self, orig_layer: nn.Module, block_refs: list[nn.Module]) -> None:
            super().__init__()
            self.orig_layer = orig_layer
            # Non-owning list stored outside nn.Module tracking to avoid duplicate parameter registration
            object.__setattr__(self, "_block_refs", block_refs)
            object.__setattr__(self, "_state", state)
            object.__setattr__(self, "_rng", random.Random(seed))
            self.train_loops = list(effective_train_loops)
            self.active_loops: int | None = None  # None = sample from train_loops in train(), max in eval()
            self.l_start = l_start
            self.l_end = l_end
            self.loop_rank = max(0, int(loop_rank))
            self.scale = (1.0 / math.sqrt(self.loop_rank)) if self.loop_rank > 0 else 0.0
            self.train_t_counts: dict[int, int] = {t: 0 for t in self.train_loops}
            self._train_call_idx = 0

            # Single shared pair (alpha, beta); optional shared low-rank projection when loop_rank > 0
            self.alpha = nn.Parameter(torch.zeros(1, dtype=torch.float32, device=device))
            self.beta = nn.Parameter(torch.zeros(1, dtype=torch.float32, device=device))
            if self.loop_rank > 0:
                self.loop_down: nn.Module | None = nn.Linear(
                    hidden_size, self.loop_rank, bias=False, device=device, dtype=torch.float32
                )
                self.loop_up: nn.Module | None = nn.Linear(
                    self.loop_rank, hidden_size, bias=False, device=device, dtype=torch.float32
                )
                nn.init.kaiming_uniform_(self.loop_down.weight, a=math.sqrt(5))
                nn.init.zeros_(self.loop_up.weight)
            else:
                self.loop_down = None
                self.loop_up = None

        def set_active_loops(self, t: int | None) -> None:
            """Pin runtime depth T (1, 2, 3, ...), or pass None to restore training sampler."""
            if t is not None and t < 1:
                raise ValueError(f"active_loops must be >= 1, got {t}")
            self.active_loops = t

        def _choose_t(self) -> int:
            if self.active_loops is not None:
                return self.active_loops
            if self.training:
                # Deterministic alternation ensures exact balance inside each grad_accum step
                t = self.train_loops[self._train_call_idx % len(self.train_loops)]
                self._train_call_idx += 1
                self.train_t_counts[t] = self.train_t_counts.get(t, 0) + 1
                return t
            return max(self.train_loops)

        def __getattr__(self, name: str) -> Any:
            try:
                return super().__getattr__(name)
            except AttributeError:
                return getattr(self.orig_layer, name)

        def forward(self, hidden_states: Any, *args: Any, **kwargs: Any) -> Any:
            out = self.orig_layer(hidden_states, *args, **kwargs)
            if self._state["in_loop"]:
                return out

            h_in = self._state.get("h_in")
            if h_in is None:
                return out

            target_t = self._choose_t()
            if target_t <= 1:
                # T=1: zero extra compute, bypass alpha, beta, and loop_down/up completely
                self._state["h_in"] = None
                return out

            is_tuple = isinstance(out, tuple)
            h = out[0] if is_tuple else out

            kwargs_loop = dict(kwargs)
            if kwargs_loop.get("past_key_values") is not None:
                kwargs_loop["past_key_values"] = None
            if "use_cache" in kwargs_loop:
                kwargs_loop["use_cache"] = False

            self._state["in_loop"] = True
            try:
                beta_val = torch.tanh(self.beta[0]).to(dtype=h.dtype)
                alpha_val = torch.tanh(self.alpha[0]).to(dtype=h.dtype)
                for _ in range(target_t - 1):
                    loop_in = h + beta_val * h_in
                    tmp = loop_in
                    for blk_layer in self._block_refs:
                        blk_out = blk_layer(tmp, *args, **kwargs_loop)
                        tmp = blk_out[0] if isinstance(blk_out, tuple) else blk_out
                    if self.loop_down is not None and self.loop_up is not None:
                        delta = self.loop_up(self.loop_down(loop_in.float())) * self.scale
                        tmp = tmp + delta.to(dtype=h.dtype)
                    h = h + alpha_val * (tmp - h)
            finally:
                self._state["in_loop"] = False
                self._state["h_in"] = None

            return (h, *out[1:]) if is_tuple else h

        def gate_summary(self) -> dict[str, Any]:
            up_norm = (
                round(float(self.loop_up.weight.detach().norm().item()), 6)
                if self.loop_up is not None
                else 0.0
            )
            return {
                "shared_weights": True,
                "train_loops": self.train_loops,
                "train_t_counts": dict(self.train_t_counts),
                "layer_range": [self.l_start, self.l_end],
                "loop_rank": self.loop_rank,
                "alpha_raw": [round(float(x), 6) for x in self.alpha.detach().cpu().tolist()],
                "alpha_tanh": [round(float(x), 6) for x in torch.tanh(self.alpha.detach()).cpu().tolist()],
                "beta_raw": [round(float(x), 6) for x in self.beta.detach().cpu().tolist()],
                "beta_tanh": [round(float(x), 6) for x in torch.tanh(self.beta.detach()).cpu().tolist()],
                "loop_up_norm": [up_norm],
            }

    tail_orig = layers[l_end - 1]
    block_refs = [layers[i] for i in range(l_start, l_end - 1)] + [tail_orig]
    wrapper = GatedLoopTailWrapper(tail_orig, block_refs)
    layers[l_end - 1] = wrapper
    print(
        f"[loop] attached shared GatedLoopTailWrapper on layers[{l_start}:{l_end}]/{total_layers} "
        f"(train_loops={effective_train_loops}, loop_rank={loop_rank}, hidden={hidden_size})",
        flush=True,
    )
    return wrapper


def build_sft_trainer_kwargs(
    trainer_cls: Any,
    model: Any,
    text_tokenizer: Any,
    train_dataset: Any,
    training_args: Any,
    max_seq_length: int,
    eval_dataset: Any = None,
) -> dict[str, Any]:
    """Build version-compatible kwargs for TRL SFTTrainer across TRL 0.12-0.25+."""
    params = inspect.signature(trainer_cls.__init__).parameters
    kwargs: dict[str, Any] = {
        "model": model,
        "train_dataset": train_dataset,
        "args": training_args,
    }
    if eval_dataset is not None and "eval_dataset" in params:
        kwargs["eval_dataset"] = eval_dataset
    if "processing_class" in params:
        kwargs["processing_class"] = text_tokenizer
    elif "tokenizer" in params:
        kwargs["tokenizer"] = text_tokenizer

    if "dataset_text_field" in params:
        kwargs["dataset_text_field"] = "text"
    if "max_seq_length" in params:
        kwargs["max_seq_length"] = max_seq_length
    return kwargs


def build_sft_config_kwargs(
    config_cls: Any,
    args: argparse.Namespace,
    lr: float,
    use_bf16: bool,
) -> dict[str, Any]:
    """Build version-compatible kwargs for TRL SFTConfig."""
    params = inspect.signature(config_cls.__init__).parameters
    raw: dict[str, Any] = {
        "output_dir": args.output_dir,
        "per_device_train_batch_size": args.batch_size,
        "gradient_accumulation_steps": args.grad_accum,
        "warmup_ratio": 0.05,
        "num_train_epochs": args.num_epochs,
        "max_steps": args.max_steps,
        "learning_rate": lr,
        "lr_scheduler_type": "cosine",
        "optim": "adamw_8bit",
        "weight_decay": 0.01,
        "fp16": not use_bf16,
        "bf16": use_bf16,
        "logging_steps": args.logging_steps,
        "save_strategy": "steps",
        "save_steps": args.save_steps,
        "save_total_limit": 2,
        "seed": args.seed,
        "report_to": "none",
        "dataset_text_field": "text",
        "max_seq_length": args.max_seq_length,
        "max_length": args.max_seq_length,
        "packing": False,
    }
    return {k: v for k, v in raw.items() if k in params}


def pack_directory(source_dir: Path, archive_path: Path) -> Path:
    """Create a single .tar.gz archive from a directory for clean colab download."""
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, "w:gz") as tar:
        tar.add(source_dir, arcname=source_dir.name)
    return archive_path


def print_gpu_info() -> bool:
    import torch

    if not torch.cuda.is_available():
        raise RuntimeError("No CUDA GPU detected. Provision a Colab GPU runtime (e.g. A100 or L4).")
    device_name = torch.cuda.get_device_name(0)
    props = torch.cuda.get_device_properties(0)
    vram_gb = props.total_memory / (1024**3)
    major, minor = torch.cuda.get_device_capability(0)
    # Require Ampere+ (SM >= 8.0) for native GPU bf16; PyTorch 2.14+ may report True via emulation on T4 (SM 7.5)
    bf16_ok = (major >= 8) and torch.cuda.is_bf16_supported()
    print(f"[gpu] device={device_name} sm={major}.{minor} vram={vram_gb:.1f}GB bf16={bf16_ok}", flush=True)
    return bf16_ok


def resolve_resume_checkpoint(output_dir: str, setting: str) -> str | None:
    """Resolve --resume-from-checkpoint ('auto' finds latest checkpoint-* in output_dir)."""
    if not setting:
        return None
    if setting.lower() != "auto":
        return setting if Path(setting).exists() else None
    out = Path(output_dir)
    if not out.exists():
        return None
    ckpts: list[tuple[int, Path]] = []
    for child in out.iterdir():
        if child.is_dir() and child.name.startswith("checkpoint-"):
            suffix = child.name.split("checkpoint-", 1)[1]
            if suffix.isdigit():
                ckpts.append((int(suffix), child))
    if not ckpts:
        return None
    ckpts.sort(key=lambda pair: pair[0])
    return str(ckpts[-1][1])


def load_model_and_tokenizer(args: argparse.Namespace) -> tuple[Any, Any, Any, Any]:
    os.environ.setdefault("HF_XET_HIGH_PERFORMANCE", "1")
    from unsloth import FastModel

    load_target = args.adapter_path if args.adapter_path else args.model_id
    print(f"[model] loading {load_target} (4-bit QLoRA, max_seq_length={args.max_seq_length})", flush=True)
    model, raw_tokenizer = FastModel.from_pretrained(
        model_name=load_target,
        max_seq_length=args.max_seq_length,
        load_in_4bit=True,
        load_in_8bit=False,
        full_finetuning=False,
    )
    text_tokenizer = extract_text_tokenizer(raw_tokenizer)
    if text_tokenizer.pad_token is None:
        text_tokenizer.pad_token = text_tokenizer.eos_token

    if not args.adapter_path:
        model = FastModel.get_peft_model(
            model,
            r=args.lora_r,
            target_modules=DEFAULT_TARGET_MODULES,
            lora_alpha=args.lora_alpha,
            lora_dropout=0,
            bias="none",
            use_gradient_checkpointing="unsloth",
            random_state=args.seed,
            use_rslora=False,
            loftq_config=None,
        )
    train_loops = parse_loop_choices(args.train_loops, args.num_loops)
    loop_wrapper = attach_gated_loop_lora(
        model,
        num_loops=args.num_loops,
        loop_layers=args.loop_layers,
        loop_rank=args.loop_rank,
        train_loops=train_loops,
        seed=args.seed,
    )
    return model, raw_tokenizer, text_tokenizer, loop_wrapper


def split_gate_optimizer_groups(optimizer: Any, gate_params: list[Any], gate_lr: float) -> Any:
    """Move scalar loop gate parameters into a dedicated optimizer group with gate_lr and zero decay."""
    if not gate_params or gate_lr <= 0:
        return optimizer
    gate_ids = {id(p) for p in gate_params}
    new_groups: list[dict[str, Any]] = []
    for group in optimizer.param_groups:
        kept = [p for p in group["params"] if id(p) not in gate_ids]
        if kept:
            g = dict(group)
            g["params"] = kept
            new_groups.append(g)
    gate_group = {k: v for k, v in optimizer.param_groups[0].items() if k != "params"}
    gate_group["params"] = list(gate_params)
    gate_group["lr"] = gate_lr
    gate_group["weight_decay"] = 0.0
    new_groups.append(gate_group)
    optimizer.param_groups = new_groups
    return optimizer


def run_sft(
    args: argparse.Namespace,
    model: Any,
    text_tokenizer: Any,
    use_bf16: bool,
    loop_wrapper: Any = None,
) -> dict[str, Any]:
    from datasets import load_dataset
    from transformers import TrainerCallback
    from trl import SFTConfig, SFTTrainer

    if args.train_file:
        print(f"[data] loading pre-curated SFT file: {args.train_file}", flush=True)
        full_ds = load_dataset("json", data_files=args.train_file, split="train")
    else:
        print(f"[data] loading SFT split from {args.dataset_id}", flush=True)
        full_ds = load_dataset(args.dataset_id, split="train")

    eval_ds = None
    if args.eval_samples > 0 and len(full_ds) > args.eval_samples:
        eval_start = len(full_ds) - args.eval_samples
        eval_ds = full_ds.select(range(eval_start, len(full_ds)))
        train_pool = full_ds.select(range(eval_start))
    else:
        train_pool = full_ds

    if args.max_samples > 0:
        limit = min(args.max_samples, len(train_pool))
        ds = train_pool.select(range(limit))
    else:
        ds = train_pool
    print(
        f"[data] train_rows={len(ds)} eval_rows={len(eval_ds) if eval_ds is not None else 0} "
        f"columns={ds.column_names}",
        flush=True,
    )

    if "messages" not in ds.column_names:
        raise ValueError(f"Expected 'messages' column in {args.dataset_id}, got {ds.column_names}")

    def _format_batch(batch: dict[str, list[Any]]) -> dict[str, list[str]]:
        return {
            "text": [render_chat_text(text_tokenizer, msgs) for msgs in batch["messages"]]
        }

    ds = ds.map(_format_batch, batched=True, remove_columns=ds.column_names)
    if eval_ds is not None:
        eval_ds = eval_ds.map(_format_batch, batched=True, remove_columns=eval_ds.column_names)
    print(f"[data] sample preview (first 300 chars):\n{ds[0]['text'][:300]}", flush=True)

    lr = args.lr if args.lr is not None else 2e-4
    sft_config = SFTConfig(**build_sft_config_kwargs(SFTConfig, args, lr=lr, use_bf16=use_bf16))

    trainer_cls = SFTTrainer
    if loop_wrapper is not None and args.gate_lr > 0:
        gate_params = [loop_wrapper.alpha, loop_wrapper.beta]
        gate_lr = args.gate_lr

        class GateLRSFTTrainer(SFTTrainer):
            def create_optimizer(self) -> Any:
                opt = super().create_optimizer()
                return split_gate_optimizer_groups(opt, gate_params, gate_lr)

        trainer_cls = GateLRSFTTrainer
        print(f"[loop] enabled dedicated gate_lr={gate_lr} for alpha/beta (main lr={lr})", flush=True)

    trainer_kwargs = build_sft_trainer_kwargs(
        trainer_cls,
        model=model,
        text_tokenizer=text_tokenizer,
        train_dataset=ds,
        eval_dataset=eval_ds,
        training_args=sft_config,
        max_seq_length=args.max_seq_length,
    )
    trainer = trainer_cls(**trainer_kwargs)

    gate_trajectory: list[dict[str, Any]] = []
    if loop_wrapper is not None:
        class GateTelemetryCallback(TrainerCallback):
            def on_log(self, cb_args: Any, state: Any, control: Any, logs: Any = None, **kwargs: Any) -> None:
                snap = loop_wrapper.gate_summary()
                snap["step"] = int(state.global_step)
                gate_trajectory.append(snap)
                print(
                    f"[gate step={snap['step']}] alpha_tanh={snap['alpha_tanh']} "
                    f"beta_tanh={snap['beta_tanh']} loop_up_norm={snap['loop_up_norm']}",
                    flush=True,
                )

        trainer.add_callback(GateTelemetryCallback())

    if args.responses_only:
        try:
            from unsloth.chat_templates import train_on_responses_only

            trainer = train_on_responses_only(
                trainer,
                instruction_part="<|im_start|>user\n",
                response_part="<|im_start|>assistant\n",
            )
            print("[sft] enabled train_on_responses_only (Qwen <|im_start|> markers)", flush=True)
        except Exception as exc:
            print(f"[warn] train_on_responses_only skipped: {exc}", flush=True)

    resume_ckpt = resolve_resume_checkpoint(args.output_dir, args.resume_from_checkpoint)
    if resume_ckpt:
        print(f"[sft] resuming from checkpoint: {resume_ckpt}", flush=True)
    result = trainer.train(resume_from_checkpoint=resume_ckpt)
    out_metrics: dict[str, Any] = {
        "stage": "sft",
        "rows": len(ds),
        "eval_rows": len(eval_ds) if eval_ds is not None else 0,
        "global_step": result.global_step,
        "training_loss": float(result.training_loss),
        "train_runtime_sec": round(float(result.metrics.get("train_runtime", 0.0)), 2),
        "train_steps_per_sec": round(float(result.metrics.get("train_steps_per_second", 0.0)), 4),
    }
    if gate_trajectory:
        out_metrics["gate_trajectory"] = gate_trajectory
    if eval_ds is not None:
        import math

        eval_ts = parse_loop_choices(args.eval_loops, max(parse_loop_choices(args.train_loops, args.num_loops)))
        if loop_wrapper is None:
            eval_res = trainer.evaluate()
            eval_loss = float(eval_res["eval_loss"])
            out_metrics["eval_loss"] = round(eval_loss, 6)
            out_metrics["eval_perplexity"] = round(math.exp(min(eval_loss, 20.0)), 4)
            print(
                f"[eval T=1] eval_loss={out_metrics['eval_loss']} eval_ppl={out_metrics['eval_perplexity']}",
                flush=True,
            )
        else:
            eval_by_t: dict[str, dict[str, float]] = {}
            for t_val in eval_ts:
                loop_wrapper.set_active_loops(t_val)
                eval_res = trainer.evaluate()
                ev_loss = float(eval_res["eval_loss"])
                ev_ppl = round(math.exp(min(ev_loss, 20.0)), 4)
                eval_by_t[str(t_val)] = {"eval_loss": round(ev_loss, 6), "eval_perplexity": ev_ppl}
                print(f"[eval T={t_val}] eval_loss={ev_loss:.6f} eval_ppl={ev_ppl:.4f}", flush=True)
            loop_wrapper.set_active_loops(None)
            out_metrics["eval_by_t"] = eval_by_t
            primary_t = str(eval_ts[-1])
            out_metrics["eval_loss"] = eval_by_t[primary_t]["eval_loss"]
            out_metrics["eval_perplexity"] = eval_by_t[primary_t]["eval_perplexity"]
    return out_metrics


def run_dpo(
    args: argparse.Namespace,
    model: Any,
    text_tokenizer: Any,
    use_bf16: bool,
) -> dict[str, Any]:
    from datasets import load_dataset
    from trl import DPOConfig, DPOTrainer
    from unsloth import PatchDPOTrainer

    PatchDPOTrainer()

    if args.train_file:
        print(f"[data] loading pre-curated DPO file: {args.train_file}", flush=True)
        ds = load_dataset("json", data_files=args.train_file, split="train")
    else:
        print(f"[data] loading preferences_clean split from {args.dataset_id}", flush=True)
        ds = load_dataset(args.dataset_id, "preferences_clean", split="train")
    if args.max_samples > 0:
        limit = min(args.max_samples, len(ds))
        ds = ds.select(range(limit))
    print(f"[data] rows={len(ds)} columns={ds.column_names}", flush=True)

    def _format_dpo(example: dict[str, Any]) -> dict[str, str]:
        prompt_val = example.get("prompt", "")
        prompt_text = format_dpo_field(text_tokenizer, prompt_val) if prompt_val else ""
        chosen_text = format_dpo_field(text_tokenizer, example["chosen"])
        rejected_text = format_dpo_field(text_tokenizer, example["rejected"])
        return {
            "prompt": prompt_text,
            "chosen": chosen_text,
            "rejected": rejected_text,
        }

    ds = ds.map(_format_dpo, remove_columns=ds.column_names)
    lr = args.lr if args.lr is not None else 5e-6
    dpo_params = inspect.signature(DPOConfig.__init__).parameters
    dpo_raw: dict[str, Any] = {
        "output_dir": args.output_dir,
        "per_device_train_batch_size": args.batch_size,
        "gradient_accumulation_steps": args.grad_accum,
        "warmup_ratio": 0.1,
        "num_train_epochs": args.num_epochs,
        "max_steps": args.max_steps,
        "learning_rate": lr,
        "lr_scheduler_type": "cosine",
        "optim": "adamw_8bit",
        "fp16": not use_bf16,
        "bf16": use_bf16,
        "logging_steps": args.logging_steps,
        "save_strategy": "steps",
        "save_steps": args.save_steps,
        "save_total_limit": 2,
        "beta": 0.1,
        "max_length": args.max_seq_length,
        "max_prompt_length": args.max_seq_length // 2,
        "seed": args.seed,
        "report_to": "none",
    }
    dpo_config = DPOConfig(**{k: v for k, v in dpo_raw.items() if k in dpo_params})

    trainer_params = inspect.signature(DPOTrainer.__init__).parameters
    trainer_kwargs: dict[str, Any] = {
        "model": model,
        "ref_model": None,
        "args": dpo_config,
        "train_dataset": ds,
    }
    if "processing_class" in trainer_params:
        trainer_kwargs["processing_class"] = text_tokenizer
    elif "tokenizer" in trainer_params:
        trainer_kwargs["tokenizer"] = text_tokenizer

    trainer = DPOTrainer(**trainer_kwargs)
    resume_ckpt = resolve_resume_checkpoint(args.output_dir, args.resume_from_checkpoint)
    if resume_ckpt:
        print(f"[dpo] resuming from checkpoint: {resume_ckpt}", flush=True)
    result = trainer.train(resume_from_checkpoint=resume_ckpt)
    return {
        "stage": "dpo",
        "rows": len(ds),
        "global_step": result.global_step,
        "training_loss": float(result.training_loss),
    }


def save_and_export(
    args: argparse.Namespace,
    model: Any,
    raw_tokenizer: Any,
    text_tokenizer: Any,
    metrics: dict[str, Any],
    loop_wrapper: Any = None,
) -> None:
    out_dir = Path(args.output_dir)
    adapter_dir = out_dir / "final_adapter"
    adapter_dir.mkdir(parents=True, exist_ok=True)

    print(f"[save] saving LoRA adapter to {adapter_dir}", flush=True)
    model.save_pretrained(str(adapter_dir))
    raw_tokenizer.save_pretrained(str(adapter_dir))

    if loop_wrapper is not None:
        import torch

        loop_state = {
            "shared_weights": True,
            "alpha": loop_wrapper.alpha.detach().cpu(),
            "beta": loop_wrapper.beta.detach().cpu(),
            "loop_down": loop_wrapper.loop_down.state_dict() if loop_wrapper.loop_down is not None else None,
            "loop_up": loop_wrapper.loop_up.state_dict() if loop_wrapper.loop_up is not None else None,
            "summary": loop_wrapper.gate_summary(),
        }
        torch.save(loop_state, adapter_dir / "loop_state.pt")
        print(f"[loop] saved loop_state.pt: {json.dumps(loop_state['summary'])}", flush=True)

    summary_path = adapter_dir / "run_summary.json"
    summary = {
        "model_id": args.model_id,
        "adapter_path": args.adapter_path,
        "dataset_id": args.dataset_id,
        "max_seq_length": args.max_seq_length,
        "lora_r": args.lora_r,
        "lora_alpha": args.lora_alpha,
        "num_loops": args.num_loops,
        "train_loops": parse_loop_choices(args.train_loops, args.num_loops),
        "eval_loops": parse_loop_choices(args.eval_loops, max(parse_loop_choices(args.train_loops, args.num_loops))),
        "loop_layers": args.loop_layers if loop_wrapper is not None else 0,
        "loop_rank": args.loop_rank if loop_wrapper is not None else 0,
        "gate_lr": args.gate_lr,
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "metrics": metrics,
    }
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    if args.bundle_path:
        bundle = pack_directory(adapter_dir, Path(args.bundle_path))
        size_mb = bundle.stat().st_size / (1024**2)
        print(f"[bundle] packed adapter archive: {bundle} ({size_mb:.1f} MB)", flush=True)

    if args.drive_backup_dir:
        drive_dest = Path(args.drive_backup_dir) / adapter_dir.name
        drive_dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(adapter_dir, drive_dest, dirs_exist_ok=True)
        print(f"[drive] mirrored adapter to {drive_dest}", flush=True)

    if args.hf_push_repo:
        hf_token = os.environ.get("HF_TOKEN", "")
        if not hf_token:
            print("[warn] --hf-push-repo set but HF_TOKEN env var is empty; skipping push", flush=True)
        else:
            print(f"[hub] pushing adapter to {args.hf_push_repo}", flush=True)
            model.push_to_hub(args.hf_push_repo, token=hf_token)
            raw_tokenizer.push_to_hub(args.hf_push_repo, token=hf_token)

    if args.export_gguf:
        gguf_dir = out_dir / f"gguf_{args.export_gguf}"
        gguf_dir.mkdir(parents=True, exist_ok=True)
        print(f"[gguf] exporting merged GGUF ({args.export_gguf}) to {gguf_dir}", flush=True)
        model.save_pretrained_gguf(
            str(gguf_dir),
            text_tokenizer,
            quantization_method=args.export_gguf,
        )


def maybe_unassign_colab(enabled: bool) -> None:
    if not enabled:
        return
    try:
        from google.colab import runtime  # type: ignore[import-not-found]

        print("[colab] unassigning runtime to stop Compute Unit billing", flush=True)
        runtime.unassign()
    except Exception as exc:
        print(f"[colab] auto-unassign unavailable: {exc}", flush=True)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    t0 = time.monotonic()
    try:
        use_bf16 = print_gpu_info()
        model, raw_tokenizer, text_tokenizer, loop_wrapper = load_model_and_tokenizer(args)
        trainable_params = sum(p.numel() for p in model.parameters() if p.requires_grad)
        if args.stage == "sft":
            metrics = run_sft(args, model, text_tokenizer, use_bf16, loop_wrapper=loop_wrapper)
        else:
            metrics = run_dpo(args, model, text_tokenizer, use_bf16)
        import torch

        metrics["trainable_params"] = trainable_params
        metrics["peak_vram_gb"] = round(torch.cuda.max_memory_allocated() / (1024**3), 2)
        metrics["elapsed_sec"] = round(time.monotonic() - t0, 1)
        if loop_wrapper is not None:
            metrics["loop"] = loop_wrapper.gate_summary()
        print(f"[done] metrics={json.dumps(metrics)}", flush=True)
        save_and_export(args, model, raw_tokenizer, text_tokenizer, metrics, loop_wrapper=loop_wrapper)
        return 0
    finally:
        maybe_unassign_colab(args.auto_unassign)


if __name__ == "__main__":
    raise SystemExit(main())
