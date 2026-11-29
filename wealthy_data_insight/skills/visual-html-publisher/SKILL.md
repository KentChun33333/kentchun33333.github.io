---
name: visual-html-publisher
description: Build and publish standalone interactive technical architecture walkthroughs with readable 2D layered or flow diagrams, progressive technical explanations, and GitHub Pages delivery.
---

# Visual HTML Publisher

## Objective

Request → technical model → visual architecture → standalone HTML → validation → GitHub commit → link.

Build visual technical documentation, not a decorative dashboard. Optimize for technical accuracy, clarity and presentation usability. Implementation complexity is acceptable; cognitive complexity is not.

## Reference design

Read the original architectural design reference for context:
- Repository: KentChun33333/kentchun33333.github.io
- Branch: kentc-agent-unified
- Path: kentc-agent/your-finanical-plan/doc/index.html

Primary style references (read these exact files on hugo before building):
- wealthy_data_insight/technology-qna-v10.html — vertical architecture stack, horizontal execution, concrete token/KV tiles, separated text rows and layer-entry corridors.
- wealthy_data_insight/knowledge-graph-landscape-v5.html — technical diagrams with semantic icons, canonical IDs, typed graph nodes, evidence records, bounded retry and hot/cold versioned facts.

These two committed HTML files are the primary style references and supersede earlier versions. Inspect their actual CSS, SVG geometry, controls and frame data. Reuse the design language, not domain-specific examples or incidental defects; the validation rules below take precedence over reference code.

Use the reference design language, not its domain-specific content or metrics.

## 1. Technical design

- Identify audience, question, architecture boundary, inputs, outputs, state and control flow.
- Establish an accurate technical model before drawing.
- Show concrete mechanisms, data structures, interfaces, lifecycle, failure paths and trade-offs where relevant.
- Distinguish actual implementation facts from illustrative architecture and assumptions.
- Explain pros, cons and appropriate use cases for comparisons.
- Avoid invented performance numbers, guarantees, vendor claims or misleading simplifications.
- For revisions, read the existing HTML and preserve requested content and behavior.

## 2. Visual architecture

- Use 2D stack diagrams for architectural layers; 2D flow diagrams for processes, branching and feedback loops.
- Default to vertical architecture layers with left-to-right execution within each layer. Use parallel swimlanes for independent processing paths; choose another orientation when clearer.
- Prefer aligned nodes, explicit layer boundaries, orthogonal connectors and readable labels.
- Route arrows around nodes; distinguish data, control and feedback paths. Inter-layer arrows should connect to an appropriate layer-level pipeline, group boundary or explicit input/output port instead of forcing a connection to the first internal component. Preserve actual dependency semantics.
- HARD CONSTRAINT: no connector or arrowhead may intersect titles, subtitles, layer headings, node labels, icons, data tiles, or unrelated nodes. Reserve whitespace corridors for connectors, with outer gutters for feedback loops. Use orthogonal paths; terminate at real boundaries. Avoid ambiguous shared routes, overlapping arrow segments and arrows hidden under boxes.
- Separate node title, subtitle, icon and internal data rows with sufficient padding. Increase node or lane dimensions instead of squeezing text. Maintain balanced spacing and align common baselines.
- Use fixed-coordinate SVG viewBox geometry, with responsive scaling or horizontal scrolling when labels would otherwise become unreadable.
- Use stable geometry across frames. Highlight one meaningful technical transition at a time.
- Use realistic technical labels and short sublabels rather than generic process boxes.
- Show technical mechanisms through concrete illustrative data transformations: token tiles A–F and T1–T3, source IDs mapped to canonical IDs, typed graph vertices/edges, query or evidence records, document chunks, event IDs, case overlays and versioned snapshots. Select examples appropriate to the domain. Prefer visible before/after state and meaningful data structures over abstract prose. Label fabricated examples as illustrative; never expose confidential records.
- Use professional inline SVG outline icons for databases, documents, search, graph traversal, compute, queues, access control and versioning. Keep icons secondary and reserve their own space. Use color and labels together to distinguish reused/new data, canonical/provisional facts, and current/completed steps.
- Left panel: sliding, collapsible walkthrough controls, numbered clickable steps, progress and playback. Preserve a visible reopen affordance. On mobile, collapse vertically.
- Right panel: large, balanced SVG architecture stage with restrained, semantically meaningful outline icons. Icons must not compete with labels or obstruct connectors.
- Provide zoom in/out, Fit, and optional Focus step controls. Use the full diagram by default; focus on the active node group when useful, preserving the underlying geometry. Keep the zoom state visible and reversible.
- Remove the redundant bottom step caption. Keep concise step details in the collapsible walkthrough panel, not below the diagram.
- Below diagram: retain only useful technical notes or trade-off cards, not duplicated step narration.
- Default design: white panels, light neutral background, navy typography, red active, green established, blue data/state. No gratuitous decoration.
- Prioritize legibility over fitting everything on one screen.

