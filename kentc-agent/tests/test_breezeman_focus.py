"""Tests for the Breezeman Focus OS dashboard storage, API, and Agent commands."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from kentc_agent.config import Settings
from kentc_breezeman.app import create_app
from kentc_breezeman.focus_store import focus_path, load_focus, save_focus
from kentc_breezeman.runtime import Runtime


class _OfflineLLM:
    def info(self, refresh: bool = False):
        return type("Info", (), {"id": "dummy", "context_window": 8192})()


class _ScriptedLLM(_OfflineLLM):
    def __init__(self, content: str) -> None:
        self._content = content

    def chat(self, messages, **kwargs):
        return type("Reply", (), {"content": self._content})()


def test_focus_store_seeds_and_persists(tmp_path: Path) -> None:
    data = load_focus(tmp_path)
    assert focus_path(tmp_path).exists()
    work_titles = [it["title"] for it in data["pillars"]["work"]["items"]]
    side_titles = [it["title"] for it in data["pillars"]["side_project"]["items"]]
    assert "YLP (Your Finance Plan)" in work_titles
    assert "ULAD" in work_titles
    assert "Billionary Trader (Quant x Moomoo)" in side_titles
    assert "kentc-agent x Breezeman" in side_titles

    data["pillars"]["work"]["items"].append({"title": "New Pillar Item", "status": "focus", "priority": "P0"})
    saved = save_focus(tmp_path, data)
    reloaded = load_focus(tmp_path)
    assert any(it["title"] == "New Pillar Item" for it in saved["pillars"]["work"]["items"])
    assert any(it["title"] == "New Pillar Item" for it in reloaded["pillars"]["work"]["items"])


def test_focus_http_and_fallback_commands(tmp_path: Path) -> None:
    rt = Runtime(tmp_path, Settings(base_url="http://127.0.0.1:8081/v1", model="dummy"), _OfflineLLM())
    app = create_app(rt)
    with TestClient(app) as client:
        page = client.get("/focus")
        assert page.status_code == 200
        assert "焦點儀表板" in page.text

        r1 = client.get("/api/focus")
        assert r1.status_code == 200
        assert len(r1.json()["pillars"]["work"]["items"]) == 10

        # Fallback command: add side project
        c1 = client.post("/api/focus/command", json={"text": "新增副業：研究 Lean 驗證"})
        assert c1.status_code == 200
        body1 = c1.json()
        assert body1["mode"] == "local"
        assert any("Lean 驗證" in it["title"] for it in body1["data"]["pillars"]["side_project"]["items"])

        # Fallback command: update allocation
        c2 = client.post("/api/focus/command", json={"text": "工作 45 副業 40 其他 15"})
        assert c2.status_code == 200
        assert c2.json()["data"]["weekly_allocation"]["side_project"] == 40


def test_focus_agent_llm_command(tmp_path: Path) -> None:
    llm_reply = '{"reply":"已把 Fraud Detection 升為 P0 焦點囉。","actions":[{"op":"update","match":"Fraud Detection","priority":"P0","status":"focus","next_action":"完成模型驗證"}]}'
    rt = Runtime(tmp_path, Settings(base_url="http://127.0.0.1:8081/v1", model="dummy"), _ScriptedLLM(llm_reply))
    app = create_app(rt)
    with TestClient(app) as client:
        res = client.post("/api/focus/command", json={"text": "把 Fraud Detection 設為 P0 焦點，下一步完成模型驗證"})
        assert res.status_code == 200
        out = res.json()
        assert out["mode"] == "llm"
        fraud = next(it for it in out["data"]["pillars"]["work"]["items"] if it["title"] == "Fraud Detection")
        assert fraud["priority"] == "P0"
        assert fraud["status"] == "focus"
        assert fraud["next_action"] == "完成模型驗證"
