# Graph Engineering Design (`kentc-agent` & `kentc-breezeman`)

## 1. Philosophy: Declarative Dataflow Graph, Not Control-Flow FSM

Traditional agent frameworks often encode multi-step work as rigid **Control-Flow Finite-State Machines (FSMs)** with dozens of transition edges, retry loops, and pause/resume state machines. In long-running autonomous research, control-flow FSMs introduce high glue-code overhead and brittle failure modes (e.g., transient conditions triggering permanent `PAUSE` locks).

`kentc-breezeman` adopts a radically simpler, higher-leverage architecture built on **four minimal primitives**:

1. **Folder** — co-located graph definition and per-node prompts (`graphs/<name>/`).
2. **Prompt** — one standalone, human-editable Markdown file per loop (`*.prompt.md`).
3. **Scheduler** — native Breezeman task scheduling (staggered execution, zero custom graph engine).
4. **`graph.yaml`** — declarative single source of truth for topology, isolation boundaries, budgets, triggers, and contracts.

> **Core Principle**: *Filesystem as State · Markdown as Prompt · YAML as Topology · Deterministic CLI as Judge.*

### Convergence with Industry Best Practices

| Source | Principle Adopted | Implementation in `kentc-breezeman` |
| :--- | :--- | :--- |
| **Google DeepMind** (*AlphaEvolve / FunSearch*) | Multi-axis evolutionary pods + deterministic ground-truth verifier | Orthogonal `explorer` pods feed a deterministic CLI verifier (`grade.py`); `reducer` merges verified `KEEP` artifacts |
| **Anthropic** (*Building Effective Agents*) | Thin Graph, Thick Node; fresh-context execution | Zero FSM runtime; each node runs as a native agent task with `context_mode: fresh` |
| **OpenAI** (*Codex / SWE-agent*) | Isolated write boundaries + compact state handoffs | Per-node `write_scope` enforced at tool layer + post-run git audit; compact `STATUS.md` & `LEADERBOARD.md` |
| **Dagster** (*Asset Graph*) | Event-driven freshness instead of blind polling | `trigger: on_upstream_change` skips reducer runs at **0 tokens** when upstream `outputs` have not changed |

---

## 2. Topology & Co-Located Layout

Every graph lives in its own self-contained folder under `<workspace>/graphs/<graph-name>/`:

```text
graphs/
└── alpha-search-billionary-opt/
    ├── graph.yaml                  # Topology, schedules, budgets, write_scope, contracts
    ├── v16-trend-macd.prompt.md    # Explorer Pod 1
    ├── v16-vix-macro.prompt.md     # Explorer Pod 2
    ├── v16-intraday.prompt.md      # Explorer Pod 3
    └── v16-integrator.prompt.md    # Meta-Reducer Pod 4
```

### Closed-Loop Map → Verify → Reduce Dataflow

```text
  [Explorer 1: trend_macd] ──┐
  [Explorer 2: vix_macro ] ──┼──► (Deterministic Verifier: grade.py) ──► [Reducer: integrator] ──► LEADERBOARD.md
  [Explorer 3: intraday  ] ──┘           only KEEP artifacts                    │
             ▲                                                                  │
             └────────────────── ↺ Closed-loop steering feedback ───────────────┘
```

- **Decoupled Nodes**: Pods communicate exclusively through versioned artifacts on disk (`result.json`, `daily_returns.csv`, `LEADERBOARD.md`). Any pod can fail, be paused, or be added without breaking the rest of the graph.
- **Closed-Loop Feedback**: The reducer writes steering notes into `contracts.feedback_board` (`LEADERBOARD.md`), which explorer pods read on their next fresh wake-up.

---

## 3. `graph.yaml` Schema & Runtime Semantics

Parsed and validated by [`parse_graph_yaml`](../src/kentc_breezeman/graphs.py) and synced idempotently into native Breezeman tasks by [`sync_graph_to_tasks`](../src/kentc_breezeman/graphs.py).

```yaml
name: alpha-search-billionary-opt
version: 1
description: Multi-pod dataflow graph for v16 alpha search.

contracts:
  verifier_cmd: "python3 lab/v16/grade.py {exp_dir}"
  feedback_board: lab/v16/LEADERBOARD.md
  auto_revert_violations: true

nodes:
  - id: v16-trend-macd
    role: explorer                        # explorer | reducer
    prompt_file: v16-trend-macd.prompt.md # resolved next to graph.yaml
    workspace: "."
    write_scope:
      - lab/v16/pods/trend_macd/
    read_only_inputs:
      - data/market_data/
      - lab/v16/bkm_v15_returns.csv
      - lab/v16/LEADERBOARD.md
    outputs:
      - lab/v16/pods/trend_macd/MACD-*/result.json
    budget:
      max_daily_runs: 12                  # hard daily UTC run cap
      stale_cooldown_after: 4             # double interval after N consecutive REJECTs
    schedule:
      enabled: true
      interval_min: 45
      context_mode: fresh                 # fresh | continuous
      trigger: interval                   # interval | on_upstream_change
      skill: null

  - id: v16-integrator
    role: reducer
    depends_on: [v16-trend-macd]
    prompt_file: v16-integrator.prompt.md
    workspace: "."
    write_scope:
      - lab/v16/integrator/
      - lab/v16/LEADERBOARD.md
    budget:
      max_daily_runs: 12
    schedule:
      enabled: true
      interval_min: 30
      context_mode: fresh
      trigger: on_upstream_change         # watches depends_on outputs; 0-token skip if idle
      skill: null
```

