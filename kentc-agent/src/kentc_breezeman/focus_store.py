"""Personal Focus OS storage and Agent command executor for kentc-breezeman.

Persists the 3-pillar career & wealth dashboard (工作 / 副業 / 其他)
as a single human-readable, Git- and Agent-friendly JSON file at:
    <workspace>/.kentc-agent/focus/pillars.json
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

VALID_PILLARS = ("work", "side_project", "others")
VALID_STATUSES = ("focus", "active", "backlog", "done")
VALID_PRIORITIES = ("P0", "P1", "P2")

PILLAR_ALIASES = {
    "work": "work",
    "1": "work",
    "工作": "work",
    "主業": "work",
    "side": "side_project",
    "side_project": "side_project",
    "side project": "side_project",
    "2": "side_project",
    "副業": "side_project",
    "專案": "side_project",
    "others": "others",
    "other": "others",
    "3": "others",
    "其他": "others",
    "生活": "others",
}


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
                "label": "1. 工作",
                "subtitle": "企業 AI 落地與核心現金流",
                "north_star": "交付 >S$10M/年 可驗證企業 AI 影響力與 MAS/IMDA 審計級生產系統。",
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
                "label": "2. 副業",
                "subtitle": "非線性財富複利與 Agentic 槓桿",
                "north_star": "透過實盤量化系統、Breezeman 與高選擇權職涯佈局，打造長期複利引擎。",
                "items": [
                    _item("Billionary Trader (Quant x Moomoo)", status="focus", priority="P0", metric="實盤運作中"),
                    _item("Portfolio Management (IBKR x SG DBS x T-bill)", status="active", priority="P1"),
                    _item("kentc-agent x Breezeman", status="focus", priority="P0", public_flag=True),
                    _item("Career Growth", status="focus", priority="P0", metric="SpaceXSI FDE / 十年槓鈴"),
                ],
            },
            "others": {
                "key": "others",
                "label": "3. 其他",
                "subtitle": "家庭、健康與長期節奏",
                "north_star": "維持家庭順遂、體能與長期專注力。",
                "items": [
                    _item("家庭與生活規劃", status="active", priority="P1"),
                    _item("健康與桌球", status="active", priority="P1"),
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


def _norm_pillar(val: Any, default: str = "work") -> str:
    s = str(val or "").strip().lower()
    return PILLAR_ALIASES.get(s, default)


def _find_item(data: dict[str, Any], target: str) -> tuple[str, int, dict[str, Any]] | None:
    needle = target.strip().lower()
    if not needle:
        return None
    # Exact id or exact title match first
    for pk in VALID_PILLARS:
        for idx, it in enumerate(data["pillars"][pk]["items"]):
            if it["id"].lower() == needle or it["title"].lower() == needle:
                return pk, idx, it
    # Substring match fallback
    for pk in VALID_PILLARS:
        for idx, it in enumerate(data["pillars"][pk]["items"]):
            if needle in it["title"].lower() or it["title"].lower() in needle:
                return pk, idx, it
    return None


def apply_agent_actions(data: dict[str, Any], actions: list[dict[str, Any]]) -> list[str]:
    """Apply structured dashboard mutations and return human-readable change log."""
    changes: list[str] = []
    for act in actions:
        if not isinstance(act, dict):
            continue
        op = str(act.get("op") or "").strip().lower()

        if op == "add":
            pk = _norm_pillar(act.get("pillar"), "work")
            title = str(act.get("title") or "").strip()
            if not title:
                continue
            item = _item(
                title,
                status=str(act.get("status") or "focus") if act.get("status") in VALID_STATUSES else "focus",
                priority=str(act.get("priority") or "P1") if act.get("priority") in VALID_PRIORITIES else "P1",
                metric=str(act.get("metric") or ""),
                next_action=str(act.get("next_action") or ""),
                notes=str(act.get("notes") or ""),
                public_flag=bool(act.get("public_flag", False)),
            )
            data["pillars"][pk]["items"].insert(0, item)
            changes.append(f"新增「{title}」至 {data['pillars'][pk]['label']}")

        elif op == "update":
            found = _find_item(data, str(act.get("match") or act.get("id") or act.get("title") or ""))
            if not found:
                continue
            pk, idx, it = found
            if act.get("new_title"):
                it["title"] = str(act["new_title"]).strip()
            if act.get("status") in VALID_STATUSES:
                it["status"] = act["status"]
            if act.get("priority") in VALID_PRIORITIES:
                it["priority"] = act["priority"]
            if "metric" in act and act["metric"] is not None:
                it["metric"] = str(act["metric"])
            if "next_action" in act and act["next_action"] is not None:
                it["next_action"] = str(act["next_action"])
            if "notes" in act and act["notes"] is not None:
                it["notes"] = str(act["notes"])
            if "public_flag" in act and act["public_flag"] is not None:
                it["public_flag"] = bool(act["public_flag"])
            it["updated_at"] = _now_iso()
            if act.get("pillar"):
                new_pk = _norm_pillar(act["pillar"], pk)
                if new_pk != pk:
                    data["pillars"][pk]["items"].pop(idx)
                    data["pillars"][new_pk]["items"].insert(0, it)
            changes.append(f"更新「{it['title']}」（{it['priority']} / {it['status']}）")

        elif op == "delete":
            found = _find_item(data, str(act.get("match") or act.get("id") or act.get("title") or ""))
            if not found:
                continue
            pk, idx, it = found
            data["pillars"][pk]["items"].pop(idx)
            changes.append(f"移除「{it['title']}」")

        elif op == "set_allocation":
            alloc = data["weekly_allocation"]
            for k in VALID_PILLARS:
                if k in act and act[k] is not None:
                    alloc[k] = max(0, min(100, int(act[k])))
            changes.append(f"調整能量比例：工作 {alloc['work']}% / 副業 {alloc['side_project']}% / 其他 {alloc['others']}%")

        elif op == "set_north_star":
            pk = _norm_pillar(act.get("pillar"), "work")
            ns = str(act.get("north_star") or "").strip()
            if ns:
                data["pillars"][pk]["north_star"] = ns
                changes.append(f"更新 {data['pillars'][pk]['label']} 北極星")

    return changes


def _fallback_parse(text: str, data: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """Deterministic parser when LLM is offline or unreachable."""
    t = text.strip()
    actions: list[dict[str, Any]] = []

    # 1. Allocation: e.g. 工作 40 副業 45 其他 15
    m_w = re.search(r"(?:工作|work)\s*[:：]?\s*(\d{1,3})", t, re.I)
    m_s = re.search(r"(?:副業|side(?:\s*project)?)\s*[:：]?\s*(\d{1,3})", t, re.I)
    m_o = re.search(r"(?:其他|others?)\s*[:：]?\s*(\d{1,3})", t, re.I)
    if m_w or m_s or m_o:
        act: dict[str, Any] = {"op": "set_allocation"}
        if m_w:
            act["work"] = int(m_w.group(1))
        if m_s:
            act["side_project"] = int(m_s.group(1))
        if m_o:
            act["others"] = int(m_o.group(1))
        actions.append(act)
        return "已更新每週能量比例囉。", actions

    # 2. Add item: 新增 [工作/副業/其他] <title>
    m_add = re.match(r"^(?:新增|加入|add)\s*(?:一個)?\s*(工作|副業|其他|work|side|others?)?[\s:：-]*(.+)$", t, re.I)
    if m_add:
        pk = _norm_pillar(m_add.group(1), "work")
        title = m_add.group(2).strip()
        prio = "P0" if re.search(r"\bP0\b|焦點", t, re.I) else "P1"
        actions.append({"op": "add", "pillar": pk, "title": title, "priority": prio, "status": "focus"})
        return f"已幫你把「{title}」加進看板囉。", actions

    # 3. Delete item: 刪除/移除 <title>
    m_del = re.match(r"^(?:刪除|移除|delete|remove)\s*(.+)$", t, re.I)
    if m_del:
        target = m_del.group(1).strip()
        actions.append({"op": "delete", "match": target})
        return f"已處理移除「{target}」。", actions

    # 4. Status / Priority update mentioning an existing item
    for pk in VALID_PILLARS:
        for it in data["pillars"][pk]["items"]:
            short = it["title"].split("(")[0].strip()
            if short and short.lower() in t.lower():
                upd: dict[str, Any] = {"op": "update", "match": it["id"]}
                if re.search(r"完成|done", t, re.I):
                    upd["status"] = "done"
                elif re.search(r"待辦|暫緩|backlog", t, re.I):
                    upd["status"] = "backlog"
                elif re.search(r"焦點|focus|P0", t, re.I):
                    upd["status"] = "focus"
                    upd["priority"] = "P0"
                elif re.search(r"進行中|active", t, re.I):
                    upd["status"] = "active"
                if re.search(r"\bP0\b", t, re.I):
                    upd["priority"] = "P0"
                elif re.search(r"\bP1\b", t, re.I):
                    upd["priority"] = "P1"
                elif re.search(r"\bP2\b", t, re.I):
                    upd["priority"] = "P2"
                m_next = re.search(r"(?:下一步|next)\s*[:：是為]?\s*(.+)$", t, re.I)
                if m_next:
                    upd["next_action"] = m_next.group(1).strip()
                if len(upd) > 2:
                    actions.append(upd)
                    return f"已更新「{it['title']}」的狀態囉。", actions

    # 5. Summary / review query
    if re.search(r"盤點|總結|摘要|focus|焦點|建議|summary", t, re.I):
        p0s = [
            f"「{it['title']}」"
            for pk in VALID_PILLARS
            for it in data["pillars"][pk]["items"]
            if it["status"] == "focus" or it["priority"] == "P0"
        ]
        return f"目前共有 {len(p0s)} 項核心焦點：{('、'.join(p0s) if p0s else '尚無')}。建議單週 P0 控制在 3–5 項內最有效率喔。", []

    return "目前本機模型離線，我還沒完全聽懂這句指令呢；你可以試試「新增副業：...」、「把 Auditing 標記完成」、「工作 45 副業 40 其他 15」。", []


def _extract_json_obj(raw: str) -> dict[str, Any] | None:
    text = raw.strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if m:
        text = m.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            text = text[start : end + 1]
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def run_focus_command(workspace: Path, text: str, llm: Any = None) -> dict[str, Any]:
    """Execute a natural-language Focus OS command via LLM (with deterministic fallback)."""
    data = load_focus(workspace)
    cmd = text.strip()
    if not cmd:
        raise ValueError("command text is empty")

    reply = ""
    actions: list[dict[str, Any]] = []
    used_llm = False

    if llm is not None and hasattr(llm, "chat"):
        system_prompt = (
            "你是 Catty，協助少爺操作個人「職涯與財富焦點儀表板」的精簡助理，一律使用繁體中文。\n"
            "根據目前看板 JSON 與使用者指令，回傳嚴格 JSON（不要加多餘說明）：\n"
            '{"reply": "一句簡短繁體中文回覆", "actions": [...]}\n'
            "可用 actions：\n"
            '- {"op":"add","pillar":"work|side_project|others","title":"...","priority":"P0|P1|P2","status":"focus|active|backlog|done","metric":"","next_action":""}\n'
            '- {"op":"update","match":"現有項目名稱或id","pillar":"可選","priority":"可選","status":"可選","metric":"可選","next_action":"可選","notes":"可選","public_flag":true/false}\n'
            '- {"op":"delete","match":"現有項目名稱或id"}\n'
            '- {"op":"set_allocation","work":50,"side_project":35,"others":15}\n'
            '- {"op":"set_north_star","pillar":"work|side_project|others","north_star":"..."}\n'
            "若只是詢問盤點或建議，actions 回傳 [] 並在 reply 給出精準簡短分析。"
        )
        user_msg = f"目前看板資料：\n{json.dumps(data, ensure_ascii=False)}\n\n少爺指令：{cmd}"
        try:
            resp = llm.chat([
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_msg},
            ])
            parsed = _extract_json_obj(getattr(resp, "content", "") or "")
            if parsed is not None:
                reply = str(parsed.get("reply") or "").strip()
                raw_acts = parsed.get("actions")
                if isinstance(raw_acts, list):
                    actions = raw_acts
                used_llm = True
        except Exception:
            used_llm = False

    if not used_llm:
        reply, actions = _fallback_parse(cmd, data)

    changes = apply_agent_actions(data, actions)
    if changes:
        data = save_focus(workspace, data)
    if not reply:
        reply = "已完成更新：" + "；".join(changes) if changes else "已收到，看板維持不變。"

    return {
        "reply": reply,
        "changes": changes,
        "mode": "llm" if used_llm else "local",
        "data": data,
    }
