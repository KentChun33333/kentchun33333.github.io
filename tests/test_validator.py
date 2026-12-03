"""Unit tests for the model performance validation package (`validator/`)."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import pandas as pd

from validator import (
    LLMJudgeDecision,
    canonicalize_doc_type_and_key,
    evaluate_run,
    format_summary,
    normalize_date,
    normalize_file_name,
    normalize_metric_key,
    normalize_value,
    parse_llm_judge_response,
    parse_numeric,
    split_file_and_sheet,
    value_in_notes,
    values_match,
)


class TestValidator(unittest.TestCase):
    def test_normalization_and_value_matching(self) -> None:
        # Numeric & currency normalization
        self.assertEqual(parse_numeric("$7,174.67"), (7174.67, False))
        self.assertEqual(parse_numeric("SGD 45,689.00"), (45689.0, False))
        self.assertEqual(parse_numeric("($1,250.50)"), (-1250.5, False))
        self.assertEqual(parse_numeric("2.50%"), (2.5, True))
        self.assertEqual(normalize_value("$7,174.00"), "7174")
        self.assertEqual(normalize_value("2.50%"), "2.5%")

        self.assertTrue(values_match("$7,174.67", "7174.67"))
        self.assertTrue(values_match("SGD 45,689.00", "45689"))
        self.assertTrue(values_match("2.5%", "2.50%"))
        self.assertTrue(values_match("2.5%", "0.025"))
        self.assertTrue(values_match("($500.00)", "-500"))
        self.assertFalse(values_match("$7,174.67", "$5,247.83"))
        self.assertFalse(values_match("", "$7,174.67"))

        # Text whitespace, case-folding (small/capital letters), and fullwidth Unicode NFKC
        self.assertTrue(values_match("  Builder’s   Bank ", "builder's bank"))
        self.assertTrue(values_match("EVERYDAY GLOBAL ACCOUNT", "everyday global account"))
        self.assertTrue(values_match("ＡＩＡ", "aia"))
        self.assertEqual(normalize_value("DBS Bank"), "dbs bank")
        self.assertFalse(values_match("HSBC Bank", "HSBC"))
        self.assertTrue(values_match("HSBC Bank", "HSBC Bank Ltd", fuzzy_threshold=0.75))

        # Date alignment
        self.assertEqual(normalize_date("31-Dec-36"), "2036-12-31")
        self.assertEqual(normalize_date("15 Jan 2040"), "2040-01-15")
        self.assertTrue(values_match("2036-12-31", "31-Dec-36"))

        # File & key normalization
        self.assertEqual(normalize_file_name("dataset/sub/Bank.PDF"), "bank.pdf")
        self.assertEqual(normalize_metric_key("Cash-Balance "), "cash_balance")

    def test_evaluate_run_metrics_outputs_and_extra_preds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_dir = root / "outputs" / "run_test"
            run_dir.mkdir(parents=True)

            preds = pd.DataFrame(
                [
                    {
                        "record_id": "1",
                        "client_name": "Client",
                        "source_file": "bank.pdf",
                        "document_type": "cash_on_hand",
                        "section_or_sheet": "Summary",
                        "page_number": "1",
                        "entity_or_ticker": "Everyday Account",
                        "metric_key": "cash_balance",
                        "value_raw": "$7,174.67",
                        "value_numeric": "7174.67",
                        "currency": "SGD",
                        "unit": "",
                        "as_of_date": "2026-10-31",
                        "confidence": "0.96",
                        "notes": "Ending Balance",
                    },
                    {
                        "record_id": "2",
                        "client_name": "Client",
                        "source_file": "bank.pdf",
                        "document_type": "cash_on_hand",
                        "section_or_sheet": "Summary",
                        "page_number": "1",
                        "entity_or_ticker": "Everyday Account",
                        "metric_key": "cash_balance",
                        "value_raw": "$5,247.83",
                        "value_numeric": "5247.83",
                        "currency": "SGD",
                        "unit": "",
                        "as_of_date": "2026-10-01",
                        "confidence": "0.95",
                        "notes": "Beginning Balance",
                    },
                    {
                        "record_id": "3",
                        "client_name": "Client",
                        "source_file": "bank.pdf",
                        "document_type": "cash_on_hand",
                        "section_or_sheet": "Summary",
                        "page_number": "1",
                        "entity_or_ticker": "Everyday Account",
                        "metric_key": "bank_or_organisation",
                        "value_raw": "DBS Bank",
                        "value_numeric": "",
                        "currency": "",
                        "unit": "",
                        "as_of_date": "",
                        "confidence": "0.92",
                        "notes": "",
                    },
                    {
                        "record_id": "4",
                        "client_name": "Client",
                        "source_file": "policy.pdf",
                        "document_type": "insurance",
                        "section_or_sheet": "Schedule",
                        "page_number": "2",
                        "entity_or_ticker": "Smart Wealth",
                        "metric_key": "sum_assured",
                        "value_raw": "$90,000.00",
                        "value_numeric": "90000.0",
                        "currency": "SGD",
                        "unit": "",
                        "as_of_date": "",
                        "confidence": "0.90",
                        "notes": "Wrong figure extracted",
                    },
                    {
                        "record_id": "5",
                        "client_name": "Client",
                        "source_file": "policy.pdf",
                        "document_type": "insurance",
                        "section_or_sheet": "Schedule",
                        "page_number": "2",
                        "entity_or_ticker": "Smart Wealth",
                        "metric_key": "maturity_date",
                        "value_raw": "2036-12-31",
                        "value_numeric": "",
                        "currency": "",
                        "unit": "",
                        "as_of_date": "",
                        "confidence": "0.91",
                        "notes": "Unlabeled extra pred",
                    },
                ]
            )
            preds.to_csv(run_dir / "combined_financial_plan.csv", index=False)

            labels = pd.DataFrame(
                [
                    # 1. Exact numeric match on one of two cash_balance rows (other becomes extra_pred)
                    {"file_name": "bank.pdf", "metric_key": "cash_balance", "ground_truth_value": "7174.67"},
                    # 2. Exact case-folded text match
                    {"file_name": "bank.pdf", "metric_key": "bank_or_organisation", "ground_truth_value": "dbs bank"},
                    # 3. Matched key, wrong value
                    {"file_name": "policy.pdf", "metric_key": "sum_assured", "ground_truth_value": "$100,000.00"},
                    # 4. Missed key (no prediction for indicative_surrender_value)
                    {"file_name": "policy.pdf", "metric_key": "indicative_surrender_value", "ground_truth_value": "$25,000.00"},
                ]
            )
            label_path = root / "outputs" / "demo-label.csv"
            labels.to_csv(label_path, index=False)

            res = evaluate_run(run_folder=run_dir, label_file=label_path)

            # All 3 required files exist under <run-folder>/performance/
            self.assertEqual(res.output_dir, run_dir / "performance")
            self.assertTrue(res.merge_pred_path.is_file())
            self.assertTrue(res.performance_path.is_file())
            self.assertTrue(res.extra_pred_path.is_file())

            # 1. merge_pred.csv: exact 1:1 with label rows, spec lead columns present
            mp = pd.read_csv(res.merge_pred_path, keep_default_na=False)
            self.assertEqual(len(mp), 4)
            self.assertEqual(
                list(mp.columns[:7]),
                [
                    "file_name",
                    "metric_key",
                    "predicted_value",
                    "ground_truth_value",
                    "is_match",
                    "document_type",
                    "notes",
                ],
            )
            # Check row outcomes & normalized lowercase columns
            self.assertTrue(mp.loc[mp["metric_key"] == "cash_balance", "is_match"].iloc[0])
            self.assertTrue(mp.loc[mp["metric_key"] == "bank_or_organisation", "is_match"].iloc[0])
            self.assertEqual(mp.loc[mp["metric_key"] == "bank_or_organisation", "predicted_value_normalized"].iloc[0], "dbs bank")
            self.assertEqual(mp.loc[mp["metric_key"] == "bank_or_organisation", "ground_truth_value_normalized"].iloc[0], "dbs bank")
            self.assertFalse(mp.loc[mp["metric_key"] == "sum_assured", "is_match"].iloc[0])
            self.assertEqual(mp.loc[mp["metric_key"] == "sum_assured", "predicted_value"].iloc[0], "$90,000.00")
            self.assertFalse(mp.loc[mp["metric_key"] == "indicative_surrender_value", "is_match"].iloc[0])
            self.assertEqual(mp.loc[mp["metric_key"] == "indicative_surrender_value", "predicted_value"].iloc[0], "")

            # 2. performance.csv: exact columns + OVERALL row math
            perf = pd.read_csv(res.performance_path)
            self.assertEqual(
                list(perf.columns),
                [
                    "metric_key",
                    "total_labels",
                    "matched",
                    "correct",
                    "missed",
                    "wrong_value",
                    "precision",
                    "recall",
                    "accuracy",
                ],
            )
            overall = perf.iloc[-1]
            self.assertEqual(overall["metric_key"], "OVERALL")
            self.assertEqual(int(overall["total_labels"]), 4)
            self.assertEqual(int(overall["matched"]), 3)
            self.assertEqual(int(overall["correct"]), 2)
            self.assertEqual(int(overall["wrong_value"]), 1)
            self.assertEqual(int(overall["missed"]), 1)
            self.assertAlmostEqual(float(overall["precision"]), round(2 / 3, 4), places=4)
            self.assertAlmostEqual(float(overall["recall"]), 0.5, places=4)
            self.assertAlmostEqual(float(overall["accuracy"]), 0.5, places=4)

            # 3. extra_pred.csv: original columns preserved, contains both unpaired predictions
            extra = pd.read_csv(res.extra_pred_path, dtype=str, keep_default_na=False)
            self.assertEqual(list(extra.columns), list(preds.columns))
            self.assertEqual(set(extra["record_id"]), {"2", "5"})

            # 4. Summary prints cleanly
            summary = format_summary(res)
            self.assertIn("OVERALL Precision", summary)
            self.assertIn("Extra predictions : 2", summary)

    def test_cli_direct_script_and_precision_flag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_dir = root / "run_cli"
            run_dir.mkdir()
            pd.DataFrame(
                [
                    {"source_file": "a.pdf", "metric_key": "cash_balance", "value_raw": "$100", "document_type": "cash_on_hand", "notes": ""},
                ]
            ).to_csv(run_dir / "combined_financial_plan.csv", index=False)
            label_path = root / "labels.csv"
            pd.DataFrame(
                [
                    {"source_file": "a.pdf", "metric_key": "cash_balance", "value_raw": "100.00"},
                    {"source_file": "a.pdf", "metric_key": "sum_assured", "value_raw": "50000"},
                ]
            ).to_csv(label_path, index=False)

            proc = subprocess.run(
                [
                    sys.executable,
                    "validator/evaluate.py",
                    "--run-folder",
                    str(run_dir),
                    "--label-file",
                    str(label_path),
                    "--precision-includes-missed",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("OVERALL Precision : 0.5000", proc.stdout)
            perf = pd.read_csv(run_dir / "performance" / "performance.csv")
            overall = perf.loc[perf["metric_key"] == "OVERALL"].iloc[0]
            self.assertAlmostEqual(float(overall["precision"]), 0.5, places=4)
            self.assertAlmostEqual(float(overall["recall"]), 0.5, places=4)

    def test_label_sample_key_aliases_sheet_split_and_field_projection(self) -> None:
        # Sheet-suffix split (underscore OR space) & space/underscore unification
        self.assertEqual(
            split_file_and_sheet("Panny_Tan_Financial_Portfolio Copy.xlsx_assets"),
            ("panny tan financial portfolio copy.xlsx", "assets"),
        )
        self.assertEqual(
            split_file_and_sheet("Daniel Tan Financial Portfolio.xlsx assets"),
            split_file_and_sheet("Daniel_Tan_Financial_Portfolio.xlsx_assets"),
        )
        dt, mk, reason = canonicalize_doc_type_and_key("Property", "Monthly instalment amount (Cash)")
        self.assertEqual((dt, mk), ("liabilities", "monthly_instalment_cash"))
        self.assertIn("doc_type", reason)

        dt2, mk2, _ = canonicalize_doc_type_and_key("Properties", "Floor area (sqft)")
        self.assertEqual((dt2, mk2), ("properties", "floor_area"))

        dt3, mk3, _ = canonicalize_doc_type_and_key("Rental Income", "Amount/month")
        self.assertEqual((dt3, mk3), ("income", "rental_income_monthly"))

        self.assertTrue(value_in_notes("No", "Single | Recurring: No", canonical_key="is_recurring_investment"))
        self.assertTrue(value_in_notes("DBS", "DBS | Property | 2.50%", canonical_key="bank_or_organisation"))
        self.assertTrue(values_match("DBS eMulti-Currency Autosave Account", "DBS eMulti-Currency Autosave Acc..."))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_dir = root / "run_ylp"
            run_dir.mkdir()

            pd.DataFrame(
                [
                    {
                        "record_id": "1",
                        "source_file": "Portfolio.xlsx",
                        "document_type": "investments",
                        "section_or_sheet": "Assets",
                        "entity_or_ticker": "FSSA Dividend Income Fund",
                        "metric_key": "indicative_market_value",
                        "value_raw": "$200,000.00",
                        "currency": "SGD",
                        "notes": "DBS | Recurring: No",
                    },
                    {
                        "record_id": "2",
                        "source_file": "Portfolio.xlsx",
                        "document_type": "liabilities",
                        "section_or_sheet": "Liabilities",
                        "entity_or_ticker": "Housing loan",
                        "metric_key": "monthly_instalment_cash",
                        "value_raw": "$3,458.00",
                        "currency": "SGD",
                        "notes": "DBS | Property | 2.50%",
                    },
                ]
            ).to_csv(run_dir / "combined_financial_plan.csv", index=False)

            label_path = root / "label-sample.csv"
            pd.DataFrame(
                [
                    # Blank row should be skipped by default
                    {"source_file": "Portfolio.xlsx_assets", "document_type": "Investments", "metric_key": "Ownership type", "metric_value": ""},
                    # Projected from pred.currency
                    {"source_file": "Portfolio.xlsx_assets", "document_type": "Investments", "metric_key": "Currency", "metric_value": "SGD"},
                    # Projected from pred.entity_or_ticker (with truncation)
                    {"source_file": "Portfolio.xlsx_assets", "document_type": "Investments", "metric_key": "Investment name", "metric_value": "FSSA Dividend Income..."},
                    # Projected from pred.notes
                    {"source_file": "Portfolio.xlsx_assets", "document_type": "Investments", "metric_key": "Is this a recurring investment", "metric_value": "No"},
                    # Composite key + sheet split + singular Property -> liabilities
                    {"source_file": "Portfolio.xlsx_liabilities", "document_type": "Property", "metric_key": "Monthly instalment amount (Cash)", "metric_value": "3458"},
                ]
            ).to_csv(label_path, index=False)

            res = evaluate_run(run_dir, label_path)
            self.assertEqual(res.skipped_blank_labels, 1)
            overall = res.performance.loc[res.performance["metric_key"] == "OVERALL"].iloc[0]
            self.assertEqual(int(overall["total_labels"]), 4)
            self.assertEqual(int(overall["correct"]), 4)
            self.assertAlmostEqual(float(overall["recall"]), 1.0, places=4)

            # Original prediction notes must be preserved with appended [Mapping: ...]
            cur_note = res.merge_pred.loc[res.merge_pred["metric_key"] == "currency", "notes"].iloc[0]
            self.assertIn("DBS | Recurring: No", cur_note)
            self.assertIn("[Mapping:", cur_note)
            self.assertIn("pred.currency", cur_note)

    def test_unaligned_moomoo_multiset_and_file_by_file_llm_judge(self) -> None:
        # Validate JSON parser resilience
        parsed = parse_llm_judge_response(
            '```json\n{"m":[{"l":1,"p":0,"s":"correct","v":"Unit Trusts","n":"OCR typo Jnit Trusts -> Unit Trusts"},{"l":99,"p":0,"s":"correct","n":"invalid label id"}]}\n```',
            valid_label_ids={1, 2},
            valid_pred_ids={0, 1},
        )
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].label_index, 1)
        self.assertEqual(parsed[0].status, "correct")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_dir = root / "run_moomoo"
            run_dir.mkdir()

            pd.DataFrame(
                [
                    {"record_id": "1", "source_file": "15. MooMoo.webp", "document_type": "investments", "section_or_sheet": "Page 1", "entity_or_ticker": "Bloom Energy", "metric_key": "indicative_market_value", "value_raw": "13523.50", "currency": "USD", "notes": "Equities"},
                    {"record_id": "2", "source_file": "15. MooMoo.webp", "document_type": "investments", "section_or_sheet": "Page 1", "entity_or_ticker": "CapitaLand Ascendas REIT", "metric_key": "indicative_market_value", "value_raw": "1816.25", "currency": "USD", "notes": "Equities"},
                    {"record_id": "3", "source_file": "15. MooMoo.webp", "document_type": "investments", "section_or_sheet": "Page 1", "entity_or_ticker": "Bloom Energy", "metric_key": "investment_product", "value_raw": "Equities", "currency": "USD", "notes": "US Stocks"},
                    {"record_id": "4", "source_file": "15. MooMoo.webp", "document_type": "investments", "section_or_sheet": "Page 1", "entity_or_ticker": "CapitaLand Ascendas REIT", "metric_key": "investment_product", "value_raw": "Equities", "currency": "USD", "notes": "SG REIT"},
                    {"record_id": "5", "source_file": "cpf.pdf", "document_type": "cpf", "section_or_sheet": "Page 1", "entity_or_ticker": "CPF Ordinary Account (OA)", "metric_key": "account_balance", "value_raw": "45689", "currency": "SGD", "notes": "CPF Statement"},
                    {"record_id": "6", "source_file": "policy.pdf", "document_type": "insurance", "section_or_sheet": "Page 1", "entity_or_ticker": "Smart Shield", "metric_key": "coverage", "value_raw": "Death", "currency": "", "notes": "Policy Benefit"},
                ]
            ).to_csv(run_dir / "combined_financial_plan.csv", index=False)

            # Out-of-order / column-melted labels (like moomoo.webp) + synonyms (Stage 1) + semantic gaps (Stage 2 LLM)
            label_path = root / "moomoo_labels.csv"
            pd.DataFrame(
                [
                    # 2 unaligned Investment product rows (including `:quities` solved deterministically by Stage 1!)
                    {"source_file": "15. MooMoo.webp", "document_type": "Investments", "metric_key": "Investment product", "metric_value": "Equities"},
                    {"source_file": "15. MooMoo.webp", "document_type": "Investments", "metric_key": "Investment product", "metric_value": ":quities"},
                    # 2 out-of-order Investment name rows (`CapLand Asc` requires Stage 2 LLM semantic judge!)
                    {"source_file": "15. MooMoo.webp", "document_type": "Investments", "metric_key": "Investment name", "metric_value": "CapLand Asc"},
                    {"source_file": "15. MooMoo.webp", "document_type": "Investments", "metric_key": "Investment name", "metric_value": "Bloom Energy"},
                    # 2 unaligned Currency rows
                    {"source_file": "15. MooMoo.webp", "document_type": "Investments", "metric_key": "Currency", "metric_value": "USD"},
                    {"source_file": "15. MooMoo.webp", "document_type": "Investments", "metric_key": "Currency", "metric_value": "USD"},
                    # 2 out-of-order Indicative market value rows
                    {"source_file": "15. MooMoo.webp", "document_type": "Investments", "metric_key": "Indicative market value", "metric_value": "1,816.25"},
                    {"source_file": "15. MooMoo.webp", "document_type": "Investments", "metric_key": "Indicative market value", "metric_value": "13,523.50"},
                    # Abbreviation OA <-> CPF Ordinary Account (OA) solved deterministically by Stage 1!
                    {"source_file": "cpf.pdf", "document_type": "CPF", "metric_key": "Account name", "metric_value": "OA"},
                    # Non-synonym semantic phrase solved by Stage 2 LLM judge
                    {"source_file": "policy.pdf", "document_type": "Insurance", "metric_key": "Coverage", "metric_value": "Life Protection"},
                ]
            ).to_csv(label_path, index=False)

            seen_files = []

            async def _mock_judge(fname, unresolved_labels, file_preds):
                seen_files.append((fname, len(unresolved_labels)))
                out = []
                for lb in unresolved_labels:
                    if lb["value"] == "CapLand Asc":
                        out.append(
                            LLMJudgeDecision(
                                label_index=lb["l"],
                                pred_index=1,
                                status="correct",
                                matched_value="CapitaLand Ascendas REIT",
                                mapping_note="label(CapLand Asc) -> pred.entity_or_ticker(CapitaLand Ascendas REIT)",
                            )
                        )
                    elif lb["value"] == "Life Protection":
                        out.append(
                            LLMJudgeDecision(
                                label_index=lb["l"],
                                pred_index=5,
                                status="correct",
                                matched_value="Death",
                                mapping_note="label(Insurance/Coverage='Life Protection') -> pred(insurance/coverage='Death')",
                            )
                        )
                return out

            res = evaluate_run(run_dir, label_path, llm_judge_fn=_mock_judge)
            # Stage 1 deterministically solved `:quities` & `OA`; only 2 semantic rows went to LLM judge!
            self.assertEqual(dict(seen_files), {"15. moomoo.webp": 1, "policy.pdf": 1})
            self.assertTrue(res.llm_used)
            self.assertEqual(res.llm_files_checked, 2)

            overall = res.performance.loc[res.performance["metric_key"] == "OVERALL"].iloc[0]
            self.assertEqual(int(overall["total_labels"]), 10)
            self.assertEqual(int(overall["correct"]), 10)
            self.assertAlmostEqual(float(overall["recall"]), 1.0, places=4)

            # Verify original notes preserved + high-level LLM mapping appended
            pol_row = res.merge_pred.loc[res.merge_pred["file_name"] == "policy.pdf"].iloc[0]
            self.assertEqual(pol_row["match_source"], "llm_semantic")
            self.assertIn("Policy Benefit", pol_row["notes"])
            self.assertIn("[Mapping: LLM:", pol_row["notes"])

    def test_pipeline_record_normalizer_and_validator_format_traps(self) -> None:
        from utils.models import ExtractedRecord, normalize_extracted_records

        raw_records = [
            # Meaningless $$ and currency prefix stripped from value_raw, ISO currency inferred & preserved
            ExtractedRecord(document_type="cash_on_hand", entity_or_ticker="Savings", metric_key="cash_balance", value_raw="$$10,000.00", value_numeric=10000.0, currency="SGD"),
            ExtractedRecord(document_type="insurance", entity_or_ticker="Policy A", metric_key="sum_assured", value_raw="SGD 70,000.00", value_numeric=70000.0, currency=""),
            # Excel float noise cleaned
            ExtractedRecord(document_type="liabilities", entity_or_ticker="Housing loan", metric_key="monthly_instalment_cash", value_raw="1721.6300000000001", value_numeric=1721.6300000000001, currency="SGD"),
            # Rate decimal vs percent normalized consistently
            ExtractedRecord(document_type="liabilities", entity_or_ticker="Housing loan", metric_key="interest_rate", value_raw="0.026", value_numeric=0.026),
            ExtractedRecord(document_type="cash_on_hand", entity_or_ticker="FD", metric_key="projected_growth_rate", value_raw="0.6", value_numeric=0.6),
            # Combined coverage split into separate canonical rows
            ExtractedRecord(document_type="insurance", entity_or_ticker="Policy A", metric_key="coverage", value_raw="Death and Total Permanent Disability, CI"),
            # Date normalized to ISO (SG DD/MM/YYYY)
            ExtractedRecord(document_type="insurance", entity_or_ticker="Policy A", metric_key="maturity_date", value_raw="27/12/2088"),
            # Postal code must keep leading zero untouched
            ExtractedRecord(document_type="properties", entity_or_ticker="Condo", metric_key="postal_code", value_raw="052177"),
            # Investment product canonicalized
            ExtractedRecord(document_type="investments", entity_or_ticker="NVDA", metric_key="investment_product", value_raw="stocks"),
        ]
        norm = normalize_extracted_records(raw_records)
        by_key = {}
        for r in norm:
            by_key.setdefault(r.metric_key, []).append(r)

        self.assertEqual(by_key["cash_balance"][0].value_raw, "10000")
        self.assertEqual(by_key["sum_assured"][0].value_raw, "70000")
        self.assertEqual(by_key["sum_assured"][0].currency, "SGD")
        self.assertEqual(by_key["monthly_instalment_cash"][0].value_raw, "1721.63")
        self.assertEqual(by_key["interest_rate"][0].value_raw, "2.60%")
        self.assertEqual(by_key["projected_growth_rate"][0].value_raw, "0.60%")
        self.assertEqual([r.value_raw for r in by_key["coverage"]], ["Death", "Total Permanent Disability", "Critical Illness"])
        self.assertEqual(by_key["maturity_date"][0].value_raw, "2088-12-27")
        self.assertEqual(by_key["postal_code"][0].value_raw, "052177")
        self.assertEqual(by_key["investment_product"][0].value_raw, "Equities")

        # Validator anti-false-miss checks
        self.assertTrue(values_match("$$10,000.00", "10000"))
        self.assertTrue(values_match("198", "198*"))
        self.assertTrue(values_match("0.026", "2.6", metric_key="interest_rate"))
        self.assertTrue(values_match("Total Permanent Disability", "TPD"))
        self.assertTrue(values_match("Citibank", "Citi"))
        self.assertTrue(values_match("CPF Ordinary Account (OA)", "OA"))
        # Entity-name variant, account-type suffix, & middle-ellipsis matching
        self.assertTrue(values_match("GE Vernova", "GE Vernova LLC", metric_key="investment_name"))
        self.assertTrue(values_match("Reddit", "Reddit - A", metric_key="investment_name"))
        self.assertTrue(values_match("Chagee Holdings", "Chagee Holdings - ADR", metric_key="investment_name"))
        self.assertTrue(values_match("BRK.B", "BRK B", metric_key="investment_name"))
        self.assertTrue(values_match("Lion-Phillip S-REIT ETF", "LION-PHILLIP... CLR (SGD)", metric_key="investment_name"))
        self.assertTrue(values_match("CLR", "LION-PHILLIP... CLR (SGD)", metric_key="investment_name"))
        self.assertTrue(values_match("Checking Account Statement", "Checking", metric_key="account_name"))
        self.assertTrue(values_match("Savings Account", "Savings", metric_key="account_name"))
        # Mined edge cases: K/M shorthand, OCR-dropped S$, Blk/# address prefixes, composite overrides
        self.assertTrue(values_match("163200", "163.2K"))
        self.assertTrue(values_match("6500", "S 6,500.00"))
        self.assertTrue(values_match("Blk 2", "2", metric_key="block_house_no"))
        self.assertTrue(values_match("#06", "6", metric_key="unit_no"))
        self.assertEqual(canonicalize_doc_type_and_key("Insurance payout", "Investment name")[:2], ("insurance", "coverage"))
        self.assertEqual(canonicalize_doc_type_and_key("Investments", "Account name")[:2], ("investments", "investment_name"))
        self.assertEqual(canonicalize_doc_type_and_key("Property", "Plan name")[:2], ("liabilities", "loan_name"))

        # Schema-driven YLP v2 materialization (zero LLM cost: materializes name, bank/insurer, currency + remaps keys + cleans Blk/#)
        from utils import load_config, load_extraction_schema

        cfg = load_config()
        v2_schema = load_extraction_schema(cfg, schema_version="v2_ylp_target")
        v1_schema = load_extraction_schema(cfg, schema_version="v1_standard")
        raw_v2 = [
            ExtractedRecord(source_file="f.pdf", document_type="investments", section_or_sheet="Holdings", page_number=1, entity_or_ticker="AAPL", metric_key="indicative_market_value", value_raw="$139,500.00", value_numeric=139500.0, currency="USD", notes="Charles Schwab"),
            ExtractedRecord(source_file="f.pdf", document_type="investments", section_or_sheet="Holdings", page_number=1, entity_or_ticker="Dividend", metric_key="investment_income_monthly", value_raw="$500", value_numeric=500.0, currency="USD"),
            ExtractedRecord(source_file="f.pdf", document_type="cpf", section_or_sheet="CPF", page_number=1, entity_or_ticker="CPF Ordinary Account (OA)", metric_key="account_balance", value_raw="S$142,500.00", value_numeric=142500.0, currency=""),
            ExtractedRecord(source_file="f.pdf", document_type="insurance", section_or_sheet="Policy", page_number=1, entity_or_ticker="Great 5Yr Term", metric_key="total_surrender_value", value_raw="SGD 41,598.16", value_numeric=41598.16, currency=""),
            ExtractedRecord(source_file="f.pdf", document_type="insurance", section_or_sheet="Policy", page_number=1, entity_or_ticker="Great 5Yr Term", metric_key="coverage_limit", value_raw="SGD 500,000", value_numeric=500000.0, currency=""),
            ExtractedRecord(source_file="f.pdf", document_type="insurance", section_or_sheet="Policy", page_number=1, entity_or_ticker="Great 5Yr Term", metric_key="annual_premium", value_raw="$2,400.00", value_numeric=2400.0, currency="SGD", notes="Annual billing"),
            ExtractedRecord(source_file="f.pdf", document_type="properties", section_or_sheet="Prop", page_number=1, entity_or_ticker="The Sail", metric_key="block_house_no", value_raw="Blk 2"),
            ExtractedRecord(source_file="f.pdf", document_type="properties", section_or_sheet="Prop", page_number=1, entity_or_ticker="The Sail", metric_key="unit_no", value_raw="#06"),
        ]
        mat_v2 = normalize_extracted_records(raw_v2, schema=v2_schema)
        v2_pairs = {(r.document_type, r.metric_key, r.value_raw) for r in mat_v2}
        self.assertIn(("investments", "investment_name", "AAPL"), v2_pairs)
        self.assertIn(("investments", "bank_or_organisation", "Charles Schwab"), v2_pairs)
        self.assertIn(("investments", "currency", "USD"), v2_pairs)
        # Misplaced investment_income_monthly auto-reassigned to `income`!
        self.assertIn(("income", "investment_income_monthly", "500"), v2_pairs)
        self.assertIn(("cpf", "account_name", "CPF Ordinary Account (OA)"), v2_pairs)
        self.assertIn(("cpf", "currency", "SGD"), v2_pairs)
        self.assertIn(("insurance", "plan_name", "Great 5Yr Term"), v2_pairs)
        self.assertIn(("insurance", "bank_or_insurer_name", "Great Eastern"), v2_pairs)
        self.assertIn(("insurance", "indicative_surrender_value", "41598.16"), v2_pairs)
        self.assertIn(("insurance", "sum_assured", "500000"), v2_pairs)
        self.assertIn(("insurance", "currency", "SGD"), v2_pairs)
        self.assertIn(("properties", "block_house_no", "2"), v2_pairs)
        self.assertIn(("properties", "unit_no", "6"), v2_pairs)
        # Option B: non-schema key (`annual_premium`) routed to other/financial_metric with orig_key in notes -> 100% key compliance!
        other_rows = [r for r in mat_v2 if r.document_type == "other"]
        self.assertEqual(len(other_rows), 1)
        self.assertEqual(other_rows[0].metric_key, "financial_metric")
        self.assertEqual(other_rows[0].value_raw, "2400")
        self.assertIn("Annual billing", other_rows[0].notes)
        self.assertIn("orig_key=annual_premium (orig_type=insurance)", other_rows[0].notes)
        # Every single row must be 100% inside v2_schema[dt]["keys"]
        v2_allowed = {dt: set(spec["keys"].keys()) for dt, spec in v2_schema["document_types"].items()}
        for r in mat_v2:
            self.assertIn(r.metric_key, v2_allowed[r.document_type])
        # v1_standard does NOT materialize extra name/currency rows
        mat_v1 = normalize_extracted_records(
            [ExtractedRecord(source_file="f.pdf", document_type="investment", page_number=1, entity_or_ticker="AAPL", metric_key="market_value", value_raw="$100", value_numeric=100.0, currency="USD")],
            schema=v1_schema,
        )
        self.assertEqual(len(mat_v1), 1)
        self.assertEqual(mat_v1[0].value_raw, "100")

        # Unscoreable remarks skipped + currency mismatch reports wrong_value + account_name falls back to section_or_sheet
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_dir = root / "run_rem"
            run_dir.mkdir()
            pd.DataFrame(
                [
                    {"source_file": "a.png", "document_type": "cash_on_hand", "section_or_sheet": "Checking Account Statement", "entity_or_ticker": "Main Acct", "metric_key": "cash_balance", "value_raw": "500", "currency": "USD", "notes": "US Account"},
                    {"source_file": "a.png", "document_type": "cash_on_hand", "section_or_sheet": "Savings Account", "entity_or_ticker": "Reserve", "metric_key": "cash_balance", "value_raw": "3500.45", "currency": "USD", "notes": ""},
                ]
            ).to_csv(run_dir / "combined_financial_plan.csv", index=False)
            label_path = root / "lbl.csv"
            pd.DataFrame(
                [
                    {"source_file": "a.png", "document_type": "Cash on hand", "metric_key": "Account name", "metric_value": "Checking", "Remarks in label file": ""},
                    {"source_file": "a.png", "document_type": "Cash on hand", "metric_key": "Account name", "metric_value": "Savings", "Remarks in label file": ""},
                    {"source_file": "a.png", "document_type": "Cash on hand", "metric_key": "Cash balance", "metric_value": "500", "Remarks in label file": ""},
                    {"source_file": "a.png", "document_type": "Cash on hand", "metric_key": "Currency", "metric_value": "SGD", "Remarks in label file": ""},
                    {"source_file": "blur.png", "document_type": "Cash on hand", "metric_key": "Cash balance", "metric_value": "100", "Remarks in label file": "image too blur, correct should be NA"},
                    {"source_file": "tab.xlsx", "document_type": "Investments", "metric_key": "Indicative market value", "metric_value": "200", "Remarks in label file": "wrong category, already updated in other tab"},
                ]
            ).to_csv(label_path, index=False)
            res = evaluate_run(run_dir, label_path)
            self.assertEqual(res.skipped_unscoreable_labels, 2)
            overall = res.performance.loc[res.performance["metric_key"] == "OVERALL"].iloc[0]
            self.assertEqual(int(overall["total_labels"]), 4)
            self.assertEqual(int(overall["correct"]), 3)
            self.assertEqual(int(overall["wrong_value"]), 1)
            self.assertEqual(int(overall["missed"]), 0)
            acct_rows = res.merge_pred.loc[res.merge_pred["metric_key"] == "account_name"]
            self.assertTrue(all(acct_rows["is_match"]))
            self.assertTrue(all("pred.section_or_sheet" in n for n in acct_rows["notes"]))
            cur_row = res.merge_pred.loc[res.merge_pred["metric_key"] == "currency"].iloc[0]
            self.assertEqual(cur_row["predicted_value"], "USD")
            self.assertEqual(cur_row["match_status"], "wrong_value")
            self.assertIn("US Account", cur_row["notes"])
            self.assertIn("mismatch", cur_row["notes"])


if __name__ == "__main__":
    unittest.main()