---

## 4. Runtime Guardrails & Efficiency Mechanisms

### 4.1 Three-Layer `write_scope` Isolation
1. **Hard Tool-Layer Enforcement (`kentc_agent/adapters/tools.py`)**: `ToolContext.allowed_write_roots` confines every `write` and `edit` call via `inside()`. Any path outside `write_scope` raises `ToolError` immediately. Both directory scopes (`lab/v16/pods/trend_macd/`) and exact file scopes (`lab/v16/LEADERBOARD.md`) are supported.
2. **Soft Pinned Requirements (`kentc_breezeman/graphs.py`)**: `Sync to Tasks` automatically writes `HARD WRITE_SCOPE`, `READ-ONLY INPUTS`, and `VERIFIER` into each task's pinned `requirements` so constraints survive compaction.
3. **Post-Run Git Audit & Auto-Revert (`kentc_breezeman/graphs.py` + `runtime.py`)**: Covers shell (`bash`) side effects. Before dispatch, `tick_schedules` snapshots `git status --porcelain`; on completion, `audit_write_scope` checks newly modified/untracked files against `write_scope`, flags `last_status = "scope_violation"`, and reverts tracked violations via `git checkout --` when `auto_revert_violations: true`.

### 4.2 Stateless Fresh Context (`context_mode: fresh`)
Before dispatching a scheduled run with `context_mode: fresh`, `Runtime.tick_schedules` calls `chat.clear_context("all")`.
- **Preserved**: session journal on disk (available to Dreaming and transcript views), pinned `requirements`, `skill`, and `allowed_write_roots`.
- **Cleared**: prior live messages and compaction checkpoints, preventing context drift and reducing token usage on long-running loops.

### 4.3 Asset-Driven Trigger (`trigger: on_upstream_change`)
During `sync_graph_to_tasks`, any node with `trigger: on_upstream_change` collects `outputs` globs from all nodes listed in `depends_on` into `schedule.watch_globs`. Before waking the LLM, `tick_schedules` runs `upstream_changed(workspace, watch_globs, last_run)`:
- If no matching file is newer than `last_run`, the run is skipped with `last_status = "skipped_idle"` (**zero tokens consumed**).
- As soon as an upstream pod writes a new artifact, the reducer wakes on the next tick.

### 4.4 Daily Budget & Adaptive Cooldown (`budget`)
- **`max_daily_runs`**: Tracked per UTC date (`daily_run_date`, `daily_runs`). Once reached, subsequent due ticks settle as `budget_reached` without invoking the LLM.
- **`stale_cooldown_after`**: After a successful run, `detect_run_verdict` scans `result.json` files updated during the run inside `write_scope`:
  - `REJECT` increments `stale_streak`; once `stale_streak >= stale_cooldown_after`, `interval_min` doubles (capped at `4x base_interval_min`).
  - `KEEP` resets `stale_streak = 0` and immediately restores `interval_min = base_interval_min`.

---

## 5. Breezeman UI & API Surface

### REST Endpoints (`src/kentc_breezeman/app.py`)
- `GET /api/graphs` — list valid graphs under `graphs/*/graph.yaml`.
- `GET /api/graphs/{name}` — load `graph.yaml`, parsed topology, and all sibling `*.md` prompts.
- `PUT /api/graphs/{name}` — validate YAML + dependencies and atomically save `graph.yaml` and sibling prompts.
- `DELETE /api/graphs/{name}` — remove a graph folder.
- `POST /api/graphs/{name}/sync` — idempotently create/update native Breezeman tasks, schedules, pinned requirements, and `write_scope`.

### Web Workspace (`web/breezeman/`)
- **Left Panel (`+ Graph`)**: Opens the Graph Stage containing the **Topology Visualizer** (`Explorers → Verifier Gate → Reducers` + feedback loop) and tabbed **YAML / Prompt Editor** (`Validate & Save`, `Sync to Tasks ↻`). Clicking any node in the visualizer jumps straight to its `.prompt.md` tab.
- **Collapsible Sidebar Groups**: Tasks synced from a graph are automatically grouped under a collapsible `GRAPH` header showing active count (`on/total`), a quick-open visualizer button (`↗`), and per-node role badges (`E` explorer / `R` reducer).
- **Live Panel & Clean Chat**: Tool calls, tool results, and reasoning stream in reverse chronological order (newest on top) in the right-hand Live panel, while the main chat displays only final LLM outputs.
