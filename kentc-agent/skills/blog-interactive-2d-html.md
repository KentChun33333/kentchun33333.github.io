---
description: Build a self-contained technical-blog HTML explainer with clean editorial typography, light/dark themes, and flat interactive 2D SVG diagrams (no 3D or isometric animation).
---

# Technical blog HTML with interactive 2D SVG diagrams (single-file)

Produce a calm, high-readability editorial technical article (Distill / engineering-blog style) with interactive **flat 2D** diagrams. The HTML file must open directly from disk (`file://`) with zero external network dependencies.

## 1. Editorial blog layout & visual theme

- **Reading column**: centered article column (`max-width: 820px`, generous line-height `1.65–1.75`) with an optional lightweight sticky Table of Contents on wide viewports (≥ 1100 px) that collapses cleanly into a top jump bar on smaller screens.
- **Typography**: clean system sans-serif (`system-ui, -apple-system, "Segoe UI", sans-serif`) for headings and prose; monospace (`"JetBrains Mono", ui-monospace, SFMono-Regular, monospace`) for equations, complexity tags, and code blocks.
- **Calm editorial palette (CSS variables only)**:
  - Light theme: crisp off-white canvas (`--bg: #fcfcfb`), card surface (`--surface: #f5f4f0`), subtle hairline border (`--border: #e2dfd7`), deep charcoal text (`--ink: #1b1b18`), muted secondary text (`--muted: #5c5a54`), one primary accent (`--accent: #2563eb`, `--accent-soft: #dbeafe`), plus muted semantic tints for active/highlight/warning states.
  - Dark theme (`:root[data-theme="dark"]`): override the exact same CSS custom properties. Never hard-code hex colors inside SVG attributes — always reference `var(--...)`.
- **Header & metadata strip**: article title, concise subtitle/takeaway, metadata chips (authors, year, venue, source/code links), and a clean light/dark theme toggle button.

## 2. Flat 2D interactive SVG diagrams (no 3D, no looping animation)

- **Strict 2D geometry**: orthogonal top-to-bottom or left-to-right flowcharts, block diagrams, or layered architecture grids inside a responsive `<svg viewBox="...">` (`width: 100%; height: auto`). Use rounded rectangles (`rx="8"`), crisp 1.5 px strokes, `<marker>` arrowheads, and grouped sub-blocks with dashed container borders. **Do not** use 3D projections, isometric boxes, flying packet animations, or continuous looping keyframes.
- **Zero label overlap**: keep explicit padding inside boxes (≥ 14 px) and spacing between nodes (≥ 32 px); split long labels cleanly across `<tspan>` lines.
- **Focused, useful interactivity**:
  1. **Step-through walkthrough**: Back / Next buttons, numbered step pills, and `←` / `→` keyboard shortcuts (ignoring inputs) that highlight the active 2D node(s) and edge(s) (`stroke-width` + accent fill), dim inactive elements (`opacity: 0.32`), and update a synced explanation caption + metric chips directly below the SVG.
  2. **Click-to-inspect nodes**: clicking any 2D block in the SVG highlights it and displays its role, inputs/outputs, complexity or key equation, and section citation in an inline inspector card.
  3. **Reading aids**: interactive tabs where helpful (e.g., Algorithm / Pseudocode / Reference Code), one-click Copy buttons for code blocks, and collapsible `<details>` notes for proofs or ablation tables.
- **Restrained motion**: fast CSS property transitions (`150–180ms ease`) on `opacity`, `fill`, and `stroke` only; honor `@media (prefers-reduced-motion: reduce)`.

## 3. Code & technical content presentation

- Present core algorithms in cleanly styled numbered steps or fenced monospace blocks with syntax-neutral high-contrast framing and a Copy button.
- Use clean, zebra-striped or hairline tables (`overflow-x: auto` wrapper) for component breakdowns, complexity comparisons, and ablation numbers with explicit section/page citations.
- Guard interactive widgets in isolated initialization blocks (`try/catch`) so a script error in one widget can never blank the readable article.

## 4. Verification before delivering

- Confirm the file has zero external CDN/font/script links and opens cleanly via `file://`.
- Extract every `<script>` block and verify valid JS syntax (`node --check` when available, or Python structural check).
- Confirm every ID referenced by `getElementById` / `querySelector` exists in the HTML markup.
- Verify no horizontal overflow at narrow viewports (`390px`) and full legibility in both light and dark modes (or explicitly note visual checks not run in a real browser).
