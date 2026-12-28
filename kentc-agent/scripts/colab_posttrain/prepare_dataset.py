#!/usr/bin/env python3
"""Local (0-CU) dataset downloader, curator, and packer for Colab post-training.

Runs on your local machine (e.g. M3 Ultra Mac) to download `aimar00/OpenFrontier-10K`,
normalize & filter examples, optionally mix verified local `kentc-agent` traces,
print length statistics, and emit a compact `.jsonl.gz` file ready for fast
`colab upload`.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import random
from pathlib import Path
from typing import Any

DEFAULT_DATASET_ID = "aimar00/OpenFrontier-10K"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Curate and pack OpenFrontier-10K locally into .jsonl.gz for Colab upload."
    )
    parser.add_argument(
        "--stage",
        choices=["sft", "dpo", "rollouts"],
        default="sft",
        help="Dataset stage to prepare: sft (train), dpo (preferences_clean), or rollouts.",
    )
    parser.add_argument(
        "--dataset-id",
        default=DEFAULT_DATASET_ID,
        help=(
            f"Hugging Face dataset ID, or comma-separated specs with optional per-source cap "
            f"(e.g. 'aimar00/OpenFrontier-10K:800,WaltonFuture/Riemann-8K-SFT:200'). "
            f"Default: {DEFAULT_DATASET_ID}."
        ),
    )
    parser.add_argument(
        "--output",
        required=True,
        help="Destination path (.jsonl or .jsonl.gz), e.g. artifacts/datasets/openfrontier_sft_1000.jsonl.gz",
    )
    parser.add_argument(
        "--max-samples",
        type=int,
        default=1000,
        help="Maximum curated rows to keep (0 = keep all filtered rows).",
    )
    parser.add_argument(
        "--min-chars",
        type=int,
        default=64,
        help="Drop samples shorter than this total character count.",
    )
    parser.add_argument(
        "--max-chars",
        type=int,
        default=14000,
        help="Drop samples longer than this total character count (0 = no upper cap).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=3407,
        help="Deterministic shuffle seed.",
    )
    parser.add_argument(
        "--kentc-traces",
        default="",
        help="Optional glob pattern of local kentc-agent trace JSONL files to mix into SFT.",
    )
    parser.add_argument(
        "--dry-run-input",
        default="",
        help="Optional local JSONL file instead of downloading from Hugging Face (for testing).",
    )
    return parser.parse_args(argv)


def normalize_content(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item.strip())
            elif isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")).strip())
        return "\n".join(p for p in parts if p)
    return str(content).strip()


def normalize_messages(messages: Any) -> list[dict[str, str]]:
    if not isinstance(messages, list):
        return []
    cleaned: list[dict[str, str]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role", "")).strip()
        text = normalize_content(msg.get("content", ""))
        if role and text:
            cleaned.append({"role": role, "content": text})
    return cleaned


def curate_sft_row(row: dict[str, Any]) -> tuple[dict[str, Any] | None, int, str]:
    msgs = normalize_messages(row.get("messages"))
    if len(msgs) < 2:
        return None, 0, "too_few_turns"
    has_assistant = any(m["role"] == "assistant" for m in msgs)
    if not has_assistant:
        return None, 0, "no_assistant_turn"
    total_chars = sum(len(m["content"]) for m in msgs)
    return {"messages": msgs, "source": row.get("source", "openfrontier")}, total_chars, "ok"


def curate_dpo_row(row: dict[str, Any]) -> tuple[dict[str, Any] | None, int, str]:
    if row.get("is_infra_error") is True:
        return None, 0, "infra_error"
    chosen = row.get("chosen")
    rejected = row.get("rejected")
    if not chosen or not rejected:
        return None, 0, "missing_pair"

    def _norm(v: Any) -> Any:
        return normalize_messages(v) if isinstance(v, list) else normalize_content(v)

    c_norm = _norm(chosen)
    r_norm = _norm(rejected)
    if not c_norm or not r_norm or c_norm == r_norm:
        return None, 0, "degenerate_pair"

    prompt = row.get("prompt", "")
    p_norm = _norm(prompt) if prompt else ""
    total_chars = len(json.dumps(p_norm, ensure_ascii=False)) + len(
        json.dumps(c_norm, ensure_ascii=False)
    ) + len(json.dumps(r_norm, ensure_ascii=False))
    return {
        "prompt": p_norm,
        "chosen": c_norm,
        "rejected": r_norm,
        "rejected_reason": str(row.get("rejected_reason", "")),
    }, total_chars, "ok"


def curate_rollout_row(row: dict[str, Any]) -> tuple[dict[str, Any] | None, int, str]:
    prompt = normalize_content(row.get("prompt", ""))
    completion = normalize_content(row.get("completion", ""))
    if not prompt or not completion:
        return None, 0, "missing_text"
    total_chars = len(prompt) + len(completion)
    return {
        "group_id": row.get("group_id"),
        "prompt": prompt,
        "completion": completion,
        "passed": bool(row.get("passed", False)),
        "reward": float(row.get("reward", 0.0)),
        "advantage": float(row.get("advantage", 0.0)),
    }, total_chars, "ok"


def extract_kentc_trace_rows(glob_pattern: str) -> list[dict[str, Any]]:
    """Extract clean single-turn answer operations from local kentc-agent JSONL traces."""
    if not glob_pattern:
        return []
    rows: list[dict[str, Any]] = []
    for path in sorted(Path(".").glob(glob_pattern)):
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("type") != "operation" or rec.get("end") != "answer" or rec.get("error"):
                continue
            prompt = str(rec.get("input_context", {}).get("prompt", "")).strip()
            out = rec.get("output_context", {})
            reasoning = str(out.get("reasoning", "")).strip()
            content = str(out.get("content", "")).strip()
            if not prompt or not content:
                continue
            assistant = f"<think>\n{reasoning}\n</think>\n{content}" if reasoning else content
            rows.append(
                {
                    "messages": [
                        {"role": "user", "content": prompt},
                        {"role": "assistant", "content": assistant},
                    ],
                    "source": f"kentc_trace:{path.name}",
                }
            )
    return rows


def percentile(sorted_vals: list[int], p: float) -> int:
    if not sorted_vals:
        return 0
    idx = min(len(sorted_vals) - 1, max(0, int(round((len(sorted_vals) - 1) * p))))
    return sorted_vals[idx]


def curate_records(
    raw_rows: list[dict[str, Any]],
    stage: str,
    min_chars: int,
    max_chars: int,
    max_samples: int,
    seed: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    curate_fn = {
        "sft": curate_sft_row,
        "dpo": curate_dpo_row,
        "rollouts": curate_rollout_row,
    }[stage]

    seen_hashes: set[str] = set()
    kept: list[tuple[dict[str, Any], int]] = []
    dropped: dict[str, int] = {}

    for row in raw_rows:
        item, chars, reason = curate_fn(row)
        if item is None:
            dropped[reason] = dropped.get(reason, 0) + 1
            continue
        if chars < min_chars:
            dropped["too_short"] = dropped.get("too_short", 0) + 1
            continue
        if max_chars > 0 and chars > max_chars:
            dropped["too_long"] = dropped.get("too_long", 0) + 1
            continue
        digest = hashlib.sha256(
            json.dumps(item, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        if digest in seen_hashes:
            dropped["duplicate"] = dropped.get("duplicate", 0) + 1
            continue
        seen_hashes.add(digest)
        kept.append((item, chars))

    rng = random.Random(seed)
    rng.shuffle(kept)
    if max_samples > 0 and len(kept) > max_samples:
        kept = kept[:max_samples]

    items = [x[0] for x in kept]
    lengths = sorted(x[1] for x in kept)
    source_counts: dict[str, int] = {}
    for it in items:
        src = str(it.get("source", "unknown"))
        source_counts[src] = source_counts.get(src, 0) + 1
    stats = {
        "stage": stage,
        "raw_rows": len(raw_rows),
        "kept_rows": len(items),
        "sources": source_counts,
        "dropped": dropped,
        "char_len": {
            "min": lengths[0] if lengths else 0,
            "p50": percentile(lengths, 0.50),
            "p90": percentile(lengths, 0.90),
            "p99": percentile(lengths, 0.99),
            "max": lengths[-1] if lengths else 0,
        },
        "est_tokens_p90": round(percentile(lengths, 0.90) / 3.8),
        "est_tokens_max": round((lengths[-1] if lengths else 0) / 3.8),
    }
    return items, stats


def write_jsonl(items: list[dict[str, Any]], output_path: Path) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.suffix == ".gz":
        with gzip.open(output_path, "wt", encoding="utf-8") as fh:
            for item in items:
                fh.write(json.dumps(item, ensure_ascii=False) + "\n")
    else:
        with output_path.open("w", encoding="utf-8") as fh:
            for item in items:
                fh.write(json.dumps(item, ensure_ascii=False) + "\n")
    return output_path


def parse_dataset_specs(spec_str: str) -> list[tuple[str, int]]:
    """Parse 'repoA:800,repoB:200' into [(repo_id, quota_or_0), ...]."""
    specs: list[tuple[str, int]] = []
    for token in spec_str.split(","):
        tok = token.strip()
        if not tok:
            continue
        if ":" in tok:
            repo_id, quota_s = tok.rsplit(":", 1)
            specs.append((repo_id.strip(), int(quota_s.strip())))
        else:
            specs.append((tok, 0))
    return specs


def load_single_dataset(repo_id: str, stage: str) -> list[dict[str, Any]]:
    from datasets import load_dataset

    if stage == "sft":
        ds = load_dataset(repo_id, split="train")
    elif stage == "dpo":
        ds = load_dataset(repo_id, "preferences_clean", split="train")
    else:
        ds = load_dataset(repo_id, "rollouts", split="train")
    rows: list[dict[str, Any]] = []
    for row in ds:
        rec = dict(row)
        rec.setdefault("source", repo_id)
        rows.append(rec)
    return rows


def load_raw_rows(args: argparse.Namespace) -> list[dict[str, Any]]:
    if args.dry_run_input:
        p = Path(args.dry_run_input)
        opener = gzip.open if p.suffix == ".gz" else open
        with opener(p, "rt", encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    specs = parse_dataset_specs(args.dataset_id)
    if len(specs) == 1 and specs[0][1] == 0:
        return load_single_dataset(specs[0][0], args.stage)

    # Multi-source (or explicit quota) curation: filter & sample each source independently before merging
    combined: list[dict[str, Any]] = []
    for idx, (repo_id, quota) in enumerate(specs):
        src_raw = load_single_dataset(repo_id, args.stage)
        src_items, src_stats = curate_records(
            raw_rows=src_raw,
            stage=args.stage,
            min_chars=args.min_chars,
            max_chars=args.max_chars,
            max_samples=quota,
            seed=args.seed + idx,
        )
        print(
            f"[prep] source={repo_id} raw={src_stats['raw_rows']} "
            f"kept={src_stats['kept_rows']} (quota={quota or 'all'}) dropped={src_stats['dropped']}",
            flush=True,
        )
        combined.extend(src_items)
    return combined


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    print(f"[prep] loading {args.dataset_id} (stage={args.stage}) locally (0 Colab CU)...", flush=True)
    raw_rows = load_raw_rows(args)

    if args.stage == "sft" and args.kentc_traces:
        trace_rows = extract_kentc_trace_rows(args.kentc_traces)
        print(f"[prep] mixing {len(trace_rows)} local kentc-agent trace rows", flush=True)
        raw_rows.extend(trace_rows)

    items, stats = curate_records(
        raw_rows=raw_rows,
        stage=args.stage,
        min_chars=args.min_chars,
        max_chars=args.max_chars,
        max_samples=args.max_samples,
        seed=args.seed,
    )
    if not items:
        raise RuntimeError(f"Zero rows left after filtering! Stats: {json.dumps(stats)}")

    out_path = write_jsonl(items, Path(args.output))
    size_mb = out_path.stat().st_size / (1024**2)
    stats["output_path"] = str(out_path)
    stats["archive_size_mb"] = round(size_mb, 2)

    stats_path = out_path.with_suffix(out_path.suffix + ".stats.json")
    stats_path.write_text(json.dumps(stats, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"[prep] wrote {len(items)} rows -> {out_path} ({size_mb:.2f} MB)", flush=True)
    print(f"[prep] stats -> {stats_path}", flush=True)
    print(json.dumps(stats, indent=2, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
