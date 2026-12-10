# Breezeman Dataflow Graph Template (v2)

Reference example for building a declarative `Loop × Loop` graph in Breezeman.

## Quick Start

1. Copy this directory into your workspace:
   ```bash
   cp -r examples/graph-template <your-workspace>/graphs/my-graph
   ```
2. Edit `graph.yaml` (`name`, `inputs`, `write_scope`, `post_hook`, `schedule`) and the co-located `*.prompt.md` files (or swap `prompt_file` for a reusable `skill: <name>` from `skills/`).
3. Open Breezeman, click **`+ Graph`**, select your graph in the left sidebar, and use **`▶ Run`** (single cycle) or **`▶ On`** (enable automatic scheduling).

## Core Primitives

- **`skill` / `prompt_file`**: *How* the node works (reusable skill or graph-local prompt).
- **`inputs`**: Soft read guidance injected into the node's pinned requirements (`role: path`).
- **`write_scope`**: Hard 3-layer write sandbox (`ToolContext` + pinned requirement + post-run git auto-revert).
- **`post_hook`**: Deterministic verifier run by Breezeman after each turn; writes `KEEP` / `REJECT` / `ERROR` to `.breezeman/graphs/<name>/events.jsonl`.
- **`schedule.trigger`**: `interval` (explorers), `on_event` + `when: "verdict == 'KEEP'"` (event-driven reducers with debounce & coalesced reruns), or `on_upstream_change` (glob freshness).
- **`budget`**: `max_daily_runs` + `stale_cooldown_after` adaptive backoff on consecutive `REJECT`s.
