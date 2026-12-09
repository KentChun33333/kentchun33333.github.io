"""Tests for the Breezeman Focus OS dashboard storage and API."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from kentc_agent.config import Settings
from kentc_breezeman.app import create_app
from kentc_breezeman.focus_store import focus_path, load_focus, save_focus
from kentc_breezeman.runtime import Runtime


class _DummyLLM:
    def info(self, refresh: bool = False):
        return type("Info", (), {"id": "dummy", "context_window": 8192})()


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


def test_focus_http_endpoints(tmp_path: Path) -> None:
    rt = Runtime(tmp_path, Settings(base_url="http://127.0.0.1:8081/v1", model="dummy"), _DummyLLM())
    app = create_app(rt)
    with TestClient(app) as client:
        page = client.get("/focus")
        assert page.status_code == 200
        assert "Focus OS" in page.text

        r1 = client.get("/api/focus")
        assert r1.status_code == 200
        payload = r1.json()
        assert len(payload["pillars"]["work"]["items"]) == 10
        assert len(payload["pillars"]["side_project"]["items"]) == 4

        payload["weekly_allocation"] = {"work": 45, "side_project": 40, "others": 15}
        r2 = client.put("/api/focus", json=payload)
        assert r2.status_code == 200
        assert r2.json()["weekly_allocation"]["side_project"] == 40
