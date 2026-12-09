"""Personal Focus OS storage for kentc-breezeman.

Persists the 3-pillar career & wealth dashboard (Work / Side Project / Others)
as a single human-readable, Git- and Agent-friendly JSON file at:
    <workspace>/.kentc-agent/focus/pillars.json
"""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

VALID_PILLARS = ("work", "side_project", "others")
VALID_STATUSES = ("focus", "active", "backlog", "done")
VALID_PRIORITIES = ("P0", "P1", "P2")


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _item(
    title: str,
    *,
    status: str = "active",
    priority: str = "P1",
    metric: str = "",
    next_action: str = "",
    notes: str = "",
    public_flag: bool = False,
) -> dict[str, Any]:
    return {
        "id": uuid.uuid4().hex[:10],
        "title": title,
        "status": status,
        "priority": priority,
        "metric": metric,
        "next_action": next_action,
        "notes": notes,
        "public_flag": public_flag,
        "updated_at": _now_iso(),
    }


def default_focus_data() -> dict[str, Any]:
    """Initial 3-pillar Focus OS seed reflecting Kent's current work & side projects."""
    return {
        "version": 1,
        "updated_at": _now_iso(),
        "weekly_allocation": {
            "work": 50,
            "side_project": 35,
            "others": 15,
        },
        "pillars": {
            "work": {
                "key": "work",
                "label": "1. Work",
                "subtitle": "Enterprise AI Delivery, Governance & Cashflow Engine",
                "north_star": "Deliver >S$10M+ verifiable enterprise AI impact & MAS/IMDA audit-ready production systems across APAC.",
                "items": [
                    _item("YLP (Your Finance Plan)", status="focus", priority="P0"),
                    _item("Auditing", status="focus", priority="P0"),
                    _item("AP Models", status="active", priority="P1"),
                    _item("MOSAICs", status="active", priority="P1"),
                    _item("BOS CLM", status="active", priority="P1"),
                    _item("FORMAT AI", status="active", priority="P1"),
                    _item("Fraud Detection", status="active", priority="P1"),
                    _item("DRM (EMB & CFS)", status="active", priority="P1"),
                    _item("SAAM", status="active", priority="P2"),
                    _item("ULAD", status="active", priority="P2"),
                ],
            },
            "side_project": {
                "key": "side_project",
                "label": "2. Side Project",
                "subtitle": "Non-Linear Wealth, Quant Systems & Agentic Leverage",
                "north_star": "Compound capital & frontier AI leverage through verifiable Quant systems, Breezeman OS, and high-optionality career positioning.",
                "items": [
                    _item("Billionary Trader (Quant x Moomoo)", status="focus", priority="P0", metric="Live system running"),
                    _item("Portfolio Management (IBKR x SG DBS x T-bill)", status="active", priority="P1"),
                    _item("kentc-agent x Breezeman", status="focus", priority="P0", public_flag=True),
                    _item("Career Growth", status="focus", priority="P0", metric="SpaceXSI FDE / 10-Yr Barbell"),
                ],
            },
            "others": {
                "key": "others",
                "label": "3. Others",
                "subtitle": "Family, Health & Long-Term Optionality",
                "north_star": "Maintain high energy, family well-being, and sustainable focus for the next 10 years.",
                "items": [
                    _item("Family & Life Design", status="active", priority="P1"),
                    _item("Health & Table Tennis", status="active", priority="P1"),
                ],
            },
        },
    }


def focus_path(workspace: Path) -> Path:
    return workspace / ".kentc-agent" / "focus" / "pillars.json"


def _sanitize_data(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("focus payload must be a JSON object")

    raw_pillars = payload.get("pillars")
    if not isinstance(raw_pillars, dict):
        raise ValueError("focus payload missing 'pillars' object")

    defaults = default_focus_data()
    raw_alloc = payload.get("weekly_allocation") or defaults["weekly_allocation"]
    alloc: dict[str, int] = {}
    for k in VALID_PILLARS:
        v = raw_alloc.get(k, defaults["weekly_allocation"][k])
        try:
            iv = int(v)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid allocation for {k}") from exc
        alloc[k] = max(0, min(100, iv))

    clean_pillars: dict[str, Any] = {}
    for k in VALID_PILLARS:
        src = raw_pillars.get(k) or defaults["pillars"][k]
        if not isinstance(src, dict):
            raise ValueError(f"pillar '{k}' must be an object")
        raw_items = src.get("items") or []
        if not isinstance(raw_items, list):
            raise ValueError(f"pillar '{k}' items must be a list")

        clean_items: list[dict[str, Any]] = []
        for it in raw_items:
            if not isinstance(it, dict):
                continue
            title = str(it.get("title", "")).strip()
            if not title:
                continue
            status = str(it.get("status", "active"))
            if status not in VALID_STATUSES:
                status = "active"
            priority = str(it.get("priority", "P1"))
            if priority not in VALID_PRIORITIES:
                priority = "P1"
            clean_items.append({
                "id": str(it.get("id") or uuid.uuid4().hex[:10])[:32],
                "title": title[:160],
                "status": status,
                "priority": priority,
                "metric": str(it.get("metric", ""))[:200],
                "next_action": str(it.get("next_action", ""))[:300],
                "notes": str(it.get("notes", ""))[:4000],
                "public_flag": bool(it.get("public_flag", False)),
                "updated_at": str(it.get("updated_at") or _now_iso()),
            })

        clean_pillars[k] = {
            "key": k,
            "label": str(src.get("label") or defaults["pillars"][k]["label"])[:60],
            "subtitle": str(src.get("subtitle") or defaults["pillars"][k]["subtitle"])[:140],
            "north_star": str(src.get("north_star", ""))[:300],
            "items": clean_items,
        }

    return {
        "version": 1,
        "updated_at": _now_iso(),
        "weekly_allocation": alloc,
        "pillars": clean_pillars,
    }


def load_focus(workspace: Path) -> dict[str, Any]:
    path = focus_path(workspace)
    if not path.exists():
        data = default_focus_data()
        save_focus(workspace, data)
        return data
    raw = json.loads(path.read_text(encoding="utf-8"))
    return _sanitize_data(raw)


def save_focus(workspace: Path, payload: dict[str, Any]) -> dict[str, Any]:
    clean = _sanitize_data(payload)
    path = focus_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="pillars.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(clean, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return clean
