"""Tests for deterministic financial verification, persistent run store, and Review & Labeling UI API."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from fastapi.testclient import TestClient

import app as api_app
import batch_run
from solutions.ocr_client import PaddleOCRClient, parse_coordinator_ocr_response
from solutions.page_triage import (
    _analyze_document_triage_profile,
    _compact_sorted_text,
    _load_schema_keywords,
    _load_schema_keywords_by_category,
    build_page_fingerprint,
    compute_structural_features,
    extract_and_triage_pdf_pages,
    score_financial_page,
)
from solutions.qwen_client import (
    QwenClient,
    _extract_content_from_chat_response,
    _resolve_openai_url,
    build_system_prompt,
    build_user_prompt,
    chunk_units_for_llm,
    parse_triage_page_numbers,
)
from solutions.verifier import verify_extraction
from utils import (
    active_llm_model,
    active_schema_version,
    list_schema_versions,
    load_config,
    load_extraction_schema,
    resolve_schema_path,
)
from utils.models import DeadlineBudget, ExtractedRecord, ExtractionResult, PageUnit, ProcessingStats, normalize_doc_type
from utils.run_store import (
    create_run,
    delete_run,
    export_golden_jsonl,
    export_run_csv,
    finalize_run,
    get_file_detail,
    get_run,
    list_runs,
    render_excel_preview,
    render_image_preview_jpeg,
    render_pdf_page_png,
    save_file_labels,
    save_file_result,
)


def _sample_result(filename: str) -> ExtractionResult:
    rec1 = ExtractedRecord(
        record_id=1,
        client_name="Kent Chiu",
        source_file=filename,
        document_type="bank_statement",
        section_or_sheet="Page 1",
        page_number=1,
        entity_or_ticker="Builders Bank",
        metric_key="ending_balance",
        value_raw="$25,000.00",
        value_numeric=25000.0,
        currency="USD",
        confidence=0.96,
    )
    rec2 = ExtractedRecord(
        record_id=2,
        client_name="Kent Chiu",
        source_file=filename,
        document_type="bank_statement",
        section_or_sheet="Page 1",
        page_number=1,
        entity_or_ticker="Builders Bank",
        metric_key="fees",
        value_raw="$15.00",
        value_numeric=15.0,
        currency="USD",
        confidence=0.35,
    )
    stats = ProcessingStats(
        file_kind="pdf",
        total_pages_or_sheets=2,
        selected_pages_or_sheets=["Page 1"],
        records_extracted=2,
        file_size_bytes=524288,
        step_latencies={
            "parse_sec": 0.12,
            "ocr_sec": 0.0,
            "triage_sec": 0.03,
            "llm_sec": 2.95,
            "verify_sec": 0.10,
            "total_sec": 3.20,
        },
        elapsed_sec=3.2,
        within_sla=True,
        verification={
            "grounded_count": 1,
            "ungrounded_count": 1,
            "mismatch_count": 0,
            "avg_confidence": 0.655,
            "checks": [],
        },
    )
    return ExtractionResult(
        client_name="Kent Chiu",
        source_file=filename,
        detected_document_types=["bank_statement"],
        records=[rec1, rec2],
        stats=stats,
    )


class TestVerifierAndUI(unittest.TestCase):
    def test_verifier_source_grounding_and_confidence_calibration(self) -> None:
        units = [
            PageUnit(
                unit_id="p1",
                page_number=1,
                section_or_sheet="Page 1",
                text="NVDA 420 shares @ $141.80 Market Value $59,556.00 Cost Basis $40,000.00 Unrealized Gain $19,556.00",
            ),
            PageUnit(
                unit_id="p2",
                page_number=2,
                section_or_sheet="Page 2",
                text="Cash Sweep Balance $10,444.00 Total Portfolio Value $70,000.00",
            ),
        ]
        records = [
            ExtractedRecord(record_id=1, document_type="investment", page_number=1, section_or_sheet="Page 1", entity_or_ticker="NVDA", metric_key="shares", value_raw="420", value_numeric=420),
            ExtractedRecord(record_id=2, document_type="investment", page_number=1, section_or_sheet="Page 1", entity_or_ticker="NVDA", metric_key="market_price", value_raw="$141.80", value_numeric=141.80, currency="USD"),
            ExtractedRecord(record_id=3, document_type="investment", page_number=1, section_or_sheet="Page 1", entity_or_ticker="NVDA", metric_key="market_value", value_raw="$59,556.00", value_numeric=59556.0, currency="USD"),
            ExtractedRecord(record_id=4, document_type="investment", page_number=1, section_or_sheet="Page 1", entity_or_ticker="NVDA", metric_key="cost_basis", value_raw="$40,000.00", value_numeric=40000.0, currency="USD"),
            ExtractedRecord(record_id=5, document_type="investment", page_number=1, section_or_sheet="Page 1", entity_or_ticker="NVDA", metric_key="unrealized_pl", value_raw="$19,556.00", value_numeric=19556.0, currency="USD"),
            # Grounded on another page (page 2 instead of 1)
            ExtractedRecord(record_id=6, document_type="investment", page_number=1, section_or_sheet="Page 1", entity_or_ticker="Portfolio", metric_key="total_portfolio_value", value_raw="$70,000.00", value_numeric=70000.0, currency="USD"),
            # Hallucinated number not present anywhere in source text
            ExtractedRecord(record_id=7, document_type="investment", page_number=1, section_or_sheet="Page 1", entity_or_ticker="AAPL", metric_key="market_value", value_raw="$999,888.77", value_numeric=999888.77, currency="USD"),
        ]

        verified, summary = verify_extraction(records, units)
        self.assertGreaterEqual(verified[0].confidence, 0.94)
        self.assertEqual(verified[5].confidence, 0.88)
        self.assertEqual(verified[6].confidence, 0.35)
        self.assertEqual(summary["grounded_count"], 6)
        self.assertEqual(summary["ungrounded_count"], 1)
        self.assertEqual(summary["ungrounded_record_ids"], [7])

        checks = {c["name"]: c for c in summary["checks"]}
        self.assertEqual(checks["Position math (NVDA)"]["status"], "pass")
        self.assertEqual(checks["Unrealized P&L (NVDA)"]["status"], "pass")

    def test_verifier_detects_bank_and_funding_mismatches(self) -> None:
        units = [PageUnit(unit_id="p1", page_number=1, section_or_sheet="Page 1", text="1000 500 200 999 100000 60000 40000")]
        records = [
            ExtractedRecord(record_id=1, document_type="bank_statement", page_number=1, entity_or_ticker="Checking", metric_key="beginning_balance", value_raw="$1,000", value_numeric=1000),
            ExtractedRecord(record_id=2, document_type="bank_statement", page_number=1, entity_or_ticker="Checking", metric_key="total_deposits", value_raw="$500", value_numeric=500),
            ExtractedRecord(record_id=3, document_type="bank_statement", page_number=1, entity_or_ticker="Checking", metric_key="total_withdrawals", value_raw="$200", value_numeric=200),
            ExtractedRecord(record_id=4, document_type="bank_statement", page_number=1, entity_or_ticker="Checking", metric_key="ending_balance", value_raw="$999", value_numeric=999),
            ExtractedRecord(record_id=5, document_type="funding", page_number=1, entity_or_ticker="Sequoia Fund X", metric_key="commitment", value_raw="$100,000", value_numeric=100000),
            ExtractedRecord(record_id=6, document_type="funding", page_number=1, entity_or_ticker="Sequoia Fund X", metric_key="called_capital", value_raw="$60,000", value_numeric=60000),
            ExtractedRecord(record_id=7, document_type="funding", page_number=1, entity_or_ticker="Sequoia Fund X", metric_key="uncalled_capital", value_raw="$40,000", value_numeric=40000),
        ]
        _, summary = verify_extraction(records, units)
        checks = {c["name"]: c for c in summary["checks"]}
        self.assertEqual(checks["Bank balance (Checking)"]["status"], "mismatch")
        self.assertEqual(checks["Bank balance (Checking)"]["delta"], -301.0)
        self.assertEqual(checks["Fund commitment (Sequoia Fund X)"]["status"], "pass")
        self.assertEqual(summary["mismatch_count"], 1)

    def test_verifier_portfolio_sum_respects_currency_boundaries(self) -> None:
        units = [PageUnit(unit_id="s1", page_number=1, section_or_sheet="Investments", text="60000 70000 10000 140000 513600 80000 593600")]
        records = [
            ExtractedRecord(record_id=1, document_type="investment", page_number=1, entity_or_ticker="NVDA", metric_key="market_value", value_raw="$60,000", value_numeric=60000, currency="USD"),
            ExtractedRecord(record_id=2, document_type="investment", page_number=1, entity_or_ticker="MSFT", metric_key="market_value", value_raw="$70,000", value_numeric=70000, currency="USD"),
            ExtractedRecord(record_id=3, document_type="investment", page_number=1, entity_or_ticker="Sweep", metric_key="cash_sweep", value_raw="$10,000", value_numeric=10000, currency="USD"),
            ExtractedRecord(record_id=4, document_type="investment", page_number=1, entity_or_ticker="US_Portfolio", metric_key="total_portfolio_value", value_raw="$140,000", value_numeric=140000, currency="USD"),
            ExtractedRecord(record_id=5, document_type="investment", page_number=1, entity_or_ticker="0700.HK", metric_key="market_value", value_raw="HK$513,600", value_numeric=513600, currency="HKD"),
            ExtractedRecord(record_id=6, document_type="investment", page_number=1, entity_or_ticker="9988.HK", metric_key="market_value", value_raw="HK$80,000", value_numeric=80000, currency="HKD"),
            ExtractedRecord(record_id=7, document_type="investment", page_number=1, entity_or_ticker="HK_Portfolio", metric_key="total_portfolio_value", value_raw="HK$593,600", value_numeric=593600, currency="HKD"),
        ]
        _, summary = verify_extraction(records, units)
        checks = {c["name"]: c for c in summary["checks"]}
        self.assertEqual(checks["Portfolio sum (US_Portfolio, USD)"]["status"], "pass")
        self.assertEqual(checks["Portfolio sum (HK_Portfolio, HKD)"]["status"], "pass")
        self.assertEqual(summary["mismatch_count"], 0)

        # Currency-less total must not sum explicitly mixed-currency holdings
        ambiguous_records = [
            ExtractedRecord(record_id=1, document_type="investment", page_number=1, entity_or_ticker="NVDA", metric_key="market_value", value_raw="$60,000", value_numeric=60000, currency="USD"),
            ExtractedRecord(record_id=2, document_type="investment", page_number=1, entity_or_ticker="0700.HK", metric_key="market_value", value_raw="HK$513,600", value_numeric=513600, currency="HKD"),
            ExtractedRecord(record_id=3, document_type="investment", page_number=1, entity_or_ticker="All", metric_key="total_portfolio_value", value_raw="140,000", value_numeric=140000, currency=""),
        ]
        _, amb_summary = verify_extraction(ambiguous_records, units)
        self.assertEqual(amb_summary["checks"], [])

    def test_page_triage_word_boundary_prevents_short_acronym_false_hits(self) -> None:
        kws = _load_schema_keywords(load_extraction_schema())
        # Prose containing substrings 'irr' (irrevocable), 'apr' (April), 'nav' (navigation), 'srs' (users), 'safe' (safeguard)
        prose = (
            "In April, users should safeguard irrevocable beneficiary notices via portal navigation "
            "without disclosing confidential policy details."
        )
        score_prose, sigs_prose = score_financial_page(prose, keywords=kws)
        self.assertEqual(score_prose, 0.0)
        self.assertEqual(sigs_prose, [])

        # Genuine standalone acronyms & T-Bill prefix code BS26110T must still match
        real = "Net IRR 14.2%, NAV $250,000, SRS BS26110T."
        score_real, sigs_real = score_financial_page(real, keywords=kws)
        self.assertGreater(score_real, 10.0)
        self.assertIn("irr", sigs_real)
        self.assertIn("nav", sigs_real)
        self.assertIn("srs", sigs_real)
        self.assertIn("bs2", sigs_real)

    def test_page_triage_doc_type_profile_running_header_and_glossary_wall(self) -> None:
        schema = load_extraction_schema()
        kw_by_cat = _load_schema_keywords_by_category(schema)

        # Simulate a 10-page brokerage PDF where 'illustration' appears in every page footer,
        # p9 is a genuine bank summary page (mixed-doc safety), and p10 is a 3000-char glossary wall.
        pages = []
        for i in range(1, 9):
            pages.append(
                PageUnit(
                    unit_id=f"p{i}",
                    page_number=i,
                    section_or_sheet=f"Page {i}",
                    text=f"Portfolio Summary Market Value $120,000 Cost Basis $95,000 Equities 100 Shares\nFor illustration purposes only.",
                )
            )
        pages.append(
            PageUnit(
                unit_id="p9",
                page_number=9,
                section_or_sheet="Page 9",
                text="Account Summary Beginning Balance $10,000.00 Ending Balance $15,000.00 Total Deposits $5,000.00\nFor illustration purposes only.",
            )
        )
        glossary_wall = (
            "Glossary of Terms: Market value means current price. Cost basis means original purchase price. "
            "Unrealized gain or loss refers to paper return. Asset allocation describes holdings mix. "
            + ("Standard disclosure language describing brokerage terms without figures. " * 45)
        )
        pages.append(PageUnit(unit_id="p10", page_number=10, section_or_sheet="Page 10", text=glossary_wall))

        dominant, repeated = _analyze_document_triage_profile(pages, kw_by_cat)
        self.assertIn("investment", dominant)
        self.assertIn("illustration", repeated)

        # Mixed-doc safety: bank page p9 still scores strongly despite 'investment' being dominant
        sc_bank, sigs_bank = score_financial_page(
            pages[8].text,
            keywords_by_cat=kw_by_cat,
            dominant_doc_types=dominant,
            repeated_keywords=repeated,
        )
        self.assertGreater(sc_bank, 15.0)
        self.assertNotIn("illustration", sigs_bank)

        # Glossary prose wall (>2500 chars, 0 numbers) is capped below min_page_signal_score (2.0)
        sc_wall, _ = score_financial_page(
            pages[9].text,
            keywords_by_cat=kw_by_cat,
            dominant_doc_types=dominant,
            repeated_keywords=repeated,
        )
        self.assertLessEqual(sc_wall, 1.5)

    def test_compact_sorted_text_removes_padding_while_keeping_columns(self) -> None:
        raw = "   \n   NVDA Corp        420        $141.80        $59,556.00   \n\n   Total Portfolio               $59,556.00\n"
        compacted = _compact_sorted_text(raw)
        self.assertEqual(compacted, "NVDA Corp | 420 | $141.80 | $59,556.00\nTotal Portfolio | $59,556.00")

    def test_density_aware_text_chunking_merges_sparse_and_splits_dense(self) -> None:
        # 9 sparse insurance pages (~1800 chars each, 0-1 numbers) -> 1 single text-only call
        sparse_units = [
            PageUnit(
                unit_id=f"p{i}",
                page_number=i,
                section_or_sheet=f"Page {i}",
                text=("Policy benefit clause without figures. " * 45) + ("Sum Assured $500,000" if i == 1 else ""),
            )
            for i in range(1, 10)
        ]
        sparse_chunks = chunk_units_for_llm(
            sparse_units,
            pages_per_call=4,
            max_chars_per_call=12000,
            use_vision=False,
        )
        self.assertEqual(len(sparse_chunks), 1)
        self.assertEqual(len(sparse_chunks[0]), 9)

        # Prompt builder preserves full sparse chunk without truncating pages
        prompt = build_user_prompt(
            chunk=sparse_chunks[0],
            client_name="Kent",
            source_file="policy.pdf",
            doc_type_hint=None,
            solution_mode="large_pdf_triage",
            schema=load_extraction_schema(),
            use_vision=False,
            max_chars_per_call=12000,
        )
        self.assertNotIn("...[truncated]", prompt)
        self.assertIn("### [Page 9 | page=9]", prompt)

        # Vision mode must still obey pages_per_call=4 strictly even on sparse pages
        vision_chunks = chunk_units_for_llm(sparse_units, pages_per_call=4, max_chars_per_call=12000, use_vision=True)
        self.assertEqual([len(c) for c in vision_chunks], [4, 4, 1])

        # Dense holdings pages (200 numbers per page, small char size) split by max_numeric_tokens_per_call=300
        dense_page = " ".join(f"$1,{i:03d}.00" for i in range(200))
        dense_units = [
            PageUnit(unit_id=f"d{i}", page_number=i, section_or_sheet=f"Page {i}", text=dense_page)
            for i in range(1, 4)
        ]
        dense_chunks = chunk_units_for_llm(
            dense_units,
            pages_per_call=4,
            max_chars_per_call=12000,
            use_vision=False,
            max_numeric_tokens_per_call=300,
        )
        self.assertEqual(len(dense_chunks), 3)

    def test_coordinator_config_override_and_dropin_backends_layout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            local_cfg = Path(td) / "config.local.yaml"
            local_cfg.write_text(
                "\n".join(
                    [
                        "llm:",
                        "  provider: coordinator",
                        "paddle_ocr:",
                        "  provider: coordinator",
                        "backends:",
                        "  coordinator:",
                        "    base_url: 'https://coord.example.internal'",
                        "    api_key: 'fake-jwt-token'",
                        "    model: 'Qwen3.8-27B-FP8'",
                        "    cookie: 'session=abc123'",
                        "  coordinator_ocr:",
                        "    model: 'centralized-ocr'",
                        "    model_back: 'centralized-ocr/v1/ocr/file'",
                    ]
                ),
                encoding="utf-8",
            )
            cfg = load_config(local_override_path=local_cfg)
            self.assertEqual(cfg.llm.provider, "coordinator")
            self.assertEqual(active_llm_model(cfg), "Qwen3.8-27B-FP8")
            self.assertEqual(cfg.paddle_ocr.provider, "coordinator")
            # Inherited shared base_url, api_key, cookie from coordinator
            self.assertEqual(cfg.paddle_ocr.coordinator.base_url, "https://coord.example.internal")
            self.assertEqual(cfg.paddle_ocr.coordinator.api_key, "fake-jwt-token")
            self.assertEqual(cfg.paddle_ocr.coordinator.cookie, "session=abc123")

            qwen = QwenClient(cfg.llm)
            self.assertEqual(qwen.chat_url, "https://coord.example.internal/v1/chat/completions")
            self.assertEqual(_resolve_openai_url("https://coord.example.internal/v1", "/v1/chat/completions"), "https://coord.example.internal/v1/chat/completions")
            self.assertEqual(qwen._headers()["Authorization"], "Bearer fake-jwt-token")
            self.assertEqual(qwen._headers()["Cookie"], "session=abc123")

            ocr = PaddleOCRClient(cfg.paddle_ocr)
            self.assertEqual(ocr.coordinator_ocr_url, "https://coord.example.internal/centralized-ocr/v1/ocr/file")
            self.assertTrue(ocr.supports_whole_pdf_ocr)

    def test_coordinator_sse_and_json_parsers_plus_llm_400_fallback(self) -> None:
        # 1. Coordinator OCR JSON per-page payload
        json_body = json.dumps(
            {
                "pages": [
                    {"page": 1, "markdown": "Policy Schedule Sum Assured $1,000,000"},
                    {"page": 2, "markdown": "Cash Value Table $150,000"},
                ]
            }
        )
        full, pmap = parse_coordinator_ocr_response(json_body, "application/json")
        self.assertEqual(len(pmap), 2)
        self.assertIn("Sum Assured", pmap[1])
        self.assertIn("Cash Value", full)

        # 2. Coordinator OCR SSE stream payload
        sse_body = (
            'data: {"page": 1, "content": "Portfolio Summary $500,000"}\n\n'
            'data: {"page": 2, "content": "NVDA 100 shares $14,000"}\n\n'
            "data: [DONE]\n"
        )
        full_sse, pmap_sse = parse_coordinator_ocr_response(sse_body, "text/event-stream")
        self.assertEqual(pmap_sse[1], "Portfolio Summary $500,000")
        self.assertEqual(pmap_sse[2], "NVDA 100 shares $14,000")
        self.assertIn("NVDA", full_sse)

        # 3. Coordinator LLM SSE stream content assembly
        llm_sse = (
            'data: {"choices":[{"delta":{"content":"{\\"r\\":[["}}]}\n'
            'data: {"choices":[{"delta":{"content":"\\"investment\\",\\"Page 1\\",1,\\"NVDA\\",\\"market_value\\",\\"$50,000\\",\\"USD\\",\\"\\",\\"\\",\\"\\"]]}"}}]}\n'
            "data: [DONE]\n"
        )
        assembled = _extract_content_from_chat_response(llm_sse, "text/event-stream")
        self.assertTrue(assembled.startswith('{"r":'))

        # 4. QwenClient coordinator 400 fallback retries without chat_template_kwargs
        cfg = load_config()
        cfg.llm.provider = "coordinator"
        cfg.llm.coordinator.base_url = "https://coord.example.internal"
        cfg.llm.coordinator.api_key = "fake-token"
        cfg.llm.coordinator.model = "Qwen3.8-27B-FP8"
        cfg.llm.coordinator.max_retries = 0
        client = QwenClient(cfg.llm, schema=load_extraction_schema(cfg))

        sent_payloads = []
        resp_400 = httpx.Response(400, json={"error": "unknown field chat_template_kwargs"}, request=httpx.Request("POST", client.chat_url))
        resp_200 = httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=llm_sse,
            request=httpx.Request("POST", client.chat_url),
        )

        async def _fake_post(url, headers=None, json=None):
            sent_payloads.append(dict(json or {}))
            return resp_400 if len(sent_payloads) == 1 else resp_200

        mock_http = AsyncMock()
        mock_http.__aenter__.return_value = mock_http
        mock_http.post.side_effect = _fake_post

        with patch("solutions.qwen_client.httpx.AsyncClient", return_value=mock_http):
            recs = asyncio.run(
                client.extract_chunk(
                    chunk=[PageUnit(unit_id="p1", page_number=1, section_or_sheet="Page 1", text="NVDA $50,000")],
                    client_name="Kent",
                    source_file="test.pdf",
                    doc_type_hint=None,
                    use_vision=False,
                    budget=DeadlineBudget(50.0, 4.0),
                )
            )
        self.assertEqual(len(sent_payloads), 2)
        self.assertIn("chat_template_kwargs", sent_payloads[0])
        self.assertNotIn("chat_template_kwargs", sent_payloads[1])
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0].entity_or_ticker, "NVDA")

    def test_page_triage_uses_coordinator_whole_pdf_ocr_in_single_call(self) -> None:
        cfg = load_config()
        pdf_path = Path(__file__).resolve().parents[1] / "dataset" / "scanned_insurance_65pages.pdf"

        fake_ocr = MagicMock()
        fake_ocr.supports_whole_pdf_ocr = True
        fake_ocr.default_timeout = 60.0
        fake_ocr.ocr_pdf_file = AsyncMock(
            return_value={
                i: (
                    "Policy Schedule Sum Assured $2,000,000 Annual Premium $24,000 Cash Value $180,000"
                    if i in (1, 60)
                    else "General terms and conditions boilerplate legal text without figures."
                )
                for i in range(1, 66)
            }
        )
        fake_ocr.ocr_batch = AsyncMock(return_value={})

        selected, total, is_large, ocr_count, warnings = asyncio.run(
            extract_and_triage_pdf_pages(
                pdf_bytes=pdf_path.read_bytes(),
                cfg=cfg,
                ocr_client=fake_ocr,
                budget=DeadlineBudget(50.0, 4.0),
                filename=pdf_path.name,
            )
        )
        self.assertTrue(is_large)
        self.assertEqual(total, 65)
        self.assertEqual(ocr_count, 65)
        fake_ocr.ocr_pdf_file.assert_awaited_once()
        fake_ocr.ocr_batch.assert_not_awaited()
        self.assertEqual([u.page_number for u in selected], [1, 60])

    def test_batch_run_skips_existing_by_default_and_retries_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            in_dir = td_path / "in"
            out_dir = td_path / "out"
            runs_dir = td_path / "runs"
            in_dir.mkdir()
            f_a = in_dir / "doc_a.pdf"
            f_b = in_dir / "doc_b.pdf"
            f_a.write_bytes(b"%PDF-1.4 A")
            f_b.write_bytes(b"%PDF-1.4 B")

            calls: list[str] = []
            fail_b = {"flag": True}

            async def _fake_process(*, file_bytes, filename, client_name, cfg, **kwargs):
                calls.append(filename)
                if filename == "doc_b.pdf" and fail_b["flag"]:
                    raise RuntimeError("transient timeout")
                res = _sample_result(filename)
                from utils.models import records_to_csv
                csv_text = records_to_csv(res.records, list(cfg.csv.columns))
                units = [PageUnit(unit_id="p1", page_number=1, section_or_sheet="Page 1", text="$25,000.00")]
                return res, csv_text, units

            cfg_path = Path(__file__).resolve().parents[1] / "config.yaml"
            with (
                patch.object(batch_run, "process_document_with_units", side_effect=_fake_process),
                patch.object(batch_run, "resolve_runs_dir", return_value=runs_dir),
            ):
                # Run 1: doc_a succeeds, doc_b fails
                s1 = asyncio.run(
                    batch_run.run_batch(
                        files=[f_a, f_b],
                        output_dir=out_dir,
                        client_name="Kent Chiu",
                        document_type=None,
                        workers=1,
                        config_path=cfg_path,
                    )
                )
                self.assertEqual(s1["succeeded"], 1)
                self.assertEqual(s1["failed"], 1)
                self.assertEqual(calls, ["doc_a.pdf", "doc_b.pdf"])
                self.assertTrue((out_dir / "doc_a.csv").is_file())
                self.assertFalse((out_dir / "doc_b.csv").is_file())

                # Run 2 (default skip_existing=True): skips doc_a, retries only doc_b, reuses same run_id in-place
                calls.clear()
                fail_b["flag"] = False
                s2 = asyncio.run(
                    batch_run.run_batch(
                        files=[f_a, f_b],
                        output_dir=out_dir,
                        client_name="Kent Chiu",
                        document_type=None,
                        workers=1,
                        config_path=cfg_path,
                    )
                )
                self.assertEqual(calls, ["doc_b.pdf"])
                self.assertEqual(s2["run_id"], s1["run_id"])
                self.assertEqual(s2["skipped_existing"], 1)
                self.assertEqual(s2["succeeded"], 2)
                self.assertEqual(s2["failed"], 0)
                self.assertEqual(s2["total_records"], 4)  # 2 from cached doc_a + 2 from retried doc_b
                manifest = get_run(runs_dir, s2["run_id"])
                self.assertEqual(len(manifest["files"]), 2)
                self.assertEqual({f["extract_status"] for f in manifest["files"]}, {"ok"})

                # Run 3 (--overwrite / skip_existing=False): re-runs both files cleanly
                calls.clear()
                s3 = asyncio.run(
                    batch_run.run_batch(
                        files=[f_a, f_b],
                        output_dir=out_dir,
                        client_name="Kent Chiu",
                        document_type=None,
                        workers=1,
                        config_path=cfg_path,
                        skip_existing=False,
                    )
                )
                self.assertEqual(calls, ["doc_a.pdf", "doc_b.pdf"])
                self.assertEqual(s3["skipped_existing"], 0)
                self.assertNotEqual(s3["run_id"], s2["run_id"])

    def test_multi_input_dirs_run_meta_csv_and_output_report_api(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ds1 = td_path / "ds1"
            ds2 = td_path / "ds2"
            outputs_root = td_path / "outputs"
            run_out = outputs_root / "exp1"
            runs_dir = td_path / "runs"
            ds1.mkdir()
            ds2.mkdir()
            f1 = ds1 / "alpha.pdf"
            f2 = ds2 / "beta.xlsx"
            f1.write_bytes(b"%PDF-1.4 " + b"x" * 2048)
            f2.write_bytes(b"PK\x03\x04" + b"y" * 4096)

            # Verify CLI accepts multiple input folders in both space-separated and repeated forms
            args = batch_run.parse_args(
                ["--input-dir", str(ds1), str(ds2), "--output-dir", str(run_out), "--workers", "2"]
            )
            self.assertEqual(args.input_dirs, [ds1, ds2])
            self.assertTrue(args.skip_existing)

            collected = batch_run.collect_files(args.input_dirs, "*")
            self.assertEqual([p.name for p in collected], ["alpha.pdf", "beta.xlsx"])

            fail_beta = {"flag": True}

            async def _fake_proc(*, file_bytes, filename, client_name, cfg, **kwargs):
                if filename == "beta.xlsx" and fail_beta["flag"]:
                    raise RuntimeError("beta failed first")
                res = _sample_result(filename)
                res.stats.file_kind = "excel" if filename.endswith(".xlsx") else "pdf"
                res.stats.total_pages_or_sheets = 12 if filename.endswith(".pdf") else 3
                res.stats.elapsed_sec = 14.5 if filename.endswith(".pdf") else 6.2
                res.stats.step_latencies = {
                    "parse_sec": 0.4,
                    "ocr_sec": 1.1 if filename.endswith(".pdf") else 0.0,
                    "triage_sec": 0.2,
                    "llm_sec": 12.7 if filename.endswith(".pdf") else 5.7,
                    "verify_sec": 0.1,
                    "total_sec": res.stats.elapsed_sec,
                }
                from utils.models import records_to_csv
                return res, records_to_csv(res.records, list(cfg.csv.columns)), []

            cfg_path = Path(__file__).resolve().parents[1] / "config.yaml"
            with (
                patch.object(batch_run, "process_document_with_units", side_effect=_fake_proc),
                patch.object(batch_run, "resolve_runs_dir", return_value=runs_dir),
                patch.object(api_app, "_outputs_root", return_value=outputs_root),
                patch.object(api_app, "_runs_dir", return_value=runs_dir),
            ):
                # Pass 1: alpha ok, beta error -> run_meta.csv records both
                asyncio.run(
                    batch_run.run_batch(
                        files=collected,
                        output_dir=run_out,
                        client_name="Kent",
                        document_type=None,
                        workers=1,
                        config_path=cfg_path,
                    )
                )
                self.assertTrue((run_out / "run_meta.csv").is_file())

                client = TestClient(api_app.app)
                r_list = client.get("/api/outputs")
                self.assertEqual(r_list.status_code, 200)
                self.assertEqual(r_list.json()["folders"][0]["folder"], "exp1")
                self.assertEqual(r_list.json()["folders"][0]["failed"], 1)

                # Pass 2: rerun same output folder -> skips alpha, updates beta to ok in run_meta.csv
                fail_beta["flag"] = False
                asyncio.run(
                    batch_run.run_batch(
                        files=collected,
                        output_dir=run_out,
                        client_name="Kent",
                        document_type=None,
                        workers=1,
                        config_path=cfg_path,
                    )
                )

                r_rep = client.get("/api/outputs/report?folder=exp1")
                self.assertEqual(r_rep.status_code, 200)
                rep = r_rep.json()
                self.assertEqual(rep["source"], "run_meta.csv")
                self.assertEqual(rep["summary"]["succeeded"], 2)
                self.assertEqual(rep["summary"]["failed"], 0)
                by_fn = {r["filename"]: r for r in rep["rows"]}
                self.assertEqual(by_fn["alpha.pdf"]["total_pages"], 12)
                self.assertEqual(by_fn["alpha.pdf"]["llm_sec"], 12.7)
                self.assertGreater(by_fn["alpha.pdf"]["file_size_mb"], 0.0)
                self.assertEqual(by_fn["beta.xlsx"]["status"], "ok")
                self.assertEqual(by_fn["beta.xlsx"]["total_pages"], 3)

                r_csv = client.get("/api/outputs/meta-csv?folder=exp1")
                self.assertEqual(r_csv.status_code, 200)
                self.assertIn("parse_sec,ocr_sec,triage_sec,llm_sec,verify_sec", r_csv.text)
                self.assertIn("beta.xlsx", r_csv.text)

                # UI includes scatter chart X-axis toggles, auto-refresh, foldable right panel, and feedback box
                r_ui = client.get("/ui")
                self.assertIn("axisSizeBtn", r_ui.text)
                self.assertIn("axisPagesBtn", r_ui.text)
                self.assertIn("autoRefreshChk", r_ui.text)
                self.assertIn("toggleLeftPaneBtn", r_ui.text)
                self.assertIn("toggleRightPaneBtn", r_ui.text)
                self.assertIn("saveFeedbackBtn", r_ui.text)
                self.assertNotIn("Needs Fix", r_ui.text)

                # Feedback API saves timestamped JSON under outputs/feedback/
                r_fb = client.post(
                    "/api/feedback",
                    json={
                        "feedback": "Page 3 bond market value looks great; check accrued interest.",
                        "filename": "alpha.pdf",
                        "run_id": "run-1",
                        "file_id": "alpha",
                        "page_number": 3,
                        "has_output_on_page": True,
                        "page_rows_count": 4,
                        "total_rows_count": 12,
                    },
                )
                self.assertEqual(r_fb.status_code, 200)
                fb_entry = r_fb.json()["entry"]
                self.assertIn("feedback/", fb_entry["saved_file"])
                saved_files = list((outputs_root / "feedback").glob("*.json"))
                self.assertEqual(len(saved_files), 1)

                r_fb_list = client.get("/api/feedback?filename=alpha.pdf")
                self.assertEqual(r_fb_list.status_code, 200)
                self.assertEqual(len(r_fb_list.json()["items"]), 1)
                self.assertIn("accrued interest", r_fb_list.json()["items"][0]["feedback"])

    def test_run_store_lifecycle_labeling_and_exports(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            runs_dir = Path(td) / "runs"
            run_id = create_run(runs_dir, source="batch", client_name="Kent Chiu", label="Test Batch")

            pdf_path = Path(__file__).resolve().parents[1] / "dataset" / "builders_bank_sample_statement.pdf"
            res = _sample_result(pdf_path.name)
            units = [PageUnit(unit_id="p1", page_number=1, section_or_sheet="Page 1", text="Ending Balance $25,000.00")]

            entry = save_file_result(
                runs_dir, run_id, filename=pdf_path.name, file_bytes=pdf_path.read_bytes(), result=res, csv_text="a,b\n", units=units
            )
            finalize_run(runs_dir, run_id, total_elapsed_sec=3.2, workers=2)

            runs = list_runs(runs_dir)
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0]["run_id"], run_id)
            self.assertEqual(runs[0]["label_counts"]["pending"], 1)

            detail = save_file_labels(
                runs_dir,
                run_id,
                entry["file_id"],
                {
                    "status": "approved",
                    "ground_truth_document_types": ["bank_statement"],
                    "issue_tags": ["hallucination"],
                    "reviewer_note": "Removed false fee row and corrected ending balance",
                    "row_edits": {"1": {"value_raw": "$25,100.00"}},
                    "deleted_record_ids": [2],
                    "added_rows": [
                        {
                            "document_type": "bank_statement",
                            "section_or_sheet": "Page 1",
                            "page_number": 1,
                            "entity_or_ticker": "Builders Bank",
                            "metric_key": "interest_earned",
                            "value_raw": "$42.50",
                            "currency": "USD",
                        }
                    ],
                },
            )
            self.assertEqual(detail["labels"]["status"], "approved")
            eff = detail["effective_records"]
            self.assertEqual(len(eff), 3)
            by_state = {r["_state"]: r for r in eff}
            self.assertEqual(by_state["edited"]["value_raw"], "$25,100.00")
            self.assertEqual(by_state["edited"]["value_numeric"], 25100.0)
            self.assertEqual(by_state["edited"]["_raw"]["value_raw"], "$25,000.00")
            self.assertEqual(by_state["deleted"]["record_id"], 2)
            self.assertEqual(by_state["added"]["metric_key"], "interest_earned")

            csv_out = export_run_csv(
                runs_dir,
                run_id,
                columns=["record_id", "source_file", "document_type", "entity_or_ticker", "metric_key", "value_raw", "value_numeric", "currency"],
                approved_only=True,
            )
            self.assertIn("$25,100.00", csv_out)
            self.assertIn("$42.50", csv_out)
            self.assertNotIn("$15.00", csv_out)

            golden = export_golden_jsonl(runs_dir, run_id, approved_only=True)
            row = json.loads(golden.strip())
            self.assertEqual(row["label_status"], "approved")
            self.assertEqual(row["raw_records_count"], 2)
            self.assertEqual(row["verified_records_count"], 2)
            self.assertEqual(row["edits_count"], 1)
            self.assertEqual(row["deleted_count"], 1)
            self.assertEqual(row["added_count"], 1)

            with self.assertRaises(ValueError):
                get_run(runs_dir, "../escape")
            with self.assertRaises(ValueError):
                get_file_detail(runs_dir, run_id, "../escape")

            delete_run(runs_dir, run_id)
            self.assertEqual(list_runs(runs_dir), [])

    def test_real_dataset_preview_renderers(self) -> None:
        ds = Path(__file__).resolve().parents[1] / "dataset"
        png = render_pdf_page_png(ds / "builders_bank_sample_statement.pdf", 1)
        self.assertTrue(png.startswith(b"\x89PNG"))

        xl = render_excel_preview(ds / "personal_wealth_multisheet.xlsx")
        self.assertGreaterEqual(len(xl["sheets"]), 1)
        self.assertGreater(xl["sheets"][0]["row_count"], 0)

        jpg = render_image_preview_jpeg(ds / "sample_brokerage_photo.jpg", "sample_brokerage_photo.jpg")
        self.assertEqual(jpg[:2], b"\xff\xd8")

    def test_fastapi_ui_and_run_labeling_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            runs_dir = Path(td) / "runs"
            with patch.object(api_app, "_runs_dir", return_value=runs_dir):
                run_id = create_run(runs_dir, source="ui", client_name="Alice", label="UI Smoke Run")
                pdf_path = Path(__file__).resolve().parents[1] / "dataset" / "builders_bank_sample_statement.pdf"
                entry = save_file_result(
                    runs_dir,
                    run_id,
                    filename=pdf_path.name,
                    file_bytes=pdf_path.read_bytes(),
                    result=_sample_result(pdf_path.name),
                    units=[PageUnit(unit_id="p1", page_number=1, section_or_sheet="Page 1", text="Ending Balance $25,000.00")],
                )
                finalize_run(runs_dir, run_id, total_elapsed_sec=2.1)

                client = TestClient(api_app.app)

                r_ui = client.get("/ui")
                self.assertEqual(r_ui.status_code, 200)
                self.assertIn("Financial Plan Review", r_ui.text)
                self.assertIn("ui/assets/css/app.css", r_ui.text)
                self.assertIn("ui/assets/js/app.js", r_ui.text)

                r_css = client.get("/ui/assets/css/app.css")
                self.assertEqual(r_css.status_code, 200)
                self.assertIn("--bg:", r_css.text)

                r_js = client.get("/ui/assets/js/app.js")
                self.assertEqual(r_js.status_code, 200)
                self.assertIn("renderScatterChart", r_js.text)

                self.assertEqual(client.get("/api/meta").status_code, 200)
                r_runs = client.get("/api/runs")
                self.assertEqual(r_runs.status_code, 200)
                self.assertEqual(r_runs.json()["runs"][0]["run_id"], run_id)

                fid = entry["file_id"]
                r_det = client.get(f"/api/runs/{run_id}/files/{fid}")
                self.assertEqual(r_det.status_code, 200)
                self.assertEqual(r_det.json()["preview"]["kind"], "pdf")

                r_prev = client.get(f"/api/runs/{run_id}/files/{fid}/preview?page=1")
                self.assertEqual(r_prev.status_code, 200)
                self.assertEqual(r_prev.headers["content-type"], "image/png")
                self.assertTrue(r_prev.content.startswith(b"\x89PNG"))

                r_lbl = client.put(
                    f"/api/runs/{run_id}/files/{fid}/labels",
                    json={"status": "approved", "ground_truth_document_types": ["bank_statement"], "reviewer_note": "Looks great"},
                )
                self.assertEqual(r_lbl.status_code, 200)
                self.assertEqual(r_lbl.json()["labels"]["status"], "approved")

                r_csv = client.get(f"/api/runs/{run_id}/export/csv?approved_only=true")
                self.assertEqual(r_csv.status_code, 200)
                self.assertIn("$25,000.00", r_csv.text)

                r_gold = client.get(f"/api/runs/{run_id}/export/golden?approved_only=true")
                self.assertEqual(r_gold.status_code, 200)
                self.assertIn('"label_status": "approved"', r_gold.text)

                r_del = client.delete(f"/api/runs/{run_id}")
                self.assertEqual(r_del.status_code, 200)
                self.assertEqual(client.get("/api/runs").json()["runs"], [])

    def test_multi_version_extraction_schema_v2_ylp_target(self) -> None:
        cfg = load_config()
        versions = list_schema_versions(cfg)
        self.assertIn("v1_standard", versions)
        self.assertIn("v2_ylp_target", versions)
        self.assertEqual(active_schema_version(cfg), "v1_standard")
        self.assertEqual(resolve_schema_path(cfg, "v1_standard").name, "extraction_schema.yaml")
        self.assertEqual(resolve_schema_path(cfg, "v2_ylp_target").name, "extraction_schema_ylp_v2.yaml")

        # Env override switches active version cleanly
        with patch.dict(os.environ, {"FIN_PLAN_SCHEMA_VERSION": "v2_ylp_target"}):
            self.assertEqual(active_schema_version(cfg), "v2_ylp_target")
            s_env = load_extraction_schema(cfg)
            self.assertIn("cash_on_hand", s_env["document_types"])
            self.assertIn("cpf", s_env["document_types"])

        # Unknown version raises explicit ValueError
        with self.assertRaises(ValueError):
            resolve_schema_path(cfg, "v99_unknown")

        s_v1 = load_extraction_schema(cfg, schema_version="v1_standard")
        s_v2 = load_extraction_schema(cfg, schema_version="v2_ylp_target")
        v2_types = set(s_v2["document_types"].keys())
        expected_v2 = {
            "cash_on_hand",
            "cpf",
            "srs",
            "investments",
            "insurance",
            "properties",
            "liabilities",
            "income",
            "expenses",
            "other",
        }
        self.assertEqual(v2_types, expected_v2)

        # Verify critical YLP v2 keys & remarks rules are present in compiled system prompt
        prompt_v2 = build_system_prompt(s_v2, doc_type_hint="cpf")
        for needle in (
            "cash_on_hand",
            "account_balance",
            "CPF Ordinary Account (OA)",
            "CPF Special Account (SA)",
            "CPF Retirement Account (RA)",
            "vehicle_number",
            "monthly_instalment_cash",
            "monthly_instalment_cpf",
            "projected_growth_rate",
            "sqft",
            "SGD",
            "divide by 12",
        ):
            self.assertIn(needle, prompt_v2)

        # Schema-aware normalize_doc_type respects active schema categories
        self.assertEqual(normalize_doc_type("cash", allowed_types=v2_types), "cash_on_hand")
        self.assertEqual(normalize_doc_type("cash", allowed_types=set(s_v1["document_types"].keys())), "bank_statement")
        self.assertEqual(normalize_doc_type("cpf", allowed_types=v2_types), "cpf")
        self.assertEqual(normalize_doc_type("srs", allowed_types=v2_types), "srs")
        self.assertEqual(normalize_doc_type("investment", allowed_types=v2_types), "investments")
        self.assertEqual(normalize_doc_type("real_estate", allowed_types=v2_types), "properties")
        self.assertEqual(normalize_doc_type("liability", allowed_types=v2_types), "liabilities")
        self.assertEqual(normalize_doc_type("income_tax", allowed_types=v2_types), "income")
        self.assertEqual(normalize_doc_type("monthly_expenses", allowed_types=v2_types), "expenses")

        # Triage keywords from v2 YAML score Singapore CPF/SRS/HDB/Housing Loan pages properly
        kw_v2 = _load_schema_keywords_by_category(s_v2)
        self.assertIn("cpf", kw_v2)
        self.assertIn("srs", kw_v2)
        self.assertIn("properties", kw_v2)
        cpf_text = "CPF Statement: Ordinary Account Balance S$120,000.00 Special Account S$85,000.00 Retirement Account S$0.00"
        sc_cpf, sigs_cpf = score_financial_page(cpf_text, keywords_by_cat=kw_v2)
        self.assertGreater(sc_cpf, 10.0)
        self.assertTrue(any("ordinary account" in s or "cpf" in s for s in sigs_cpf))

        # Verifier supports v2 category names ('investments' / 'cash_on_hand')
        units = [PageUnit(unit_id="p1", page_number=1, section_or_sheet="Page 1", text="DBS FD 50000 50000 100 10000")]
        v2_records = [
            ExtractedRecord(record_id=1, document_type="investments", page_number=1, entity_or_ticker="DBS", metric_key="shares", value_raw="100", value_numeric=100, currency="SGD"),
            ExtractedRecord(record_id=2, document_type="investments", page_number=1, entity_or_ticker="DBS", metric_key="market_price", value_raw="500", value_numeric=500, currency="SGD"),
            ExtractedRecord(record_id=3, document_type="investments", page_number=1, entity_or_ticker="DBS", metric_key="market_value", value_raw="50000", value_numeric=50000, currency="SGD"),
        ]
        _, summary_v2 = verify_extraction(v2_records, units)
        checks_v2 = {c["name"]: c for c in summary_v2["checks"]}
        self.assertEqual(checks_v2["Position math (DBS)"]["status"], "pass")

        # batch_run CLI flag parses --schema-version
        args = batch_run.parse_args(["--schema-version", "v2_ylp_target"])
        self.assertEqual(args.schema_version, "v2_ylp_target")

        # FastAPI endpoints honor ?schema_version=v2_ylp_target and reject unknown versions
        client = TestClient(api_app.app)
        r_schema = client.get("/schema?schema_version=v2_ylp_target")
        self.assertEqual(r_schema.status_code, 200)
        self.assertIn("cpf", r_schema.json()["document_types"])

        r_prompts = client.get("/prompts?schema_version=v2_ylp_target&document_type=properties")
        self.assertEqual(r_prompts.status_code, 200)
        pdata = r_prompts.json()
        self.assertEqual(pdata["schema_version"], "v2_ylp_target")
        self.assertEqual(pdata["schema_file"], "extraction_schema_ylp_v2.yaml")
        self.assertIn("properties", pdata["document_types"])
        self.assertIn("floor_area_unit", pdata["system_prompt"])

        r_meta = client.get("/api/meta?schema_version=v2_ylp_target")
        self.assertEqual(r_meta.status_code, 200)
        self.assertEqual(r_meta.json()["schema_version"], "v2_ylp_target")
        self.assertIn("cpf", r_meta.json()["keys_by_type"])

        r_bad = client.get("/schema?schema_version=nonexistent")
        self.assertEqual(r_bad.status_code, 400)

    def test_dual_triage_mode_hybrid_llm_and_rule_fallback(self) -> None:
        import pymupdf

        # 1. Language-agnostic structural geometry scores a pure Chinese financial table strongly
        #    while capping a long prose wall with zero numbers
        zh_table = (
            "投資組合明細表\n"
            "股票代號 | 股數 | 市價 | 總市值\n"
            "2330.TW | 1,000 | 980.00 | 980,000.00\n"
            "0700.HK | 500 | 420.50 | 210,250.00\n"
            "現金餘額：150,000.00\n"
            "預估年化殖利率：4.25%\n"
        )
        zh_feat = compute_structural_features(zh_table)
        self.assertGreater(zh_feat["struct_score"], 10.0)
        self.assertGreaterEqual(zh_feat["table_rows"], 2)
        self.assertGreaterEqual(zh_feat["kv_lines"], 1)

        prose_wall = "本契約條款說明名詞定義與一般性聲明，不包含任何具體保額或客戶數字資訊。" * 90
        wall_feat = compute_structural_features(prose_wall)
        self.assertLessEqual(wall_feat["struct_score"], 1.0)

        fp = build_page_fingerprint(
            PageUnit(unit_id="page_3", page_number=3, section_or_sheet="Page 3", text=zh_table),
            toc_titles=["資產明細"],
            struct_info=zh_feat,
        )
        self.assertIn("P3 [", fp)
        self.assertIn("資產明細", fp)
        self.assertIn("2330.TW", fp)

        # 2. Triage page-number parser handles JSON object, fenced JSON, and filters invalid pages
        self.assertEqual(
            parse_triage_page_numbers('```json\n{"p":[12, 2, 99, 2, 5]}\n```', valid_pages={1, 2, 5, 12}, max_pages=3),
            [2, 5, 12],
        )

        # 3. Build a 14-page synthetic PDF (mix of boilerplate + English/Chinese financial pages)
        doc = pymupdf.open()
        for i in range(1, 15):
            page = doc.new_page()
            if i in (2, 11):
                body = f"Page {i} Portfolio Holdings\nNVDA 100 $14,000.00\nMSFT 50 $21,000.00\nMarket Value $35,000.00"
            elif i == 12:
                # Continuation table without English headers (only numbers & tickers)
                body = "0700.HK | 500 | 420.50 | 210,250.00\n9988.HK | 300 | 88.00 | 26,400.00\n2330.TW | 1,000 | 980.00 | 980,000.00"
            else:
                body = f"General Terms and Conditions section {i}. " * 40
            page.insert_text((50, 72), body, fontsize=10)
        pdf_bytes = doc.tobytes()
        doc.close()

        cfg = load_config()
        ocr = PaddleOCRClient(cfg.paddle_ocr)

        # 3a. hybrid_llm mode calls qwen_client.select_triage_pages once and honors returned pages
        mock_qwen = MagicMock()
        mock_qwen.select_triage_pages = AsyncMock(return_value=[2, 11, 12])
        timings_hybrid: dict = {}
        units_h, total_h, is_large_h, _, warns_h = asyncio.run(
            extract_and_triage_pdf_pages(
                pdf_bytes=pdf_bytes,
                cfg=cfg,
                ocr_client=ocr,
                budget=DeadlineBudget(50.0, 4.0),
                filename="mixed_14p.pdf",
                timings=timings_hybrid,
                qwen_client=mock_qwen,
                triage_mode="hybrid_llm",
            )
        )
        self.assertTrue(is_large_h)
        self.assertEqual(total_h, 14)
        self.assertEqual(mock_qwen.select_triage_pages.await_count, 1)
        self.assertEqual([u.page_number for u in units_h], [2, 11, 12])
        self.assertEqual(timings_hybrid["triage_mode"], "hybrid_llm")
        self.assertTrue(timings_hybrid["triage_llm_used"])
        self.assertEqual(warns_h, [])

        # 3b. rule mode NEVER calls qwen_client.select_triage_pages
        mock_qwen_rule = MagicMock()
        mock_qwen_rule.select_triage_pages = AsyncMock(return_value=[1])
        timings_rule: dict = {}
        units_r, _, _, _, _ = asyncio.run(
            extract_and_triage_pdf_pages(
                pdf_bytes=pdf_bytes,
                cfg=cfg,
                ocr_client=ocr,
                budget=DeadlineBudget(50.0, 4.0),
                filename="mixed_14p.pdf",
                timings=timings_rule,
                qwen_client=mock_qwen_rule,
                triage_mode="rule",
            )
        )
        self.assertEqual(mock_qwen_rule.select_triage_pages.await_count, 0)
        self.assertEqual(timings_rule["triage_mode"], "rule")
        self.assertFalse(timings_rule["triage_llm_used"])
        self.assertIn(2, [u.page_number for u in units_r])
        self.assertIn(11, [u.page_number for u in units_r])

        # 3c. hybrid_llm gracefully falls back to deterministic ranking if LLM router errors
        mock_qwen_err = MagicMock()
        mock_qwen_err.select_triage_pages = AsyncMock(side_effect=RuntimeError("router timeout"))
        timings_fb: dict = {}
        units_fb, _, _, _, warns_fb = asyncio.run(
            extract_and_triage_pdf_pages(
                pdf_bytes=pdf_bytes,
                cfg=cfg,
                ocr_client=ocr,
                budget=DeadlineBudget(50.0, 4.0),
                filename="mixed_14p.pdf",
                timings=timings_fb,
                qwen_client=mock_qwen_err,
                triage_mode="hybrid_llm",
            )
        )
        self.assertFalse(timings_fb["triage_llm_used"])
        self.assertTrue(any("fell back" in w for w in warns_fb))
        self.assertIn(12, [u.page_number for u in units_fb])

        # 4. Env var override + batch_run CLI flag
        with patch.dict(os.environ, {"FIN_PLAN_TRIAGE_MODE": "rule"}):
            self.assertEqual(load_config().pdf.triage_mode, "rule")
        self.assertEqual(batch_run.parse_args(["--triage-mode", "hybrid_llm"]).triage_mode, "hybrid_llm")
        self.assertEqual(batch_run.parse_args(["--triage-mode", "rule"]).triage_mode, "rule")

    def test_multiframe_heic_and_tiff_concurrent_pipeline(self) -> None:
        import io
        from PIL import Image
        from solutions.pipeline import process_document_with_units
        from utils.image_utils import normalize_image_frames, pillow_heif

        # Build 3 distinct frames + 1 exact duplicate frame
        f1 = Image.new("RGB", (1400, 700), (240, 220, 200))
        f2 = Image.new("RGB", (1400, 700), (200, 235, 220))
        f3 = Image.new("RGB", (1400, 700), (210, 215, 245))

        # 1. Multi-page TIFF (always available in Pillow)
        tif_buf = io.BytesIO()
        f1.save(tif_buf, format="TIFF", save_all=True, append_images=[f2, f2, f3])
        tif_frames = normalize_image_frames(tif_buf.getvalue(), max_dimension=1024, filename="scan.tiff", max_frames=8)
        self.assertEqual(len(tif_frames), 3)  # duplicate f2 deduplicated safely
        for jb, orig_sz, res_sz in tif_frames:
            self.assertEqual(orig_sz, (1400, 700))
            self.assertEqual(max(res_sz), 1024)
            self.assertEqual(jb[:2], b"\xff\xd8")

        # 2. Multi-frame HEIC (tested whenever pillow-heif is installed, e.g. in .venv)
        sample_bytes = tif_buf.getvalue()
        sample_name = "scan_3pages.tiff"
        if pillow_heif is not None:
            hf = pillow_heif.from_pillow(f1)
            hf.add_from_pillow(f2)
            hf.add_from_pillow(f3)
            heic_buf = io.BytesIO()
            hf.save(heic_buf, quality=85)
            heic_bytes = heic_buf.getvalue()
            heic_frames = normalize_image_frames(heic_bytes, max_dimension=1024, filename="burst.heic", max_frames=8)
            self.assertEqual(len(heic_frames), 3)
            sample_bytes = heic_bytes
            sample_name = "burst.heic"

        # 3. End-to-end pipeline runs concurrent ocr_batch across all 3 frames & passes all 3 PageUnits to QwenClient
        cfg = load_config()
        fake_ocr_map = {
            "image_1": "DBS Savings Ending Balance S$12,000.00",
            "image_2": "CPF Ordinary Account Balance S$85,000.00",
            "image_3": "NVDA 100 shares Market Value $14,000.00",
        }
        fake_records = [
            ExtractedRecord(record_id=1, document_type="bank_statement", page_number=1, section_or_sheet="Frame 1", entity_or_ticker="DBS", metric_key="ending_balance", value_raw="S$12,000.00", value_numeric=12000.0, currency="SGD"),
            ExtractedRecord(record_id=2, document_type="investment", page_number=3, section_or_sheet="Frame 3", entity_or_ticker="NVDA", metric_key="market_value", value_raw="$14,000.00", value_numeric=14000.0, currency="USD"),
        ]

        mock_ocr_batch = AsyncMock(return_value=fake_ocr_map)
        mock_extract = AsyncMock(return_value=fake_records)

        with patch("solutions.pipeline.PaddleOCRClient.ocr_batch", mock_ocr_batch), \
             patch("solutions.pipeline.QwenClient.extract_chunk", mock_extract):
            res, _, units = asyncio.run(
                process_document_with_units(
                    file_bytes=sample_bytes,
                    filename=sample_name,
                    client_name="Kent",
                    cfg=cfg,
                )
            )

        self.assertEqual(mock_ocr_batch.await_count, 1)
        sent_batch = mock_ocr_batch.await_args.args[0]
        self.assertEqual([uid for uid, _ in sent_batch], ["image_1", "image_2", "image_3"])
        self.assertEqual(res.stats.total_pages_or_sheets, 3)
        self.assertEqual(res.stats.ocr_pages_count, 3)
        self.assertEqual([u.section_or_sheet for u in units], ["Frame 1", "Frame 2", "Frame 3"])
        self.assertEqual(mock_extract.await_count, 1)
        sent_chunk = mock_extract.await_args.kwargs["chunk"]
        self.assertEqual(len(sent_chunk), 3)
        self.assertTrue(mock_extract.await_args.kwargs["use_vision"])

    def test_vision_gate_confidence_and_chart_routing(self) -> None:
        from solutions.vision_gate import (
            evaluate_image_vision_gate,
            find_units_needing_vision_retry,
        )
        from utils.paddle_ocr_server import OCRLine, compute_ocr_quality_metrics

        # 1. Quality metric helper computes avg_score, p10_score, low_conf_ratio, text_area_ratio
        q = compute_ocr_quality_metrics(
            [
                OCRLine(text="DBS Savings", score=0.98, box=[[0, 0], [200, 0], [200, 40], [0, 40]]),
                OCRLine(text="Balance SGD 125,000.00", score=0.94, box=[[0, 50], [300, 50], [300, 90], [0, 90]]),
            ],
            width=1000,
            height=1000,
        )
        self.assertAlmostEqual(q["avg_score"], 0.96, places=3)
        self.assertEqual(q["low_conf_ratio"], 0.0)
        self.assertGreater(q["text_area_ratio"], 0.015)

        # 2. Crisp screenshot passes OCR text fastpath (no VLM visual tokens needed)
        crisp_text = (
            "DBS Treasures Multi-Currency Savings Account #8821 Statement As of 2026-10-31\n"
            "Beginning Balance: SGD 118,400.00 | Total Deposits: SGD 12,500.00\n"
            "Ending Balance: SGD 125,850.50 | Annual Yield: 3.40% | Monthly Interest: SGD 356.20"
        )
        crisp_unit = PageUnit(unit_id="image_1", page_number=1, section_or_sheet="Frame 1", text=crisp_text, image_jpeg_bytes=b"jpg1")
        dec_crisp = evaluate_image_vision_gate(
            crisp_unit,
            {"has_scores": True, "avg_score": 0.96, "low_conf_ratio": 0.0, "text_area_ratio": 0.14, "line_count": 6},
        )
        self.assertFalse(dec_crisp.need_vision)
        self.assertEqual(dec_crisp.reason, "ocr_high_confidence")

        # 3. Blurry / low-confidence photo triggers VLM vision
        dec_blur = evaluate_image_vision_gate(
            crisp_unit,
            {"has_scores": True, "avg_score": 0.78, "low_conf_ratio": 0.30, "text_area_ratio": 0.10, "line_count": 6},
        )
        self.assertTrue(dec_blur.need_vision)
        self.assertIn("low_avg_conf", dec_blur.reason)

        # 4. Suspected visual chart (low text box coverage + % / allocation cues) triggers VLM vision
        chart_unit = PageUnit(
            unit_id="image_2",
            page_number=2,
            section_or_sheet="Frame 2",
            text="Portfolio Asset Allocation Breakdown as of 2026-10-31\nEquities 62.5% | Fixed Income 25.0% | Cash 12.5% | Total USD 850,000",
            image_jpeg_bytes=b"jpg2",
        )
        dec_chart = evaluate_image_vision_gate(
            chart_unit,
            {"has_scores": True, "avg_score": 0.95, "low_conf_ratio": 0.0, "text_area_ratio": 0.009, "line_count": 4},
        )
        self.assertTrue(dec_chart.need_vision)
        self.assertIn("suspected_chart", dec_chart.reason)

        # 5. Gate 3 safety net flags ONLY fastpath frames that returned 0 records or high NUMERIC ungrounded ratio
        u1 = PageUnit(unit_id="image_1", page_number=1, section_or_sheet="Frame 1", text=crisp_text, image_jpeg_bytes=b"jpg1")
        u2 = PageUnit(unit_id="image_2", page_number=2, section_or_sheet="Frame 2", text=crisp_text, image_jpeg_bytes=b"jpg2")
        recs = [
            ExtractedRecord(record_id=1, page_number=1, metric_key="ending_balance", value_raw="SGD 125,850.50", value_numeric=125850.5),
            # Categorical text record marked ungrounded should NOT trigger false VLM retry
            ExtractedRecord(record_id=2, page_number=1, metric_key="account_type", value_raw="Savings", value_numeric=None),
        ]
        flagged = find_units_needing_vision_retry([u1, u2], recs, verification={"ungrounded_record_ids": [2], "checks": []})
        self.assertEqual([u.unit_id for u in flagged], ["image_2"])

        # 6. Gate 3 does NOT retry on structural math mismatch when 100% of numeric values are grounded
        flagged_mismatch_clean = find_units_needing_vision_retry(
            [u1],
            recs,
            verification={"ungrounded_record_ids": [], "checks": [{"name": "holdings_sum", "status": "mismatch"}]},
        )
        self.assertEqual(flagged_mismatch_clean, [])
        # But DOES retry when math mismatch coincides with an ungrounded numeric record
        flagged_mismatch_dirty = find_units_needing_vision_retry(
            [u1],
            recs,
            verification={"ungrounded_record_ids": [1], "checks": [{"name": "holdings_sum", "status": "mismatch"}]},
        )
        self.assertEqual([u.unit_id for u in flagged_mismatch_dirty], ["image_1"])

        # 7. Fast <5ms HSV color-block detector catches mixed "Top Pie Chart + Bottom Dense Table" screenshots
        import io
        from PIL import Image, ImageDraw
        mixed_img = Image.new("RGB", (900, 1100), (255, 255, 255))
        draw = ImageDraw.Draw(mixed_img)
        draw.pieslice([80, 140, 380, 440], 0, 200, fill=(59, 111, 216))
        draw.pieslice([80, 140, 380, 440], 200, 300, fill=(29, 138, 104))
        draw.pieslice([80, 140, 380, 440], 300, 360, fill=(201, 93, 60))
        buf = io.BytesIO()
        mixed_img.save(buf, format="JPEG", quality=85)
        mixed_unit = PageUnit(
            unit_id="image_mixed",
            page_number=1,
            section_or_sheet="Image",
            text=crisp_text + "\n" + crisp_text,
            image_jpeg_bytes=buf.getvalue(),
        )
        dec_mixed = evaluate_image_vision_gate(
            mixed_unit,
            {"has_scores": True, "avg_score": 0.98, "low_conf_ratio": 0.0, "text_area_ratio": 0.15, "line_count": 16},
        )
        self.assertTrue(dec_mixed.need_vision)
        self.assertIn("colorful_chart_region", dec_mixed.reason)

    def test_table_fastpath_header_mapper_and_mixed_fallback(self) -> None:
        from solutions.table_fastpath import (
            build_residual_units_after_fastpath,
            emit_records_from_table_mapping,
            extract_candidate_tables,
        )
        from utils import load_extraction_schema

        schema = load_extraction_schema()

        # Build a 20-row homogeneous holdings table + a bank transaction ledger + a sparse KV card
        holdings_rows = [
            f"STK{i:02d} | Holding {i} Corp | IBKR | {100 + i} | {50 + i}.00 | {10000 + i * 250} | {1500 + i * 30} | 2026-10-31"
            for i in range(1, 21)
        ]
        holdings_block = (
            "[Sheet: Holdings (A1:H21)]\n"
            "Ticker | Asset Name | Account | Shares | Avg Cost (USD) | Market Value (USD) | Unrealized P&L (USD) | As Of\n"
            + "\n".join(holdings_rows)
        )
        ledger_block = (
            "[Table 1 (8x5)]\n"
            "|Date|Description|Withdrawals|Deposits|Balance|\n"
            "|---|---|---|---|---|\n"
            + "\n".join(
                f"|09/{i:02d}|STARBUCKS #{i}|$12.50|-|$5,000.00|" for i in range(1, 8)
            )
        )
        kv_block = (
            "[Table 2 (6x3)]\n"
            "|Metric|Empty|Amount|\n"
            "|---|---|---|\n"
            "|Beginning Balance||$5,247.83|\n"
            "|Total Deposits||$6,850.00|\n"
            "|Total Withdrawals||-$4,923.16|\n"
            "|Ending Balance||$7,174.67|\n"
            "|Interest Earned||$12.40|\n"
            "|Service Fee||$0.00|"
        )
        mixed_section_block = (
            "[Sheet: MultiAsset (A1:F15)]\n"
            "Ticker | Name | Currency | Shares | Market Value | Unrealized P&L\n"
            "Equities |  |  |  |  | \n"
            + "\n".join(f"EQ{i} | Equity {i} | USD | 100 | {5000 + i * 100} | {300 + i * 10}" for i in range(1, 6))
            + "\nFixed Income |  |  |  |  | \n"
            + "\n".join(f"BD{i} | Bond {i} | SGD | 10 | {10000 + i * 500} | {200 + i * 10}" for i in range(1, 6))
        )

        units = [
            PageUnit(unit_id="u_hold", page_number=1, section_or_sheet="Holdings", text=holdings_block),
            PageUnit(unit_id="u_bank", page_number=2, section_or_sheet="BankPage", text=ledger_block + "\n\n" + kv_block),
            PageUnit(unit_id="u_mix", page_number=3, section_or_sheet="MultiAsset", text=mixed_section_block),
        ]

        cands, rejected = extract_candidate_tables(units, min_rows=5)
        # Bank transaction ledger + sparse KV card MUST be rejected deterministically!
        self.assertEqual(len(rejected), 2)
        rej_reasons = {r["reason"] for r in rejected}
        self.assertIn("bank_transaction_ledger", rej_reasons)
        self.assertIn("sparse_key_value_card", rej_reasons)

        # Holdings (1 table) + MultiAsset split into 2 sections (Equities & Fixed Income) = 3 candidate tables!
        self.assertEqual(len(cands), 3)
        self.assertEqual(cands[0].section_or_sheet, "Holdings")
        self.assertEqual(len(cands[0].rows), 20)
        self.assertEqual([c.section_subtitle for c in cands[1:]], ["Equities", "Fixed Income"])

        # Emit all 20 rows x 4 metrics = 80 records deterministically from 1 tiny header map
        mapping_hold = {
            "table_id": cands[0].table_id,
            "use_fastpath": True,
            "document_type": "investment",
            "entity_cols": [0, 1],
            "currency_col": None,
            "default_currency": "USD",
            "date_col": 7,
            "notes_cols": [2],
            "metrics": [
                {"col": 3, "metric_key": "shares", "unit": "shares"},
                {"col": 4, "metric_key": "cost_basis", "unit": ""},
                {"col": 5, "metric_key": "market_value", "unit": ""},
                {"col": 6, "metric_key": "unrealized_pl", "unit": ""},
            ],
        }
        emitted = emit_records_from_table_mapping(
            cands[0],
            mapping_hold,
            client_name="Kent",
            source_file="big_portfolio.xlsx",
            schema=schema,
        )
        self.assertEqual(len(emitted), 80)
        self.assertEqual(emitted[0].entity_or_ticker, "STK01 — Holding 1 Corp")
        self.assertEqual(emitted[0].as_of_date, "2026-10-31")
        self.assertEqual(emitted[0].unit, "shares")
        self.assertEqual(emitted[0].currency, "")
        self.assertEqual(emitted[2].metric_key, "market_value")
        self.assertEqual(emitted[2].currency, "USD")
        self.assertEqual(emitted[2].value_numeric, 10250.0)

        # LLM rejecting a table (`use_fastpath: false`) emits 0 records -> stays in residual units!
        rejected_emit = emit_records_from_table_mapping(
            cands[1],
            {"table_id": cands[1].table_id, "use_fastpath": False},
            client_name="Kent",
            source_file="big_portfolio.xlsx",
            schema=schema,
        )
        self.assertEqual(rejected_emit, [])

        # Strip ONLY accepted table (u_hold); BankPage + MultiAsset stay 100% intact for full LLM
        residuals = build_residual_units_after_fastpath(units, [cands[0]])
        self.assertEqual([u.unit_id for u in residuals], ["u_bank", "u_mix"])

        # Strict schema key validation: hallucinated metric_key outside active YAML schema is rejected
        bad_key_emit = emit_records_from_table_mapping(
            cands[0],
            {
                "table_id": cands[0].table_id,
                "use_fastpath": True,
                "document_type": "investment",
                "entity_cols": [0],
                "metrics": [{"col": 5, "metric_key": "hallucinated_nonexistent_metric"}],
            },
            client_name="Kent",
            source_file="big_portfolio.xlsx",
            schema=schema,
        )
        self.assertEqual(bad_key_emit, [])

        # All-or-Nothing atomic parent-block rollback: MultiAsset split into cands[1] (Equities) + cands[2] (Fixed Income).
        # If cands[1] emits records but cands[2] is rejected, BOTH roll back so u_mix stays 100% intact for full LLM!
        from solutions.table_fastpath import commit_atomic_table_fastpath
        eq_emit = emit_records_from_table_mapping(
            cands[1],
            {
                "table_id": cands[1].table_id,
                "use_fastpath": True,
                "document_type": "investment",
                "entity_cols": [0],
                "currency_col": 2,
                "metrics": [{"col": 4, "metric_key": "market_value"}],
            },
            client_name="Kent",
            source_file="big_portfolio.xlsx",
            schema=schema,
        )
        self.assertEqual(len(eq_emit), 5)
        acc, comm_recs, rej_tags = commit_atomic_table_fastpath(
            cands,
            {cands[0].table_id: emitted, cands[1].table_id: eq_emit, cands[2].table_id: []},
        )
        self.assertEqual([t.table_id for t in acc], [cands[0].table_id])
        self.assertEqual(len(comm_recs), 80)
        self.assertTrue(any("atomic_rollback" in tag for tag in rej_tags))
        residuals_atomic = build_residual_units_after_fastpath(units, acc)
        self.assertEqual([u.unit_id for u in residuals_atomic], ["u_bank", "u_mix"])

    def test_pdf_cross_page_table_header_carry_forward(self) -> None:
        from solutions.page_triage import (
            build_cross_chunk_pdf_context,
            carry_forward_cross_page_table_headers,
        )

        # Page 1: real header + 2 equity rows
        p1 = PageUnit(
            unit_id="page_1",
            page_number=1,
            section_or_sheet="Page 1",
            text=(
                "Equity Holdings Summary (USD)\n\n"
                "[Table 1 (3x4)]\n"
                "|Ticker|Shares|Cost Basis|Market Value|\n"
                "|---|---|---|---|\n"
                "|AAPL|600|$108,000.00|$139,500.00|\n"
                "|NVDA|420|$38,850.00|$59,556.00|"
            ),
        )
        # Page 2: headless continuation where PyMuPDF promoted MSFT row above |---|
        p2 = PageUnit(
            unit_id="page_2",
            page_number=2,
            section_or_sheet="Page 2",
            text=(
                "[Table 1 (2x4)]\n"
                "|MSFT|160|$60,800.00|$71,720.00|\n"
                "|---|---|---|---|\n"
                "|VOO|350|$161,735.00|$190,890.00|"
            ),
        )
        # Page 3: chained 3rd page continuation (also headless)
        p3 = PageUnit(
            unit_id="page_3",
            page_number=3,
            section_or_sheet="Page 3",
            text=(
                "[Table 1 (2x4)]\n"
                "|QQQ|210|$87,150.00|$107,520.00|\n"
                "|---|---|---|---|\n"
                "|TSM|900|$126,000.00|$178,200.00|"
            ),
        )
        # Page 4: already repeats the header -> must NOT be double-prefixed
        p4 = PageUnit(
            unit_id="page_4",
            page_number=4,
            section_or_sheet="Page 4",
            text=(
                "[Table 1 (2x4)]\n"
                "|Ticker|Shares|Cost Basis|Market Value|\n"
                "|---|---|---|---|\n"
                "|BRK.B|400|$144,000.00|$185,000.00|"
            ),
        )
        # Page 5: unrelated 2-col summary table -> must NOT inherit 4-col header
        p5 = PageUnit(
            unit_id="page_5",
            page_number=5,
            section_or_sheet="Page 5",
            text=(
                "[Table 1 (2x2)]\n"
                "|Cash Sweep|$84,320.00|\n"
                "|---|---|\n"
                "|Total|$1,248,920.00|"
            ),
        )

        repaired = carry_forward_cross_page_table_headers([p1, p2, p3, p4, p5])
        self.assertEqual(repaired, 2)

        # Page 2 gets Page 1's header AND rescues MSFT below |---|
        p2_lines = p2.text.splitlines()
        self.assertIn("continued from Page 1", p2_lines[0])
        self.assertEqual(p2_lines[1], "|Ticker|Shares|Cost Basis|Market Value|")
        self.assertEqual(p2_lines[3], "|MSFT|160|$60,800.00|$71,720.00|")
        self.assertIn("header_carry_from_p1", p2.matched_signals)

        # Page 3 chain-inherits header from repaired Page 2 AND rescues QQQ
        p3_lines = p3.text.splitlines()
        self.assertIn("continued from Page 2", p3_lines[0])
        self.assertEqual(p3_lines[1], "|Ticker|Shares|Cost Basis|Market Value|")
        self.assertEqual(p3_lines[3], "|QQQ|210|$87,150.00|$107,520.00|")

        # Page 4 (already had header) & Page 5 (different col count) remain untouched
        self.assertEqual(p4.text.count("|Ticker|Shares|Cost Basis|Market Value|"), 1)
        self.assertNotIn("Ticker", p5.text)

        # Cross-chunk context bridge carries header + currency + section heading in 1 line
        ctx = build_cross_chunk_pdf_context(p1, p2)
        self.assertIn("Page 1", ctx)
        self.assertIn("Ticker | Shares | Cost Basis | Market Value", ctx)
        self.assertIn("USD", ctx)
        self.assertEqual(build_cross_chunk_pdf_context(p1, p3), "")  # non-adjacent pages -> empty

    def test_reverse_proxy_subpath_ui_and_assets(self) -> None:
        from fastapi.testclient import TestClient
        import app as api_app

        client = TestClient(api_app.app)

        # 1. Direct root `/` serves HTML directly (no root-absolute `/ui` redirect) with relative asset URLs
        r_root = client.get("/", follow_redirects=False)
        self.assertEqual(r_root.status_code, 200)
        self.assertIn('href="ui/assets/css/app.css"', r_root.text)
        self.assertIn('src="ui/assets/js/app.js"', r_root.text)
        self.assertNotIn('href="/ui/assets/', r_root.text)

        # 2. `/ui` serves same proxy-safe relative assets
        r_ui = client.get("/ui")
        self.assertEqual(r_ui.status_code, 200)
        self.assertIn('href="ui/assets/css/app.css"', r_ui.text)
        self.assertIn('src="ui/assets/js/app.js"', r_ui.text)

        # 3. Trailing slash `/ui/` normalizes via relative redirect `../ui` (preserves proxy prefix)
        r_slash = client.get("/ui/", follow_redirects=False)
        self.assertIn(r_slash.status_code, (302, 307))
        self.assertEqual(r_slash.headers.get("location"), "../ui")

        # 4. Behind a reverse proxy forwarding X-Forwarded-Prefix, injects app-base meta & prefixed assets
        r_proxied = client.get("/", headers={"X-Forwarded-Prefix": "/user/kent/proxy/8000"})
        self.assertEqual(r_proxied.status_code, 200)
        self.assertIn('<meta name="app-base" content="/user/kent/proxy/8000" />', r_proxied.text)
        self.assertIn('href="/user/kent/proxy/8000/ui/assets/css/app.css"', r_proxied.text)
        self.assertIn('src="/user/kent/proxy/8000/ui/assets/js/app.js"', r_proxied.text)

        # 5. JS bundle routes all API/download/preview URLs through apiUrl()
        js_text = client.get("/ui/assets/js/app.js").text
        self.assertIn("function apiUrl(", js_text)
        self.assertIn("fetch(apiUrl(url)", js_text)
        self.assertNotIn("window.location.href = `/api/", js_text)

    def test_batch_collect_files_recursive_multilayer_and_glob(self) -> None:
        from batch_run import _build_csv_stem_map, collect_files

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "multi_dataset"
            (root / "client_a" / "2026").mkdir(parents=True)
            (root / "client_b" / "2026").mkdir(parents=True)
            (root / ".hidden").mkdir(parents=True)
            (root / "__MACOSX").mkdir(parents=True)

            f_top = root / "top_wealth.xlsx"
            f_a = root / "client_a" / "2026" / "statement.pdf"
            f_b = root / "client_b" / "2026" / "statement.pdf"
            f_hid = root / ".hidden" / "secret.pdf"
            f_mac = root / "__MACOSX" / "ghost.pdf"
            f_lock = root / "client_a" / "~$temp_lock.xlsx"

            for f in (f_top, f_a, f_b, f_hid, f_mac, f_lock):
                f.write_bytes(b"dummy")

            # 1. Default recursive scan finds all 3 valid nested files and ignores hidden/temp files
            found = collect_files(root)
            self.assertEqual({p.resolve() for p in found}, {f_top.resolve(), f_a.resolve(), f_b.resolve()})

            # 2. Non-recursive scan finds only top-level file
            found_flat = collect_files(root, recursive=False)
            self.assertEqual([p.resolve() for p in found_flat], [f_top.resolve()])

            # 3. Filename pattern works recursively across all layers
            found_pdfs = collect_files(root, pattern="*.pdf")
            self.assertEqual({p.resolve() for p in found_pdfs}, {f_a.resolve(), f_b.resolve()})

            # 4. Glob pattern directly inside --input-dir works (including **)
            found_glob = collect_files(Path(f"{root}/client_*/**/*.pdf"))
            self.assertEqual({p.resolve() for p in found_glob}, {f_a.resolve(), f_b.resolve()})

            # 5. Multi-layer colliding stems disambiguate cleanly via ancestor folders
            stems = _build_csv_stem_map([f_top, f_a, f_b])
            self.assertEqual(stems[f_top], "top_wealth")
            self.assertEqual(stems[f_a], "client_a__2026__statement")
            self.assertEqual(stems[f_b], "client_b__2026__statement")

    def test_cml_server_bind_and_deploy_script(self) -> None:
        import app as api_app
        import cml_deploy

        # 1. CML_HOSTED=1 without CDSW_APP_PORT must fail visibly
        with patch.dict(os.environ, {"CML_HOSTED": "1"}, clear=False):
            os.environ.pop("CDSW_APP_PORT", None)
            with self.assertRaises(SystemExit):
                api_app.resolve_server_bind()

        # 2. CML_HOSTED=1 with valid CDSW_APP_PORT binds 127.0.0.1:<CDSW_APP_PORT>
        with patch.dict(os.environ, {"CML_HOSTED": "1", "CDSW_APP_PORT": "8105"}, clear=False):
            os.environ.pop("API_HOST", None)
            host, port, _ = api_app.resolve_server_bind()
            self.assertEqual(host, "127.0.0.1")
            self.assertEqual(port, 8105)

        # 3. Invalid port fails visibly
        with patch.dict(os.environ, {"CML_HOSTED": "1", "CDSW_APP_PORT": "99999"}, clear=False):
            with self.assertRaises(SystemExit):
                api_app.resolve_server_bind()

        # 4. Local mode honors PORT fallback
        with patch.dict(os.environ, {"CML_HOSTED": "0", "PORT": "8765"}, clear=False):
            os.environ.pop("CDSW_APP_PORT", None)
            os.environ.pop("API_PORT", None)
            _, port, _ = api_app.resolve_server_bind()
            self.assertEqual(port, 8765)

        # 5. cml_deploy.project_script() defaults to proxy.py (supervised wrapper -> proxy.sh -> server.py)
        proj_root = str(Path(__file__).resolve().parent.parent)
        with patch.dict(os.environ, {"CML_PROJECT_ROOT": proj_root}, clear=False):
            os.environ.pop("CML_APP_SCRIPT", None)
            self.assertEqual(cml_deploy.project_script(), "proxy.py")

        # 6. proxy.py resolves proxy.sh cleanly and fails visibly when CDSW_APP_PORT is missing
        import proxy as cml_proxy
        self.assertEqual(cml_proxy.resolve_proxy_sh().name, "proxy.sh")
        with patch.dict(os.environ, {"CML_HOSTED": "1"}, clear=False):
            os.environ.pop("CDSW_APP_PORT", None)
            with self.assertRaises(SystemExit):
                cml_proxy.main()

    def test_very_large_pdf_over_50_pages_selects_up_to_16_pages(self) -> None:
        import fitz

        def _make_dense_pdf(num_pages: int) -> bytes:
            doc = fitz.open()
            section_headers = [
                "Equity Portfolio Holdings | Market Value | Cost Basis | Unrealized Gain",
                "Fixed Income Bond Schedule | Coupon Rate | Maturity Date | Principal Value",
                "Bank Deposit Account Summary | Beginning Balance | Ending Balance | Interest Earned",
                "Insurance Policy Schedule | Sum Assured | Cash Surrender Value | Annual Premium",
                "Real Estate Property & Mortgage | Market Value | Outstanding Loan | Rental Income",
            ]
            for i in range(1, num_pages + 1):
                page = doc.new_page()
                hdr = section_headers[i % len(section_headers)]
                lines = [
                    f"Financial Report Section {i} - {hdr}",
                    f"Account Ref #{10000 + i}  Currency: USD  Valuation Date: 2026-06-30",
                ]
                for row in range(1, 14):
                    lines.append(
                        f"Item-{i}-{row:02d}  Qty {row * 10}  Price ${100 + row * 5:.2f}  "
                        f"Cost ${(row * 10) * (95 + row * 5):,.2f}  Value ${(row * 10) * (100 + row * 5):,.2f}"
                    )
                lines.append(f"Section Total Net Worth: ${250000 + i * 1500:,.2f}  Cash Balance: $12,500.00")
                page.insert_text((40, 45), "\n".join(lines), fontsize=9)
            raw = doc.tobytes()
            doc.close()
            return raw

        cfg = load_config()
        self.assertEqual(int(cfg.pdf.very_large_pdf_page_threshold), 50)
        self.assertEqual(int(cfg.pdf.very_large_max_selected_pages), 16)

        # 1. 20-page dense PDF (<= 50 pages) remains capped at dense_max_selected_pages (12)
        pdf_20 = _make_dense_pdf(20)
        sel_20, total_20, is_large_20, _, _ = asyncio.run(
            extract_and_triage_pdf_pages(
                pdf_bytes=pdf_20,
                filename="medium_20p.pdf",
                cfg=cfg,
                ocr_client=None,
                budget=DeadlineBudget(180.0, 20.0),
                triage_mode="rule",
            )
        )
        self.assertEqual(total_20, 20)
        self.assertTrue(is_large_20)
        self.assertEqual(len(sel_20), 12)

        # 2. 55-page dense PDF (> 50 pages) expands selection ceiling up to 16 pages in rule mode
        pdf_55 = _make_dense_pdf(55)
        sel_55_rule, total_55, is_large_55, _, _ = asyncio.run(
            extract_and_triage_pdf_pages(
                pdf_bytes=pdf_55,
                filename="huge_55p.pdf",
                cfg=cfg,
                ocr_client=None,
                budget=DeadlineBudget(180.0, 20.0),
                triage_mode="rule",
            )
        )
        self.assertEqual(total_55, 55)
        self.assertTrue(is_large_55)
        self.assertEqual(len(sel_55_rule), 16)

        # 3. 55-page PDF in hybrid_llm mode passes max_pages=16 to router and honors all 16 returned pages
        captured = {}
        mock_qwen = MagicMock()

        async def _fake_select_triage_pages(**kwargs):
            captured.update(kwargs)
            return sorted(kwargs["valid_pages"])[: kwargs["max_pages"]]

        mock_qwen.select_triage_pages = AsyncMock(side_effect=_fake_select_triage_pages)
        sel_55_llm, _, _, _, _ = asyncio.run(
            extract_and_triage_pdf_pages(
                pdf_bytes=pdf_55,
                filename="huge_55p.pdf",
                cfg=cfg,
                ocr_client=None,
                budget=DeadlineBudget(180.0, 20.0),
                qwen_client=mock_qwen,
                triage_mode="hybrid_llm",
            )
        )
        self.assertEqual(captured.get("max_pages"), 16)
        self.assertEqual(len(sel_55_llm), 16)

    def test_ui_zoom_mode_and_lightbox_assets(self) -> None:
        import inspect

        client = TestClient(api_app.app)
        html_text = client.get("/ui").text
        css_text = client.get("/ui/assets/css/app.css").text
        js_text = client.get("/ui/assets/js/app.js").text

        self.assertIn(".zoom-group", css_text)
        self.assertIn(".preview-body.is-zoomed", css_text)
        self.assertIn(".preview-img-wrap.is-zoomed", css_text)
        self.assertIn(".lightbox-backdrop", css_text)
        self.assertIn(".queue-search-box", css_text)
        self.assertIn(".queue-search-input", css_text)

        self.assertIn('id="fileSearchInput"', html_text)
        self.assertIn('id="fileSearchClearBtn"', html_text)

        self.assertIn("ZOOM_LEVELS", js_text)
        self.assertIn("function renderZoomableImage(", js_text)
        self.assertIn("function attachPanAndWheel(", js_text)
        self.assertIn("function openLightbox(", js_text)
        self.assertNotIn("cycleZoom", js_text)

        # Left-panel per-run file search & scatter chart max-page alignment
        self.assertIn("fileSearch", js_text)
        self.assertIn("const maxPageOf = (r) =>", js_text)
        self.assertIn("Pages: <b>${maxPageOf(r)}</b>", js_text)
        self.assertIn("<td>${r.selected_pages}/${r.total_pages}</td>", js_text)

        # Output report table search & numerical column sorting
        self.assertIn('id="reportTableSearchInput"', html_text)
        self.assertIn('data-sort-key="total_latency_sec"', html_text)
        self.assertIn('data-sort-key="total_pages"', html_text)
        self.assertIn('data-sort-key="file_size_mb"', html_text)
        self.assertIn("function reportNumericVal(", js_text)
        self.assertIn("function updateReportSortHeaders(", js_text)
        self.assertIn(".rep-table th.sortable-th", css_text)

        # Unified 60s SLA across config, models, /api/meta, and scatter chart
        cfg = load_config()
        self.assertEqual(float(cfg.server.sla_timeout_sec), 60.0)
        self.assertEqual(float(DeadlineBudget().hard_limit_sec), 60.0)
        self.assertEqual(float(ProcessingStats(file_kind="pdf", total_pages_or_sheets=1).sla_timeout_sec), 60.0)
        meta_resp = client.get("/api/meta").json()
        self.assertEqual(float(meta_resp["sla_timeout_sec"]), 60.0)
        self.assertIn("60s SLA target", html_text)
        self.assertIn("state.meta?.sla_timeout_sec || 60", js_text)

        # Higher-DPI preview defaults for sharp zoomed-in inspection
        sig_pdf = inspect.signature(render_pdf_page_png)
        sig_img = inspect.signature(render_image_preview_jpeg)
        self.assertGreaterEqual(sig_pdf.parameters["max_dim"].default, 1800)
        self.assertGreaterEqual(sig_img.parameters["max_dim"].default, 1800)


if __name__ == "__main__":
    unittest.main()