## 3. Implementation

- Standalone HTML with embedded CSS, SVG and vanilla JavaScript; no iframe, CDN or external runtime.
- Manual playback by default; previous/next, play/pause, restart, direct step selection and keyboard navigation.
- Stop autoplay at the final step and when switching topics. For multi-topic pages, provide explicit topic navigation. Keep playback and zoom controls available when the sidebar is collapsed.
- Scope SVG IDs and markers uniquely across diagrams.
- Ensure conditional paths do not imply mutually exclusive branches executed together.
- Use accessible controls, descriptive SVG titles, visible keyboard focus and reduced-motion support.
- Keep technical details available without cluttering each diagram frame.

## 4. Validation

- Check HTML and JavaScript syntax; check unique IDs, referenced elements and frame targets.
- Inspect every connector endpoint, lane boundary, label, and potential overlap. Run geometric collision checks for connector segments and arrowheads against text bounds (including layer headings), icons, data elements and unrelated node rectangles. Reserve clearance; check internal graph edges as well as primary flow arrows. Verify content fits its parent box and viewBox.
- Inspect connector-to-connector intersections, accidental overlaid paths, direction and endpoints. Do not treat a text-only bounding-box estimate as proof of complete visual correctness.
- When browser access is available, measure actual SVG text and element bounds after fonts load and inspect desktop/mobile screenshots, expanded/collapsed, Fit and Focus. Otherwise report static geometry estimates separately from unverified rendering. Fix detected collisions before publishing.
- Check branch semantics, step transitions, restart and topic navigation.
- Validate collapse/reopen, zoom limits, Fit, focus-step framing, icon/label spacing, and mobile overflow. Ensure controls stay usable when the sidebar is collapsed.
- If browser tools are available, render desktop and mobile layouts and exercise controls before publishing.
- Record which checks were actually performed; never claim browser or deployment verification without evidence.

## 5. Publish

Default target:
- Repository: KentChun33333/kentchun33333.github.io
- Branch: hugo
- Directory: wealthy_data_insight/

Use the GitHub connector directly. Fetch reference files from their exact branch. Create new standalone filenames for new topics, increment version suffixes for revisions, and preserve earlier versions. Do not overwrite existing files without explicit approval. Do not clone, force-push or modify unrelated files. A publication request authorizes the corresponding new-file commit; if publication was not requested or previously authorized for the task, obtain approval. Do not publish sensitive or internal data to a public repository.

Commit with a concise descriptive message and verify the returned commit SHA. Fetch the committed file when possible to check content integrity.

## 6. Deliver

Return a clickable URL:
https://kentchun33333.github.io/wealthy_data_insight/<filename>.html

Include a brief summary, commit SHA and validation status. Distinguish successful GitHub commit from verified GitHub Pages deployment. If the site is not verified, say so. Never promise future background work.

## Definition of done

A self-contained, technically accurate walkthrough with readable 2D architecture, concrete technical data examples, meaningful icons, collision-free connector routing verified to the extent possible, purposeful progressive disclosure, confirmed repository commit (when requested), and the corresponding link.
