---
description: Analyze technical limitations and frame explicit conflict and architectural decision points with options, evidence, recommended defaults, flip conditions, and verification experiments.
---

# Limitations and conflict decision-point analysis

Separate directly observed evidence from analytical inference; cite the exact source work and section for every factual claim.

## 1. Structured limitations

- **Per-work limitations**:
  - Theoretical or modeling assumptions that break under real-world distributions.
  - Scaling, latency, memory, or compute bottlenecks.
  - Evaluation gaps (narrow datasets, weak baselines, missing ablations, or synthetic-only benchmarks).
  - Engineering and reproducibility gaps (missing code, undocumented hyperparameters, fragile tuning).
- **Cross-work blind spots**: structural problems that *none* of the reviewed approaches adequately solve.

## 2. Conflict and decision points

Surface where the reviewed works contradict each other or force mutually exclusive engineering trade-offs (e.g., quality vs. latency, offline training cost vs. online memory, generality vs. specialization, simplicity vs. throughput).

Structure every **Decision Point** consistently:
- **Conflict**: the exact disagreement or trade-off, citing the competing works.
- **Options**: concrete alternatives aligned with each approach (and a viable hybrid if warranted), stating strengths, costs, and failure modes.
- **Recommended Default**: the safest baseline choice for typical production conditions.
- **Flip Conditions**: measurable quantitative or operational thresholds under which the recommendation switches.
- **Verification Experiment**: the smallest, fastest benchmark or ablation to settle the decision on the user's own workload.
