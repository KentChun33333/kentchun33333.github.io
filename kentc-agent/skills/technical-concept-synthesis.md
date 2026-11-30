---
description: Audit technical explainers for accuracy and clarity, and synthesize a cross-source conceptual guide covering intellectual lineage, algorithm intuition, invariants, and core terminology.
---

# Technical concept synthesis and clarity audit

## 1. Clarity and fidelity audit

Evaluate existing technical explainers or visual summaries across four axes:
- **Completeness**: core algorithms, architectural components, and implementation details are all present.
- **Clarity**: diagrams, labels, and narration are self-explanatory without undefined jargon.
- **Fidelity**: formulas, metrics, and component names match primary sources (re-read source material only where something looks ambiguous or unsupported).
- **Structural integrity**: code blocks, scripts, and interactive elements are well-formed.

Report concrete, file-specific defects whenever revision is needed rather than vague criticism.

## 2. Cross-source conceptual guide

Organize the synthesis for high-density reading:
1. **Landscape & Lineage**: how the reviewed works connect — shared problem framing, intellectual genealogy, and a concise side-by-side comparison table.
2. **Algorithms Explained**: for each work, separate:
   - *Intuition* (one-sentence mental model),
   - *Mechanics* (why the core steps work),
   - *Invariants & Complexity* (conditions required for the mechanism to hold).
3. **Core Concepts Glossary**: crisp definitions of key domain terms, notations, and primitives with source citations.
4. **Recommended Reading Path**: the optimal order to study the works and what to watch for in each diagram or algorithm.
