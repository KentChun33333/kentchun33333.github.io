"""Declarative Dataflow Graph store (`graphs/<name>/graph.yaml` + sibling `*.prompt.md`).

Zero FSM engine: graphs are pure declarative topology + contracts that sync cleanly
into native Breezeman Tasks and Schedules.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

import yaml

GRAPH_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
PROMPT_FILE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.md")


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
        if not prompt_file:
            raise ValueError(f"node {nid!r} missing required `prompt_file`")
        sched = raw.get("schedule") if isinstance(raw.get("schedule"), dict) else {}
        interval = sched.get("interval_min", 60)
        try:
            interval_min = float(interval)
        except (TypeError, ValueError):
            raise ValueError(f"node {nid!r}: schedule.interval_min must be a number") from None
        if interval_min < 1:
            raise ValueError(f"node {nid!r}: schedule.interval_min must be >= 1")
        normalized_nodes.append({
            "id": nid,
            "role": str(raw.get("role") or "explorer").strip() or "explorer",
            "prompt_file": prompt_file,
            "workspace": str(raw.get("workspace") or ".").strip() or ".",
            "write_scope": [str(x) for x in (raw.get("write_scope") or [])],
            "read_only_inputs": [str(x) for x in (raw.get("read_only_inputs") or [])],
            "outputs": [str(x) for x in (raw.get("outputs") or [])],
            "depends_on": [str(x) for x in (raw.get("depends_on") or [])],
            "schedule": {
                "enabled": bool(sched.get("enabled", True)),
                "interval_min": interval_min,
                "skill": str(sched["skill"]).strip() if sched.get("skill") else None,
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


def sync_graph_to_tasks(runtime: Any, name: str) -> dict[str, Any]:
    """Sync every node in `graphs/<name>/graph.yaml` into native Breezeman Tasks & Schedules."""
    graph = get_graph(runtime.workspace, name)
    folder = _graphs_root(runtime.workspace) / graph["name"]
    existing = {t["name"]: t for t in runtime.list_tasks()}
    synced: list[dict[str, Any]] = []

    for node in graph["parsed"]["nodes"]:
        nid = node["id"]
        rel_prompt = _resolve_prompt_rel(runtime.workspace, folder, node["prompt_file"])
        sched_prompt = f"Read and follow {rel_prompt} strictly, and execute 1 cycle."
        sched_cfg = {
            "enabled": bool(node["schedule"]["enabled"]),
            "interval_min": float(node["schedule"]["interval_min"]),
            "prompt": sched_prompt,
            "skill": node["schedule"].get("skill"),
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
        if node.get("read_only_inputs"):
            reqs.append(f"READ-ONLY INPUTS: {', '.join(node['read_only_inputs'])}")
        verifier = graph["parsed"].get("contracts", {}).get("verifier_cmd")
        if verifier:
            reqs.append(f"VERIFIER: Always grade via `{verifier}`.")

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
            "prompt_file": rel_prompt,
        })

    return {"graph": graph["name"], "synced": synced}
