"""Tests for deterministic financial verification, persistent run store, and Review & Labeling UI API."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app as api_app
from solutions.models import ExtractedRecord, ExtractionResult, PageUnit, ProcessingStats
from solutions.run_store import (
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
from solutions.verifier import verify_extraction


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


if __name__ == "__main__":
    unittest.main()
