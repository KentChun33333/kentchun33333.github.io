"""Tests for the isolated hybrid document parsing sub-package (`adapters/documents/hybrid/`)."""

from __future__ import annotations

import zipfile
from pathlib import Path

import openpyxl
import pymupdf

from kentc_agent.adapters.documents.hybrid import (
    OCRClient,
    OCRResult,
    evaluate_vision_gate,
    extract_prompt_terms,
    load_hybrid_source,
    triage_units,
)
from kentc_agent.adapters.documents.common import Unit
from kentc_agent.adapters.documents.policy import read_document
from kentc_agent.adapters.llm import ModelInfo, Reply
from kentc_agent.config import Settings

from .conftest import FakeLLM


def _llm(fn=None, *, vision: bool = True) -> FakeLLM:
    llm = FakeLLM(fn or (lambda m, t: Reply(content="ok", finish="stop")), window=60_000)
    llm._info = ModelInfo("vision-mock" if vision else "text-mock", 60_000, vision)
    return llm


def _make_large_pdf(path: Path, n_pages: int = 25) -> None:
    doc = pymupdf.open()
    for i in range(1, n_pages + 1):
        pg = doc.new_page()
        if i == 1:
            pg.insert_text((72, 72), "Master Financial & Contract Summary 2026\nPrepared for Client Account Review — Cover Page.")
        elif i == 17:
            pg.insert_text(
                (72, 72),
                "Benefit Schedule & Key Totals\n"
                "Sum Assured: USD 1,500,000\n"
                "Annual Premium: USD 24,500\n"
                "Maturity Date: 2046-12-31\n"
                "Guaranteed Cash Value: USD 218,400\n",
            )
        elif i == 22:
            pg.insert_text(
                (72, 72),
                "Critical Illness Rider Schedule\n"
                "Rider Sum Assured: USD 500,000\n"
                "Rider Annual Premium: USD 3,200\n",
            )
        else:
            pg.insert_text(
                (72, 72),
                f"Page {i} - General Provisions & Terms and Conditions\n"
                "Standard legal definitions, governing law, and privacy notice.\n"
                "Repeated running header: Policy Number POL-2026-8891.\n",
            )
    doc.save(path)
    doc.close()


def _make_scanned_pdf(path: Path) -> None:
    """Create a 1-page image-only PDF (empty text layer)."""
    doc = pymupdf.open()
    pg = doc.new_page(width=400, height=400)
    pg.draw_rect(pymupdf.Rect(40, 40, 360, 360), color=(0.2, 0.2, 0.2))
    doc.save(path)
    doc.close()


def test_prompt_triage_en_cjk_and_header_damping():
    terms = extract_prompt_terms("Extract Sum Assured 和 保費金額 with page numbers")
    assert "sum" in terms and "assured" in terms
    assert "保費" in terms and "金額" in terms

    units = [Unit(f"page {i}", "Repeated Header Policy Number\nTerms and conditions legal boilerplate.") for i in range(1, 21)]
    units[0] = Unit("page 1", "Cover Page Summary Report 2026")
    units[13] = Unit("page 14", "Schedule of Benefits\nSum Assured: USD 2,000,000\nAnnual Premium: USD 18,000")

    selected, note = triage_units(units, "What is the Sum Assured and Annual Premium?", threshold=10, top_k=5)
    names = [u.name for u in selected]
    assert len(selected) <= 5
    assert "page 1" in names
    assert "page 14" in names
    assert note and "5/20" in note


def test_vision_gate_fastpath_vs_escalation():
    dense = "Account Summary: Ending Balance USD 125,400.00 | Cash USD 25,400.00 | Equities USD 100,000.00"
    assert evaluate_vision_gate(dense, prompt="What is the ending balance?", ocr_confidence=0.92, parse_tier="ocr_text").need_vision is False
    assert evaluate_vision_gate(dense, prompt="Describe the pie chart breakdown", ocr_confidence=0.95, parse_tier="ocr_text").need_vision is True
    assert evaluate_vision_gate(dense, prompt="What is the ending balance?", ocr_confidence=0.45, parse_tier="ocr_text").need_vision is True
    assert evaluate_vision_gate("short", prompt="Extract all", ocr_confidence=0.95, parse_tier="ocr_text").need_vision is True


def test_hybrid_pdf_triages_large_file_and_skips_vlm_on_clean_text(make_ctx, tmp_path):
    pdf = tmp_path / "policy_25p.pdf"
    _make_large_pdf(pdf, n_pages=25)
    ctx = make_ctx(
        _llm(vision=True),
        doc_hybrid=True, doc_triage_threshold=10, doc_triage_top_k=6,
    )
    src = load_hybrid_source(ctx, pdf, question="Extract Sum Assured and Maturity Date")
    names = [u.name for u in src.units]
    assert len(src.units) <= 6
    assert "page 17" in names
    assert all(u.image is None for u in src.units)  # clean native text -> zero VLM images


