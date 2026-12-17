import hashlib
import hmac
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import tempfile
import unittest

from lbg_pro import InvoiceFormatError, cli, engine


class LbgProTests(unittest.TestCase):
    def _write_sample_usage(self, tmp: str) -> Path:
        usage = Path(tmp) / "usage.jsonl"
        rows = [
            {
                "timestamp": "2026-12-15T10:00:00Z",
                "team": "core",
                "project": "rag",
                "model": "gpt-4o",
                "input_tokens": 2000,
                "output_tokens": 1000,
                "cost_usd": 0.015,
            },
            {
                "timestamp": "2026-12-15T11:00:00Z",
                "team": "eval",
                "project": "bench",
                "model": "claude-3-5-sonnet",
                "cost_usd": 0.25,
            },
        ]
        usage.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        return usage

    def test_attribution_ci_gate_and_alert_payload_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            usage = self._write_sample_usage(tmp)
            attr = engine.attribute_usage(engine.load_usage_jsonl(usage), cycle_prefix="2026-12")
            self.assertEqual(attr["events_counted"], 2)
            self.assertEqual(attr["by_team_micro_usd"]["core"], 15000)
            self.assertEqual(attr["by_team_micro_usd"]["eval"], 250000)

            self.assertEqual(cli.main(["ci-gate", "--usage", str(usage), "--max-usd", "1.00", "--baseline-usd", "0.25"]), 0)
            self.assertEqual(cli.main(["ci-gate", "--usage", str(usage), "--max-usd", "0.10"]), 1)

            # Explicit --spent-usd alert-payload CLI subcommand
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(
                    [
                        "alert-payload",
                        "--team",
                        "core",
                        "--spent-usd",
                        "0.80",
                        "--budget-usd",
                        "1.00",
                        "--elapsed-ratio",
                        "0.5",
                        "--secret",
                        "unit-secret",
                        "--fail-on-alert",
                    ]
                )
            self.assertEqual(rc, 2)
            parsed = json.loads(buf.getvalue())
            self.assertTrue(parsed["payload"]["burn_alert"])
            expected_sig = hmac.new(
                b"unit-secret", parsed["canonical_json"].encode("utf-8"), hashlib.sha256
            ).hexdigest()
            self.assertEqual(parsed["signature_sha256"], expected_sig)

            # Usage-derived alert-payload CLI subcommand
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli.main(
                    [
                        "alert-payload",
                        "--team",
                        "eval",
                        "--usage",
                        str(usage),
                        "--cycle",
                        "2026-12",
                        "--budget-usd",
                        "1.00",
                        "--elapsed-ratio",
                        "0.5",
                        "--secret",
                        "unit-secret",
                    ]
                )
            self.assertEqual(rc2, 0)
            parsed2 = json.loads(buf2.getvalue())
            self.assertEqual(parsed2["payload"]["spent_micro_usd"], 250000)
            self.assertFalse(parsed2["payload"]["burn_alert"])

    def test_reconcile_csv_and_jsonl_across_openai_anthropic_litellm_schemas(self):
        with tempfile.TemporaryDirectory() as tmp:
            usage = self._write_sample_usage(tmp)
            events = engine.load_usage_jsonl(usage)

            # 1. OpenAI CSV schema (start_time_iso, line_item, amount_value)
            openai_csv = Path(tmp) / "openai_costs.csv"
            openai_csv.write_text(
                "start_time_iso,line_item,amount_value\n"
                "2026-12-15T00:00:00Z,gpt-4o,0.015\n"
                "2026-12-15T00:00:00Z,claude-3-5-sonnet,0.25\n",
                encoding="utf-8",
            )
            self.assertTrue(engine.reconcile_invoice(events, openai_csv)["matched"])

            # 2. OpenAI JSONL schema with nested amount.value
            openai_jsonl = Path(tmp) / "openai_costs.jsonl"
            openai_jsonl.write_text(
                json.dumps({"start_time_iso": "2026-12-15T00:00:00Z", "line_item": "gpt-4o", "amount": {"value": "0.015", "currency": "usd"}})
                + "\n"
                + json.dumps({"start_time_iso": "2026-12-15T00:00:00Z", "line_item": "claude-3-5-sonnet", "amount": {"value": 0.25}})
                + "\n",
                encoding="utf-8",
            )
            self.assertTrue(engine.reconcile_invoice(events, openai_jsonl)["matched"])

            # 3. Anthropic CSV schema (usage_date_utc, model, cost_usd)
            anthropic_csv = Path(tmp) / "anthropic_usage.csv"
            anthropic_csv.write_text(
                "usage_date_utc,model,cost_usd\n"
                "2026-12-15,gpt-4o,0.015\n"
                "2026-12-15,claude-3-5-sonnet,0.25\n",
                encoding="utf-8",
            )
            self.assertTrue(engine.reconcile_invoice(events, anthropic_csv)["matched"])

            # 4. LiteLLM JSONL schema (spend_date, model, spend)
            litellm_jsonl = Path(tmp) / "litellm_spend.jsonl"
            litellm_jsonl.write_text(
                json.dumps({"spend_date": "2026-12-15", "model": "gpt-4o", "spend": 0.015})
                + "\n"
                + json.dumps({"spend_date": "2026-12-15", "model": "claude-3-5-sonnet", "spend": 0.25})
                + "\n",
                encoding="utf-8",
            )
            self.assertTrue(engine.reconcile_invoice(events, litellm_jsonl)["matched"])

            # 5. Drift detection returns CLI code 2
            bad_jsonl = Path(tmp) / "drift.jsonl"
            bad_jsonl.write_text(
                json.dumps({"spend_date": "2026-12-15", "model": "gpt-4o", "spend": 0.095})
                + "\n"
                + json.dumps({"spend_date": "2026-12-15", "model": "claude-3-5-sonnet", "spend": 0.25})
                + "\n",
                encoding="utf-8",
            )
            self.assertEqual(cli.main(["reconcile", "--usage", str(usage), "--invoice", str(bad_jsonl)]), 2)

    def test_reconcile_rejects_unrecognized_empty_or_malformed_exports(self):
        with tempfile.TemporaryDirectory() as tmp:
            usage = self._write_sample_usage(tmp)
            events = engine.load_usage_jsonl(usage)

            # Unrecognized CSV columns must raise InvoiceFormatError rather than silently summing $0
            unknown_csv = Path(tmp) / "unknown.csv"
            unknown_csv.write_text("foo,bar,baz\n2026-12-15,gpt-4o,12.34\n", encoding="utf-8")
            with self.assertRaises(InvoiceFormatError):
                engine.reconcile_invoice(events, unknown_csv)

            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc = cli.main(["reconcile", "--usage", str(usage), "--invoice", str(unknown_csv)])
            self.assertEqual(rc, 3)
            self.assertIn("invoice_format_error", err_buf.getvalue())

            # Non-numeric cost must raise InvoiceFormatError
            nan_csv = Path(tmp) / "nan.csv"
            nan_csv.write_text("date,model,amount_usd\n2026-12-15,gpt-4o,not-a-number\n", encoding="utf-8")
            with self.assertRaises(InvoiceFormatError):
                engine.reconcile_invoice(events, nan_csv)

            # Malformed JSONL must raise InvoiceFormatError
            bad_jsonl = Path(tmp) / "malformed.jsonl"
            bad_jsonl.write_text("{broken json\n", encoding="utf-8")
            with self.assertRaises(InvoiceFormatError):
                engine.reconcile_invoice(events, bad_jsonl)

            # Header-only empty CSV must raise InvoiceFormatError
            empty_csv = Path(tmp) / "empty.csv"
            empty_csv.write_text("date,model,amount_usd\n", encoding="utf-8")
            with self.assertRaises(InvoiceFormatError):
                engine.reconcile_invoice(events, empty_csv)


if __name__ == "__main__":
    unittest.main()
