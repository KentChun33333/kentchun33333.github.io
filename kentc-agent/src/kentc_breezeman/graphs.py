"""Declarative Dataflow Graph store (`graphs/<name>/graph.yaml` + sibling `*.prompt.md`).

Zero FSM engine: graphs are pure declarative topology + contracts that sync cleanly
into native Breezeman Tasks and Schedules.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import yaml

GRAPH_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
PROMPT_FILE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.md")
AUDIT_IGNORE_PREFIXES = (".kentc-agent/", "data/trader/logs/")


def _clean_graph_name(name: str) -> str:
    clean = name.strip()
    if not GRAPH_NAME_RE.fullmatch(clean):
        raise ValueError("graph name must use letters, digits, hyphens or underscores (1-64 chars)")
    return clean


def _clean_prompt_filename(filename: str) -> str:
    clean = filename.strip()
    if "/" in clean or "\\" in clean or ".." in clean or not PROMPT_FILE_RE.fullmatch(clean):
        raise ValueError(f"invalid prompt filename {filename!r} (must be a plain .md file next to graph.yaml)")
    return clean


def parse_graph_yaml(content: str) -> dict[str, Any]:
    """Parse and validate a declarative graph.yaml definition."""
    if not isinstance(content, str) or not content.strip():
        raise ValueError("graph YAML content cannot be empty")
    try:
        data = yaml.safe_load(content)
    except yaml.YAMLError as exc:
        raise ValueError(f"invalid YAML: {exc}") from None
    if not isinstance(data, dict):
        raise ValueError("graph.yaml must be a YAML mapping")
    nodes = data.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        raise ValueError("graph.yaml must define a non-empty `nodes` list")

    seen_ids: set[str] = set()
    normalized_nodes: list[dict[str, Any]] = []
    for idx, raw in enumerate(nodes):
        if not isinstance(raw, dict):
            raise ValueError(f"nodes[{idx}] must be an object")
        nid = str(raw.get("id") or "").strip()
        if not nid:
            raise ValueError(f"nodes[{idx}] missing required `id`")
        if nid in seen_ids:
            raise ValueError(f"duplicate node id {nid!r}")
        seen_ids.add(nid)
        prompt_file = str(raw.get("prompt_file") or "").strip()
        sched = raw.get("schedule") if isinstance(raw.get("schedule"), dict) else {}
        node_skill = str(raw.get("skill") or sched.get("skill") or "").strip() or None
        if not prompt_file and not node_skill:
            raise ValueError(f"node {nid!r} must define `prompt_file` or `skill`")
        interval = sched.get("interval_min", 60)
        try:
            interval_min = float(interval)
        except (TypeError, ValueError):
            raise ValueError(f"node {nid!r}: schedule.interval_min must be a number") from None
        if interval_min < 1:
            raise ValueError(f"node {nid!r}: schedule.interval_min must be >= 1")
        ctx_mode = str(sched.get("context_mode") or "fresh").strip().lower()
        if ctx_mode not in ("fresh", "continuous"):
            raise ValueError(f"node {nid!r}: schedule.context_mode must be 'fresh' or 'continuous'")
        trigger = str(sched.get("trigger") or "interval").strip().lower()
        if trigger not in ("interval", "on_upstream_change", "on_event"):
            raise ValueError(
                f"node {nid!r}: schedule.trigger must be 'interval', 'on_upstream_change', or 'on_event'"
            )
        trigger_when = str(sched.get("when") or "").strip() or None
        debounce_sec = float(sched.get("debounce_sec", 5.0))
        fallback_iv = sched.get("fallback_interval_min")
        fallback_interval_min = float(fallback_iv) if fallback_iv is not None else None
        raw_hook = raw.get("post_hook")
        post_hook: dict[str, Any] | None = None
        if isinstance(raw_hook, str) and raw_hook.strip():
            post_hook = {"cmd": raw_hook.strip(), "verdict_file": None, "timeout_sec": 120}
        elif isinstance(raw_hook, dict) and str(raw_hook.get("cmd") or "").strip():
            post_hook = {
                "cmd": str(raw_hook["cmd"]).strip(),
                "verdict_file": str(raw_hook["verdict_file"]).strip() if raw_hook.get("verdict_file") else None,
                "timeout_sec": int(raw_hook.get("timeout_sec") or 120),
            }
        # Support both named `inputs: {role: path}` and legacy `read_only_inputs: [path, ...]`
        inputs_map: dict[str, str] = {}
        read_only_inputs: list[str] = []
        raw_inputs = raw.get("inputs")
        if isinstance(raw_inputs, dict):
            for k, v in raw_inputs.items():
                ks, vs = str(k).strip(), str(v).strip()
                if ks and vs:
                    inputs_map[ks] = vs
                    read_only_inputs.append(vs)
        elif isinstance(raw_inputs, list):
            read_only_inputs.extend(str(x).strip() for x in raw_inputs if str(x).strip())
        for x in (raw.get("read_only_inputs") or []):
            xs = str(x).strip()
            if xs and xs not in read_only_inputs:
                read_only_inputs.append(xs)
        budget = raw.get("budget") if isinstance(raw.get("budget"), dict) else {}
        max_daily = budget.get("max_daily_runs")
        if max_daily is not None:
            try:
                max_daily = int(max_daily)
            except (TypeError, ValueError):
                raise ValueError(f"node {nid!r}: budget.max_daily_runs must be an integer") from None
            if max_daily < 1:
                raise ValueError(f"node {nid!r}: budget.max_daily_runs must be >= 1")
        stale_after = budget.get("stale_cooldown_after")
        if stale_after is not None:
            try:
                stale_after = int(stale_after)
            except (TypeError, ValueError):
                raise ValueError(f"node {nid!r}: budget.stale_cooldown_after must be an integer") from None
            if stale_after < 1:
                raise ValueError(f"node {nid!r}: budget.stale_cooldown_after must be >= 1")
        normalized_nodes.append({
            "id": nid,
            "role": str(raw.get("role") or "explorer").strip() or "explorer",
            "skill": node_skill,
            "prompt_file": prompt_file,
            "workspace": str(raw.get("workspace") or ".").strip() or ".",
            "write_scope": [str(x) for x in (raw.get("write_scope") or [])],
            "inputs": inputs_map,
            "read_only_inputs": read_only_inputs,
            "outputs": [str(x) for x in (raw.get("outputs") or [])],
            "depends_on": [str(x) for x in (raw.get("depends_on") or [])],
            "post_hook": post_hook,
            "budget": {
                "max_daily_runs": max_daily,
                "stale_cooldown_after": stale_after,
            },
            "schedule": {
                "enabled": bool(sched.get("enabled", True)),
                "interval_min": interval_min,
                "skill": node_skill,
                "context_mode": ctx_mode,
                "trigger": trigger,
                "when": trigger_when,
                "debounce_sec": max(0.0, debounce_sec),
                "fallback_interval_min": fallback_interval_min,
            },
        })

    for node in normalized_nodes:
        for dep in node["depends_on"]:
            if dep not in seen_ids:
                raise ValueError(f"node {node['id']!r} depends_on unknown node {dep!r}")
            if dep == node["id"]:
                raise ValueError(f"node {node['id']!r} cannot depend on itself")

    contracts = data.get("contracts") if isinstance(data.get("contracts"), dict) else {}
    return {
        "name": str(data.get("name") or "").strip(),
        "version": data.get("version", 1),
        "description": str(data.get("description") or "").strip(),
        "bkm": data.get("bkm") if isinstance(data.get("bkm"), dict) else {},
        "contracts": contracts,
        "nodes": normalized_nodes,
    }


def _graphs_root(workspace: Path) -> Path:
    return (workspace / "graphs").resolve()


def _resolve_prompt_rel(workspace: Path, graph_dir: Path, prompt_file: str) -> str:
    """Resolve `prompt_file` next to `graph.yaml` (or workspace-relative if prefixed) to a workspace-relative POSIX path."""
    ws = workspace.resolve()
    candidate = (graph_dir / prompt_file).resolve()
    if candidate.is_relative_to(ws) and (candidate.is_file() or "/" not in prompt_file):
        return candidate.relative_to(ws).as_posix()
    alt = (ws / prompt_file).resolve()
    if alt.is_relative_to(ws):
        return alt.relative_to(ws).as_posix()
    raise ValueError(f"prompt_file {prompt_file!r} escapes workspace")


def list_graphs(workspace: Path) -> list[dict[str, Any]]:
    root = _graphs_root(workspace)
    if not root.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for folder in sorted(root.iterdir()):
        if not folder.is_dir():
            continue
        yaml_path = folder / "graph.yaml"
        if not yaml_path.is_file():
            continue
        try:
            parsed = parse_graph_yaml(yaml_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        prompt_files = sorted(p.name for p in folder.glob("*.md") if p.is_file())
        out.append({
            "name": folder.name,
            "title": parsed["name"] or folder.name,
            "description": parsed["description"],
            "folder": f"graphs/{folder.name}",
            "nodes": parsed["nodes"],
            "contracts": parsed["contracts"],
            "prompt_files": prompt_files,
        })
    return out


def get_graph(workspace: Path, name: str) -> dict[str, Any]:
    clean = _clean_graph_name(name)
    folder = _graphs_root(workspace) / clean
    yaml_path = folder / "graph.yaml"
    if not yaml_path.is_file():
        raise KeyError(f"no graph {clean!r}")
    content = yaml_path.read_text(encoding="utf-8")
    parsed = parse_graph_yaml(content)
    prompts: dict[str, str] = {}
    for p in sorted(folder.glob("*.md")):
        if p.is_file():
            prompts[p.name] = p.read_text(encoding="utf-8")
    return {
        "name": clean,
        "title": parsed["name"] or clean,
        "description": parsed["description"],
        "folder": f"graphs/{clean}",
        "content": content,
        "parsed": parsed,
        "prompts": prompts,
    }


def save_graph(
    workspace: Path,
    name: str,
    content: str,
    prompts: dict[str, str] | None = None,
) -> dict[str, Any]:
    clean = _clean_graph_name(name)
    parse_graph_yaml(content)
    folder = _graphs_root(workspace) / clean
    folder.mkdir(parents=True, exist_ok=True)
    yaml_path = folder / "graph.yaml"
    tmp = folder / ".graph.yaml.tmp"
    tmp.write_text(content.rstrip() + "\n", encoding="utf-8")
    tmp.replace(yaml_path)

    if isinstance(prompts, dict):
        for fname, text in prompts.items():
            safe_name = _clean_prompt_filename(str(fname))
            if not isinstance(text, str):
                raise ValueError(f"prompt {safe_name!r} content must be a string")
            ptmp = folder / f".{safe_name}.tmp"
            ptmp.write_text(text.rstrip() + "\n", encoding="utf-8")
            ptmp.replace(folder / safe_name)

    return get_graph(workspace, clean)


def delete_graph(workspace: Path, name: str) -> None:
    clean = _clean_graph_name(name)
    folder = _graphs_root(workspace) / clean
    if not (folder / "graph.yaml").is_file():
        raise KeyError(f"no graph {clean!r}")
    shutil.rmtree(folder)


def upstream_changed(workspace: Path, watch_globs: list[str], since_ts: float | None) -> bool:
    """Return True iff any file matching `watch_globs` exists and is newer than `since_ts` (0 if None)."""
    cutoff = float(since_ts) if since_ts is not None else 0.0
    ws = workspace.resolve()
    for pattern in watch_globs:
        clean = str(pattern).strip()
        if not clean:
            continue
        try:
            for match in ws.glob(clean):
                if match.is_file() and match.stat().st_mtime > cutoff:
                    return True
        except OSError:
            continue
    return False


def git_dirty_paths(workspace: Path) -> set[str]:
    """Return relative POSIX paths currently modified or untracked in git (empty set if not a git repo)."""
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain", "-uall"],
            cwd=str(workspace),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    if proc.returncode != 0:
        return set()
    out: set[str] = set()
    for line in proc.stdout.splitlines():
        if len(line) < 4:
            continue
        raw = line[3:].strip()
        if " -> " in raw:
            raw = raw.split(" -> ", 1)[1].strip()
        if raw.startswith('"') and raw.endswith('"'):
            raw = raw[1:-1]
        if raw:
            out.add(raw)
    return out


def audit_write_scope(
    workspace: Path,
    write_scope: list[str],
    pre_dirty: set[str],
    *,
    auto_revert: bool = True,
) -> list[str]:
    """Check newly dirty git paths against `write_scope`; optionally revert tracked violations."""
    if not write_scope:
        return []
    ws = workspace.resolve()
    roots = [(ws / s).resolve() for s in write_scope if str(s).strip()]
    new_dirty = git_dirty_paths(ws) - pre_dirty
    violations: list[str] = []
    for rel_path in sorted(new_dirty):
        if any(rel_path.startswith(pfx) for pfx in AUDIT_IGNORE_PREFIXES):
            continue
        full = (ws / rel_path).resolve()
        if not any(full == r or full.is_relative_to(r) for r in roots):
            violations.append(rel_path)
    if violations and auto_revert:
        try:
            subprocess.run(
                ["git", "checkout", "--", *violations],
                cwd=str(ws),
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    return violations


def detect_run_verdict(workspace: Path, write_scope: list[str], started_at: float) -> str | None:
    """Inspect `result.json` files updated during this run inside `write_scope` for KEEP/REJECT."""
    ws = workspace.resolve()
    saw_reject = False
    for scope in write_scope:
        base = (ws / scope).resolve()
        if not base.exists():
            continue
        candidates = [base] if base.is_file() and base.name == "result.json" else list(base.rglob("result.json"))
        for path in candidates:
            try:
                if path.stat().st_mtime < started_at - 1.0:
                    continue
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            verdict = str(data.get("verdict") or "").strip().upper()
            if verdict == "KEEP":
                return "KEEP"
            if verdict == "REJECT":
                saw_reject = True
    return "REJECT" if saw_reject else None


def _latest_modified_dir(workspace: Path, write_scope: list[str], started_at: float) -> Path | None:
    """Return the newest subdirectory created/modified inside `write_scope` since `started_at`."""
    ws = workspace.resolve()
    best_mtime = started_at - 1.0
    best_dir: Path | None = None
    for scope in write_scope:
        base = (ws / scope).resolve()
        if not base.is_dir():
            continue
        try:
            for item in base.rglob("*"):
                if not item.is_file():
                    continue
                mt = item.stat().st_mtime
                if mt >= best_mtime:
                    best_mtime = mt
                    best_dir = item.parent
        except OSError:
            continue
    return best_dir


def run_post_hook(
    workspace: Path,
    write_scope: list[str],
    post_hook: dict[str, Any] | None,
    started_at: float,
) -> dict[str, Any]:
    """Deterministically execute a node's `post_hook` command and extract structured verdict."""
    if not isinstance(post_hook, dict) or not post_hook.get("cmd"):
        return {"ran": False, "verdict": detect_run_verdict(workspace, write_scope, started_at)}
    ws = workspace.resolve()
    latest_dir = _latest_modified_dir(ws, write_scope, started_at)
    latest_rel = latest_dir.relative_to(ws).as_posix() if (latest_dir and latest_dir.is_relative_to(ws)) else ""
    cmd_template = str(post_hook["cmd"])
    if ("{latest_dir}" in cmd_template or "{exp_dir}" in cmd_template) and not latest_rel:
        return {"ran": False, "verdict": detect_run_verdict(ws, write_scope, started_at), "skipped": "no_new_dir"}
    cmd = cmd_template.replace("{latest_dir}", latest_rel).replace("{exp_dir}", latest_rel)
    timeout = int(post_hook.get("timeout_sec") or 120)
    try:
        proc = subprocess.run(
            cmd,
            shell=True,
            cwd=str(ws),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"ran": True, "ok": False, "verdict": "ERROR", "error": f"post_hook timed out after {timeout}s"}
    except OSError as exc:
        return {"ran": True, "ok": False, "verdict": "ERROR", "error": str(exc)}

    verdict: str | None = None
    artifact: str | None = None
    vfile_tpl = post_hook.get("verdict_file")
    if vfile_tpl and latest_rel:
        vf = (ws / str(vfile_tpl).replace("{latest_dir}", latest_rel).replace("{exp_dir}", latest_rel)).resolve()
        if vf.is_file():
            try:
                data = json.loads(vf.read_text(encoding="utf-8"))
                v = str(data.get("verdict") or "").strip().upper()
                if v:
                    verdict = v
                    artifact = vf.relative_to(ws).as_posix() if vf.is_relative_to(ws) else str(vf)
            except (OSError, ValueError):
                pass
    if verdict is None:
        # Try parsing last JSON line from stdout
        for line in reversed((proc.stdout or "").splitlines()):
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                try:
                    data = json.loads(s)
                    v = str(data.get("verdict") or "").strip().upper()
                    if v:
                        verdict = v
                        break
                except ValueError:
                    continue
    if verdict is None:
        verdict = detect_run_verdict(ws, write_scope, started_at)
    if verdict is None and proc.returncode != 0:
        verdict = "ERROR"
    return {
        "ran": True,
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "cmd": cmd,
        "verdict": verdict,
        "artifact": artifact or latest_rel or None,
        "tail": ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-300:],
    }


