---
description: Dissect an academic or systems paper into grounded core algorithms, architectural components, quantitative ablations, and reference code implementations.
---

# Technical paper dissection

Ground every technical claim, formula, and metric in explicit section, equation, table, or page citations from the paper. Separate directly stated paper facts from analytical interpretation.

## 1. Core algorithms

- State the exact problem formulation (inputs, outputs, objective or update rule).
- Break the algorithm into numbered execution steps or concise pseudocode.
- Report time/space complexity and key mathematical invariants where stated; mark unstated complexities explicitly instead of guessing.

## 2. Related components and data flow

- Identify the major system modules, data structures, and control/data handoffs end to end.
- Capture key hyperparameters, architectural constraints, and ablation numbers that prove which component drives the gain.

## 3. Code implementations

- Record the official repository URL and notable module/file structure if reported in the paper.
- Provide a clean, readable reference snippet (Python/PyTorch-style) capturing the core algorithmic kernel. Always label reconstructed code explicitly as an *Illustrative Reference Implementation* when not copied verbatim from an official repo.

## 4. Verification discipline

- When producing code or self-contained interactive explainers, check script syntax (`node --check` for JS or `python3 -m py_compile` for Python) and confirm every referenced DOM ID or symbol exists before delivering.