def test_hybrid_scanned_pdf_uses_ocr_fastpath_and_escalates_on_low_conf(make_ctx, tmp_path, monkeypatch):
    pdf = tmp_path / "scanned.pdf"
    _make_scanned_pdf(pdf)

    # 1. High-confidence OCR -> text-only fastpath (no image attached)
    monkeypatch.setattr(
        OCRClient,
        "ocr_image",
        lambda self, data, filename="page.jpg", mime="image/jpeg": OCRResult(
            text="Invoice Total Amount: USD 45,200.00 | Due Date: 2026-12-31 | Vendor: Acme Global Corp",
            confidence=0.94,
            ok=True,
        ),
    )
    ctx_ocr = make_ctx(
        _llm(vision=True),
        doc_hybrid=True, doc_ocr_url="http://127.0.0.1:8009/ocr",
    )
    src_fast = load_hybrid_source(ctx_ocr, pdf, question="What is the Invoice Total Amount?")
    assert "45,200.00" in src_fast.units[0].text
    assert src_fast.units[0].image is None

    # 2. Low-confidence OCR -> escalates to VLM Vision (image attached)
    monkeypatch.setattr(
        OCRClient,
        "ocr_image",
        lambda self, data, filename="page.jpg", mime="image/jpeg": OCRResult(
            text="Invo1ce T0tal ?? 45,200 | blurry handwritten notes from client meeting",
            confidence=0.42,
            ok=True,
        ),
    )
    src_vis = load_hybrid_source(ctx_ocr, pdf, question="What is the Invoice Total Amount?")
    assert src_vis.units[0].image is not None


def test_hybrid_image_ocr_fastpath_and_vision_fallback(make_ctx, tmp_path, monkeypatch):
    img = tmp_path / "receipt.png"
    doc = pymupdf.open()
    pg = doc.new_page(width=200, height=200)
    img.write_bytes(pg.get_pixmap().tobytes("png"))
    doc.close()

    # High-confidence OCR -> no VLM image needed
    monkeypatch.setattr(
        OCRClient,
        "ocr_image",
        lambda self, data, filename="page.jpg", mime="image/jpeg": OCRResult(
            text="Receipt #9921 | Merchant: Blue Bottle Coffee | Subtotal: $18.50 | Tax: $1.50 | Total: $20.00",
            confidence=0.96,
            ok=True,
        ),
    )
    ctx = make_ctx(
        _llm(vision=True),
        doc_hybrid=True, doc_ocr_url="http://127.0.0.1:8009/ocr",
    )
    src = load_hybrid_source(ctx, img, question="What is the total amount?")
    assert "$20.00" in src.units[0].text
    assert src.units[0].image is None

    # OCR unavailable -> graceful fallback to VLM vision
    monkeypatch.setattr(OCRClient, "ocr_image", lambda self, *a, **k: OCRResult("", None, False))
    src_fb = load_hybrid_source(ctx, img, question="What is the total amount?")
    assert src_fb.units[0].image is not None


def test_hybrid_excel_2d_split_ignores_embedded_images(make_ctx, tmp_path):
    xlsx = tmp_path / "portfolio.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Holdings"
    ws.append(["Ticker", "Shares", "Market Value"])
    ws.append(["AAPL", 100, 22500])
    ws.append(["GLD", 50, 17500])
    wb.save(xlsx)
    wb.close()
    # Inject a fake embedded image into xl/media/ inside the xlsx zip
    with zipfile.ZipFile(xlsx, "a") as zf:
        zf.writestr("xl/media/chart1.png", b"\x89PNG\r\n\x1a\nfakedata")

    ctx = make_ctx(doc_hybrid=True)
    src = load_hybrid_source(ctx, xlsx, question="List all holdings")
    assert src.attachments == []  # embedded images intentionally ignored
    assert any("22500" in u.text and "AAPL" in u.text for u in src.units)
    assert any("embedded images ignored" in n for n in src.notes)


def test_read_document_end_to_end_uses_hybrid_subagent(make_ctx, tmp_path):
    pdf = tmp_path / "annual_25p.pdf"
    _make_large_pdf(pdf, n_pages=25)
    seen_prompts: list[str] = []

    def fake_reply(messages, tools):
        seen_prompts.append(str(messages))
        return Reply(content="Sum Assured is USD 1,500,000 (page 17), Maturity Date 2046-12-31.", finish="stop")

    ctx = make_ctx(
        _llm(fake_reply, vision=False),
        doc_hybrid=True, doc_triage_threshold=10, doc_triage_top_k=5,
    )
    out = read_document(ctx, pdf, question="What is the Sum Assured and Maturity Date?")
    assert "1,500,000" in out
    assert "hybrid prompt triage kept 5/25 units" in out
    assert len(seen_prompts) == 1  # single fast text LLM call instead of 25-page map-reduce


def test_ocr_client_defaults_avg_score_and_auto_launch(monkeypatch):
    from kentc_agent.adapters.documents.hybrid import ocr as ocr_mod

    s = Settings()
    assert s.doc_ocr_url == "http://127.0.0.1:8866/ocr"
    assert s.doc_ocr_auto_start is True

    # avg_score parsing (paddle_ocr_server.py wire format)
    parsed = ocr_mod._parse_response('{"text": "Hello 123", "avg_score": 0.91}', "application/json")
    assert parsed.ok and parsed.text == "Hello 123" and parsed.confidence == 0.91

    # Auto-launch when localhost health check initially fails, then succeeds after Popen
    ocr_mod._LAUNCH_COOLDOWN.clear()
    health_calls = {"n": 0}
    spawned: list[list[str]] = []

    def fake_healthy(self, timeout_sec: float = 0.8) -> bool:
        health_calls["n"] += 1
        return health_calls["n"] >= 3  # False before launch, True after launch

    def fake_popen(cmd, **kwargs):
        spawned.append(list(cmd))
        return object()

    monkeypatch.setattr(OCRClient, "is_healthy", fake_healthy)
    monkeypatch.setattr(ocr_mod.subprocess, "Popen", fake_popen)

    client = OCRClient(
        "http://127.0.0.1:18866/ocr",
        auto_start=True,
        launch_cmd="python3 -m custom_ocr --port 18866",
        startup_wait_sec=2.0,
    )
    assert client.ensure_running() is True
    assert spawned == [["python3", "-m", "custom_ocr", "--port", "18866"]]