def match_event_condition(when: str | None, event: dict[str, Any]) -> bool:
    """Evaluate a simple safe trigger filter like `verdict == 'KEEP'` or `any`."""
    expr = str(when or "").strip()
    if not expr or expr.lower() in ("any", "*"):
        return True
    m = re.fullmatch(r"([a-zA-Z_][a-zA-Z0-9_]*)\s*(==|!=)\s*['\"]?([A-Za-z0-9_.-]+)['\"]?", expr)
    if not m:
        return True
    field, op, expected = m.group(1), m.group(2), m.group(3)
    actual = str(event.get(field) or "")
    if op == "==":
        return actual.upper() == expected.upper()
    return actual.upper() != expected.upper()


def _events_file(workspace: Path, graph_name: str) -> Path:
    clean = _clean_graph_name(graph_name)
    return (workspace.resolve() / ".breezeman" / "graphs" / clean / "events.jsonl")


def append_graph_event(workspace: Path, graph_name: str, event: dict[str, Any]) -> dict[str, Any]:
    """Persist a structured GraphEvent to `.breezeman/graphs/<name>/events.jsonl`."""
    rec = {"ts": time.time(), "graph": graph_name, **event}
    path = _events_file(workspace, graph_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def read_graph_events(workspace: Path, graph_name: str, limit: int = 30) -> list[dict[str, Any]]:
    """Return the most recent persisted GraphEvents (newest first)."""
    path = _events_file(workspace, graph_name)
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in reversed(lines[-max(limit, 1) * 2 :]):
        s = line.strip()
        if not s:
            continue
        try:
            out.append(json.loads(s))
        except ValueError:
            continue
        if len(out) >= limit:
            break
    return out


def sync_graph_to_tasks(runtime: Any, name: str) -> dict[str, Any]:
    """Reconcile every node in `graphs/<name>/graph.yaml` into live Breezeman runtime tasks."""
    graph = get_graph(runtime.workspace, name)
    folder = _graphs_root(runtime.workspace) / graph["name"]
    existing = {t["name"]: t for t in runtime.list_tasks()}
    nodes_by_id = {n["id"]: n for n in graph["parsed"]["nodes"]}
    contracts = graph["parsed"].get("contracts") or {}
    auto_revert = bool(contracts.get("auto_revert_violations", True))
    synced: list[dict[str, Any]] = []

    for node in graph["parsed"]["nodes"]:
        nid = node["id"]
        rel_prompt = _resolve_prompt_rel(runtime.workspace, folder, node["prompt_file"]) if node.get("prompt_file") else ""
        if rel_prompt:
            sched_prompt = f"Read and follow {rel_prompt} strictly, and execute 1 cycle."
        else:
            sched_prompt = (
                f"Execute 1 cycle of node '{nid}' using skill '{node['skill']}' "
                "strictly following the pinned inputs and write_scope contract."
            )
        watch_globs: list[str] = []
        trig = node["schedule"].get("trigger", "interval")
        if trig in ("on_upstream_change", "on_event"):
            for dep_id in node.get("depends_on") or []:
                dep = nodes_by_id.get(dep_id)
                if dep:
                    watch_globs.extend(dep.get("outputs") or [])
        budget = node.get("budget") or {}
        sched_cfg = {
            "enabled": bool(node["schedule"]["enabled"]),
            "interval_min": float(node["schedule"]["interval_min"]),
            "prompt": sched_prompt,
            "skill": node["schedule"].get("skill"),
            "context_mode": node["schedule"].get("context_mode", "fresh"),
            "trigger": trig,
            "when": node["schedule"].get("when"),
            "debounce_sec": node["schedule"].get("debounce_sec", 5.0),
            "fallback_interval_min": node["schedule"].get("fallback_interval_min"),
            "depends_on": list(node.get("depends_on") or []),
            "post_hook": node.get("post_hook"),
            "watch_globs": watch_globs,
            "max_daily_runs": budget.get("max_daily_runs"),
            "stale_cooldown_after": budget.get("stale_cooldown_after"),
            "auto_revert_violations": auto_revert,
        }
        task = existing.get(nid)
        created = False
        if task is None:
            task = runtime.create_task(nid, node.get("workspace") or ".")
            created = True
        reqs: list[str] = []
        if node.get("write_scope"):
            reqs.append(
                f"HARD WRITE_SCOPE: Only write/edit inside {', '.join(node['write_scope'])}. "
                "Never modify files outside this scope."
            )
        if node.get("inputs"):
            formatted = ", ".join(f"{k}={v}" for k, v in node["inputs"].items())
            reqs.append(f"READ-ONLY INPUTS: {formatted}")
        elif node.get("read_only_inputs"):
            reqs.append(f"READ-ONLY INPUTS: {', '.join(node['read_only_inputs'])}")
        verifier = (node.get("post_hook") or {}).get("cmd") or contracts.get("verifier_cmd")
        if verifier:
            reqs.append(f"VERIFIER: Grade via `{verifier}`.")

        updated = runtime.update_task(
            task["id"],
            schedule=sched_cfg,
            requirements=reqs or None,
            graph=graph["name"],
            graph_role=node["role"],
            write_scope=node.get("write_scope") or [],
        )
        synced.append({
            "id": updated["id"],
            "name": updated["name"],
            "role": node["role"],
            "created": created,
            "enabled": bool(updated["schedule"]["enabled"]),
            "interval_min": updated["schedule"]["interval_min"],
            "prompt_file": rel_prompt or f"skill:{node.get('skill')}",
        })

    return {"graph": graph["name"], "synced": synced}


def reconcile_all_graphs(runtime: Any) -> list[dict[str, Any]]:
    """Auto-reconcile all valid `graphs/*/graph.yaml` into live runtime tasks (single source of truth)."""
    results: list[dict[str, Any]] = []
    for item in list_graphs(runtime.workspace):
        if item.get("error"):
            continue
        try:
            results.append(sync_graph_to_tasks(runtime, item["name"]))
        except Exception:
            continue
    return results


def toggle_graph_node(runtime: Any, name: str, node_id: str, enabled: bool) -> dict[str, Any]:
    """Toggle `schedule.enabled` directly in `graph.yaml` and reconcile into live runtime."""
    graph = get_graph(runtime.workspace, name)
    raw = yaml.safe_load(graph["content"])
    if not isinstance(raw, dict) or not isinstance(raw.get("nodes"), list):
        raise ValueError("invalid graph.yaml structure")
    found = False
    for node in raw["nodes"]:
        if isinstance(node, dict) and str(node.get("id") or "").strip() == node_id:
            sched = node.get("schedule") if isinstance(node.get("schedule"), dict) else {}
            sched["enabled"] = bool(enabled)
            node["schedule"] = sched
            found = True
            break
    if not found:
        raise KeyError(f"node {node_id!r} not found in graph {name!r}")
    new_yaml = yaml.safe_dump(raw, sort_keys=False, allow_unicode=True)
    save_graph(runtime.workspace, name, new_yaml)
    sync_graph_to_tasks(runtime, name)
    return get_graph_live_status(runtime, name)


def get_graph_live_status(runtime: Any, name: str) -> dict[str, Any]:
    """Return live runtime status for every node in a graph plus recent persisted events."""
    graph = get_graph(runtime.workspace, name)
    by_name = {t["name"]: t for t in runtime.list_tasks()}
    today_utc = time.strftime("%Y-%m-%d", time.gmtime())
    nodes_status: dict[str, dict[str, Any]] = {}
    for node in graph["parsed"]["nodes"]:
        nid = node["id"]
        t = by_name.get(nid)
        sched = (t or {}).get("schedule") or {}
        runs_today = int(sched.get("daily_runs") or 0) if sched.get("daily_run_date") == today_utc else 0
        running = bool(sched.get("active_run_id"))
        enabled = bool(sched.get("enabled", node["schedule"]["enabled"]))
        base_iv = float(sched.get("base_interval_min") or node["schedule"]["interval_min"])
        cur_iv = float(sched.get("interval_min") or base_iv)
        state = "running" if running else ("paused" if not enabled else ("cooldown" if cur_iv > base_iv else "idle"))
        nodes_status[nid] = {
            "id": nid,
            "task_id": t["id"] if t else None,
            "state": state,
            "running": running,
            "enabled": enabled,
            "last_status": sched.get("last_status"),
            "last_verdict": sched.get("last_verdict"),
            "last_run": sched.get("last_run"),
            "next_run": sched.get("next_run"),
            "daily_runs": runs_today,
            "max_daily_runs": sched.get("max_daily_runs") or node["budget"].get("max_daily_runs"),
            "stale_streak": int(sched.get("stale_streak") or 0),
            "stale_cooldown_after": sched.get("stale_cooldown_after") or node["budget"].get("stale_cooldown_after"),
            "pending_rerun": bool(sched.get("pending_rerun")),
            "trigger": sched.get("trigger") or node["schedule"]["trigger"],
        }
    return {
        "graph": graph["name"],
        "nodes": nodes_status,
        "events": read_graph_events(runtime.workspace, graph["name"], limit=25),
    }
