"""Regression tests for the v0.2.0 review findings. Each class names the finding it proves."""

import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import tempfile
import unittest

from lbg_pro import __version__, cli

DAY = "2026-12-01"
DAY_START = 1796083200  # 2026-12-01T00:00:00Z
PRICES = {
    "gpt-4o": {"input_per_million": 2, "output_per_million": 10, "cache_read_per_million": 1},
    "claude-x": {
        "input_per_million": 4,
        "output_per_million": 20,
        "cache_read_per_million": 0.4,
        "cache_write_per_million": 5,
        "cache_write_long_per_million": 8,
    },
    "no-cache-price": {"input_per_million": 1, "output_per_million": 1},
}


class CliCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.prices = self.write("prices.json", json.dumps(PRICES))

    def write(self, name, text):
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    def usage(self, *rows):
        return self.write("usage.jsonl", "".join(json.dumps(r) + "\n" for r in rows))

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                rc = cli.main([str(a) for a in argv])
            except SystemExit as exc:
                rc = exc.code
        return rc, out.getvalue(), err.getvalue()

    def reconcile(self, usage, invoice, *extra):
        rc, out, err = self.run_cli("reconcile", "--usage", usage, "--invoice", invoice, *extra)
        return rc, (json.loads(out) if out else {}), err

    def gate(self, *rows, extra=()):
        return self.run_cli("ci-gate", "--usage", self.usage(*rows), "--max-usd", "1.00", *extra)

    def attribute(self, *rows, extra=()):
        rc, out, _ = self.run_cli("attribute", "--usage", self.usage(*rows), *extra)
        return rc, json.loads(out)


def cost_row(model, usd, **extra):
    return {"timestamp": f"{DAY}T10:00:00Z", "model": model, "cost_usd": usd, **extra}


def openai_page(results, **page):
    """Shape of GET /v1/organization/costs?group_by=line_item, per the OpenAI API reference."""
    bucket = {"object": "bucket", "start_time": DAY_START, "end_time": DAY_START + 86400, "results": results}
    return {"object": "page", "data": [bucket], "has_more": False, "next_page": None, **page}


def openai_result(line_item, value, **extra):
    return {
        "object": "organization.costs.result",
        "amount": {"value": value, "currency": "usd"},
        "line_item": line_item,
        "project_id": None,
        **extra,
    }


def anthropic_report(results, **page):
    """Shape of GET /v1/organizations/cost_report?group_by[]=description, per the Anthropic API reference."""
    bucket = {"starting_at": f"{DAY}T00:00:00Z", "ending_at": "2026-12-02T00:00:00Z", "results": results}
    return {"data": [bucket], "has_more": False, "next_page": None, **page}


def anthropic_result(amount, model="claude-x", token_type="output_tokens", **extra):
    return {
        "amount": amount,
        "currency": "USD",
        "cost_type": "tokens",
        "description": "Claude X Usage",
        "model": model,
        "token_type": token_type,
        **extra,
    }


class Item1LineItems(CliCase):
    def test_fully_matching_invoice_with_split_line_items_matches(self):
        usage = self.usage(cost_row("gpt-4o", 2.50), cost_row("gpt-4o-mini", 1.00))
        invoice = self.write(
            "inv.csv",
            "start_time_iso,line_item,amount_value\n"
            f'{DAY}T00:00:00Z,"gpt-4o, input",1.50\n'
            f'{DAY}T00:00:00Z,"gpt-4o, output",1.00\n'
            f'{DAY}T00:00:00Z,"gpt-4o-mini, output",1.00\n',
        )
        rc, res, _ = self.reconcile(usage, invoice)
        self.assertEqual((rc, res["matched"], res["discrepancy_count"]), (0, True, 0))
        self.assertEqual(res["total_billed_micro_usd"], 3_500_000)

    def test_discrepancy_shows_original_line_items(self):
        usage = self.usage(cost_row("gpt-4o", 1.00))
        invoice = self.write(
            "inv.json",
            json.dumps(
                openai_page(
                    [
                        openai_result("gpt-4o-2024-08-06, input_tokens", 1.5),
                        openai_result("gpt-4o-2024-08-06, output_tokens", 1.0),
                        openai_result("web search tool calls", 0.25),
                    ]
                )
            ),
        )
        rc, res, _ = self.reconcile(usage, invoice)
        self.assertEqual(rc, 2)
        by_model = {d["model"]: d for d in res["discrepancies"]}
        self.assertEqual(set(by_model), {"gpt-4o", "web search tool calls"})
        self.assertEqual(
            by_model["gpt-4o"]["invoice_line_items"],
            ["gpt-4o-2024-08-06, input_tokens", "gpt-4o-2024-08-06, output_tokens"],
        )
        self.assertEqual(by_model["gpt-4o"]["usage_models"], ["gpt-4o"])


class Item2OfficialExports(CliCase):
    def test_openai_costs_api_response_compact_and_pretty(self):
        usage = self.usage(cost_row("gpt-4o", 0.06))
        page = openai_page([openai_result("gpt-4o, input_tokens", 0.06, model="gpt-4o", token_type="input")])
        for name, indent in (("a.json", 2), ("b.json", None), ("c.jsonl", None)):
            rc, res, err = self.reconcile(usage, self.write(name, json.dumps(page, indent=indent)))
            self.assertEqual((rc, res.get("matched")), (0, True), err)

    def test_pretty_printed_array_of_flat_rows(self):
        usage = self.usage(cost_row("gpt-4o", 0.06))
        rows = [{"date": DAY, "model": "gpt-4o", "amount_usd": 0.06}]
        rc, _, err = self.reconcile(usage, self.write("inv.json", json.dumps(rows, indent=2)))
        self.assertEqual(rc, 0, err)

    def test_anthropic_cost_report_amounts_are_cents(self):
        usage = self.usage(cost_row("claude-x", 1.2378912))
        report = anthropic_report([anthropic_result("100.00000", token_type="uncached_input_tokens"), anthropic_result("23.78912")])
        rc, res, err = self.reconcile(usage, self.write("inv.json", json.dumps(report, indent=2)), "--tolerance-bps", "0")
        self.assertEqual(rc, 0, err)
        self.assertEqual(res["total_billed_micro_usd"], 1_237_891)

    def test_anthropic_analytics_cost_rows(self):
        def report(**row):
            base = {
                "starting_at": f"{DAY}T00:00:00Z",
                "ending_at": "2026-12-02T00:00:00Z",
                "group": {"model": "claude-x", "cost_type": "tokens", "token_type": "output_tokens"},
                "cost": {"currency": "USD", "amount": "412.000000", "list_amount": "516.000000", "requests": None},
            }
            return self.write("inv.json", json.dumps({"data": [{**base, **row}], "has_more": False, "next_page": None}))

        usage = self.usage(cost_row("claude-x", 4.12))
        rc, res, err = self.reconcile(usage, report())
        self.assertEqual((rc, res.get("total_billed_micro_usd")), (0, 4_120_000), err)
        # Without time_bucket_width=1d one row covers the whole range and cannot be compared per day.
        rc, _, err = self.reconcile(usage, report(ending_at="2026-12-31T00:00:00Z"))
        self.assertEqual(rc, 3)
        self.assertIn("more than one day", err)

    def test_non_token_anthropic_cost_is_listed_by_description(self):
        usage = self.usage(cost_row("claude-x", 1))
        extra = anthropic_result("50", model=None, cost_type="web_search", description="Web Search Usage", token_type=None)
        invoice = self.write("inv.json", json.dumps(anthropic_report([anthropic_result("100"), extra])))
        rc, res, _ = self.reconcile(usage, invoice)
        self.assertEqual(rc, 2)
        self.assertEqual([d["model"] for d in res["discrepancies"]], ["Web Search Usage"])

    def test_incomplete_ungrouped_or_foreign_currency_exports_are_refused(self):
        usage = self.usage(cost_row("gpt-4o", 0.06))
        good = openai_result("gpt-4o, input_tokens", 0.06)
        eur = openai_result("gpt-4o, input_tokens", 0.06, amount={"value": 0.06, "currency": "eur"})
        cases = {
            "has_more": openai_page([good], has_more=True, next_page="page_2"),
            "group_by": openai_page([openai_result(None, 0.06)]),
            "currency": openai_page([eur]),
        }
        for expected, page in cases.items():
            rc, _, err = self.reconcile(usage, self.write("inv.json", json.dumps(page)))
            self.assertEqual(rc, 3, expected)
            self.assertIn(expected, err)

    def test_all_pages_in_one_file_are_summed(self):
        usage = self.usage(cost_row("gpt-4o", 0.12))
        good = openai_result("gpt-4o, input_tokens", 0.06)
        pages = [openai_page([good], has_more=True, next_page="page_2"), openai_page([good])]
        text = "\n".join(json.dumps(p, indent=2) for p in pages)
        rc, res, err = self.reconcile(usage, self.write("inv.json", text))
        self.assertEqual((rc, res.get("total_billed_micro_usd")), (0, 120_000), err)


class Item3GateMustMeasure(CliCase):
    def assertNotMeasured(self, result, reason):
        rc, out, _ = result
        self.assertEqual(rc, 4, out)
        self.assertIn("NOT MEASURED", out)
        self.assertNotIn("PASS", out)
        self.assertIn(reason, out)

    def test_empty_usage(self):
        self.assertNotMeasured(self.gate(), "no usage rows")

    def test_row_without_cost_or_tokens(self):
        self.assertNotMeasured(self.gate({"model": "gpt-4o"}, extra=["--prices", self.prices]), "missing_tokens")

    def test_unpriced_model(self):
        self.assertNotMeasured(
            self.gate({"model": "brand-new", "input_tokens": 1, "output_tokens": 1}), "unpriced_model"
        )

    def test_negative_cost_does_not_offset_spend(self):
        rows = [cost_row("gpt-4o", 50), cost_row("gpt-4o", -49.5)]
        self.assertNotMeasured(self.gate(*rows), "negative_cost")
        self.assertNotMeasured(self.gate(cost_row("gpt-4o", 0.1), {"model": "m", "cost_micro_usd": -5}), "negative_cost")

    def test_invalid_values(self):
        for bad in ("abc", "NaN", True, "1e999999"):
            self.assertNotMeasured(self.gate(cost_row("gpt-4o", bad)), "invalid_cost")
        self.assertNotMeasured(
            self.gate({"model": "gpt-4o", "input_tokens": -9, "output_tokens": 1}, extra=["--prices", self.prices]),
            "invalid_tokens",
        )

    def test_nested_usage_is_read(self):
        rows = [{"model": "gpt-4o", "usage": {"input_tokens": 1_000_000, "output_tokens": 100_000}}]
        rc, out, _ = self.gate(*rows, extra=["--prices", self.prices])
        self.assertEqual(rc, 1, out)
        self.assertIn("$3.000000", out)
        self.assertNotMeasured(self.gate(*rows), "unpriced_model")

    def test_one_unmeasured_row_fails_an_otherwise_passing_run(self):
        self.assertNotMeasured(self.gate(cost_row("gpt-4o", 0.1), {"model": "x", "input_tokens": 5, "output_tokens": 5}), "row 2")

    def test_gate_limits_that_could_not_fail_are_refused(self):
        for extra in (["--baseline-usd", "0"], ["--baseline-usd", "1", "--max-regression-pct", "nan"]):
            rc, _, err = self.gate(cost_row("gpt-4o", 0.1), extra=extra)
            self.assertEqual(rc, 3, err)

    def test_explicit_zero_cost_with_tokens_is_called_out(self):
        rc, out, _ = self.gate(cost_row("gpt-4o", 0, input_tokens=5, output_tokens=5))
        self.assertEqual(rc, 0)
        self.assertIn("1 row(s) have tokens but count as $0", out)


class Item4Prices(CliCase):
    def test_unpriced_rows_are_reported_not_invented(self):
        rc, res = self.attribute(cost_row("gpt-4o", 0.5), {"model": "mystery", "input_tokens": 10**6, "output_tokens": 0})
        self.assertEqual(rc, 4)
        self.assertFalse(res["measured"])
        self.assertEqual(res["total_micro_usd"], 500_000)
        self.assertEqual(res["unpriced_models"], ["mystery"])
        self.assertEqual((res["unmeasured_rows"], res["unmeasured"][0]["row"]), (1, 2))

    def test_no_builtin_price_is_assumed(self):
        rc, res = self.attribute({"model": "gpt-4o", "input_tokens": 10, "output_tokens": 10})
        self.assertEqual((rc, res["unpriced_models"]), (4, ["gpt-4o"]))

    def test_dated_variants_use_the_base_price_but_exact_match_wins(self):
        table = {**PRICES, "gpt-4o-2024-05-13": {"input_per_million": 5, "output_per_million": 15}}
        prices = self.write("p.json", json.dumps(table))
        rc, res = self.attribute(
            {"model": "gpt-4o-2024-08-06", "input_tokens": 10**6, "output_tokens": 0},
            {"model": "gpt-4o-2024-05-13", "input_tokens": 10**6, "output_tokens": 0},
            {"model": "claude-x-20260101", "input_tokens": 10**6, "output_tokens": 0},
            extra=["--prices", prices],
        )
        self.assertEqual(rc, 0, res)
        self.assertEqual(
            res["by_model_micro_usd"],
            {"gpt-4o-2024-08-06": 2_000_000, "gpt-4o-2024-05-13": 5_000_000, "claude-x-20260101": 4_000_000},
        )
        rc, _ = self.attribute({"model": "gpt-4o-mini", "input_tokens": 1, "output_tokens": 1}, extra=["--prices", prices])
        self.assertEqual(rc, 4)

    def test_csv_price_file(self):
        prices = self.write(
            "p.csv", "model,input_per_million,output_per_million,cache_read_per_million\ngpt-4o,2,10,\n"
        )
        rc, res = self.attribute({"model": "gpt-4o", "input_tokens": 1000, "output_tokens": 100}, extra=["--prices", prices])
        self.assertEqual((rc, res["total_micro_usd"]), (0, 3000))

    def test_openai_cached_tokens_are_part_of_input(self):
        chat = {
            "prompt_tokens": 1_000_000,
            "completion_tokens": 0,
            "total_tokens": 1_000_000,
            "prompt_tokens_details": {"cached_tokens": 400_000, "cache_write_tokens": 0},
        }
        responses = {"input_tokens": 1_000_000, "output_tokens": 0, "input_tokens_details": {"cached_tokens": 400_000}}
        for usage in (chat, responses):
            rc, res = self.attribute({"model": "gpt-4o", "usage": usage}, extra=["--prices", self.prices])
            self.assertEqual((rc, res["total_micro_usd"]), (0, 1_600_000))

    def test_anthropic_cache_tokens_are_added_to_input(self):
        usage = {
            "input_tokens": 100_000,
            "cache_read_input_tokens": 1_000_000,
            "cache_creation_input_tokens": 300_000,
            "cache_creation": {"ephemeral_5m_input_tokens": 200_000, "ephemeral_1h_input_tokens": 100_000},
            "output_tokens": 10_000,
        }
        rc, res = self.attribute({"model": "claude-x", "usage": usage}, extra=["--prices", self.prices])
        # 0.1M*$4 + 1M*$0.40 + 0.2M*$5 + 0.1M*$8 + 0.01M*$20
        self.assertEqual((rc, res["total_micro_usd"]), (0, 2_800_000))

    def test_openai_cache_write_lifetimes(self):
        details = {
            "cached_tokens": 100_000,
            "cache_write_tokens": 300_000,
            "cache_write_tokens_details": {"ttl_30m_tokens": 200_000, "ttl_12h_tokens": 100_000},
        }
        usage = {"input_tokens": 1_000_000, "output_tokens": 0, "input_tokens_details": details}
        rc, res = self.attribute({"model": "claude-x", "usage": usage}, extra=["--prices", self.prices])
        # 0.6M*$4 + 0.1M*$0.40 + 0.2M*$5 + 0.1M*$8
        self.assertEqual((rc, res["total_micro_usd"]), (0, 4_240_000))

    def test_cache_tokens_without_a_cache_price_are_unmeasured(self):
        rows = [
            {"input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 5},
            {"prompt_tokens": 9, "completion_tokens": 1, "prompt_tokens_details": {"cached_tokens": 5}},
            {"input_tokens": 1, "output_tokens": 1, "cache_creation_input_tokens": 5},
        ]
        for usage in rows:
            rc, res = self.attribute({"model": "no-cache-price", "usage": usage}, extra=["--prices", self.prices])
            self.assertEqual((rc, res["unmeasured"][0]["reason"]), (4, "unpriced_cache_tokens"))

    def test_tokens_that_text_prices_cannot_cover_are_unmeasured(self):
        rows = {
            "ambiguous_cache_tokens": {"input_tokens": 9, "output_tokens": 1, "cached_tokens": 5},
            "unsupported_usage": {"input_tokens": 9, "output_tokens": 1, "server_tool_use": {"web_search_requests": 2}},
            "invalid_tokens": {"prompt_tokens": 1, "completion_tokens": 1, "prompt_tokens_details": {"cached_tokens": 5}},
            "missing_tokens": {"input_tokens": 9},
        }
        for reason, usage in rows.items():
            rc, res = self.attribute({"model": "claude-x", "usage": usage}, extra=["--prices", self.prices])
            self.assertEqual((rc, res["unmeasured"][0]["reason"]), (4, reason))

    def test_bad_price_files_are_input_errors(self):
        bad = {
            "a.json": json.dumps({"m": {"input": 1, "output": 2}}),
            "b.json": json.dumps({"m": {"input_per_million": 1}}),
            "c.json": json.dumps({"m": {"input_per_million": -1, "output_per_million": 1}}),
            "d.json": "{}",
            "e.json": "{nope",
            "f.csv": "model,input_per_million,output_per_million\nm,1,1\nm,2,2\n",
        }
        for name, text in bad.items():
            rc, _, err = self.gate(cost_row("m", 0.1), extra=["--prices", self.write(name, text)])
            self.assertEqual(rc, 3, name)
            self.assertIn("price_file_error", err)


class Item5LiteLLM(CliCase):
    ROW = {"request_id": "r", "startTime": f"{DAY}T10:00:00.000Z", "model": "gpt-4o", "spend": 0.25, "team_id": "core"}

    def test_spend_and_start_time_are_read_from_usage(self):
        rc, res = self.attribute(self.ROW, extra=["--cycle", "2026-12"])
        self.assertEqual((rc, res["events_counted"], res["total_micro_usd"]), (0, 1, 250_000))
        self.assertEqual(res["by_team_micro_usd"], {"core": 250_000})

    def test_litellm_usage_reconciles(self):
        invoice = self.write("inv.json", json.dumps(openai_page([openai_result("gpt-4o, input_tokens", 0.25)])))
        rc, _, err = self.reconcile(self.usage(self.ROW), invoice)
        self.assertEqual(rc, 0, err)

    def test_litellm_provider_prefix_matches_dated_bill_and_price_lookup_only_when_opted_in(self):
        row = {**self.ROW, "model": "openai/gpt-4o-2026-08-06", "spend": None}
        row.pop("spend")
        price_row = {**row, "input_tokens": 1000, "output_tokens": 100}
        invoice = self.write(
            "inv.json",
            json.dumps(openai_page([openai_result("gpt-4o-2026-08-06, input_tokens", 0.003)])),
        )
        # Without --provider the prefixed usage model has no matching price and is unmeasured (exit 4), never guessed.
        rc, res, _ = self.reconcile(self.usage(price_row), invoice, "--prices", self.prices)
        self.assertEqual((rc, res["matched"], res["measured"]), (4, False, False))
        rc, res, err = self.reconcile(
            self.usage(price_row), invoice, "--prices", self.prices, "--provider", "openai"
        )
        self.assertEqual((rc, res["matched"]), (0, True), err)

    def test_litellm_provider_option_does_not_strip_other_providers_or_router_prefixes(self):
        invoice = self.write("inv.json", json.dumps(openai_page([openai_result("gpt-4o, input_tokens", 0.50)])))
        for model in ("anthropic/gpt-4o", "openrouter/openai/gpt-4o", "gpt-4o"):
            provider = "openai" if model != "gpt-4o" else None
            row = cost_row(model, 0.50)
            rc, res, _ = self.reconcile(self.usage(row), invoice, *(["--provider", provider] if provider else []))
            if model == "gpt-4o":
                self.assertEqual((rc, res["matched"]), (0, True))
            else:
                self.assertEqual((rc, res["matched"]), (2, False), model)

    def test_prefixed_price_table_is_used_before_bare_provider_price(self):
        prices = self.write("prices.json", json.dumps({
            "gpt-4o": {"input_per_million": 2, "output_per_million": 10},
            "openai/gpt-4o": {"input_per_million": 4, "output_per_million": 20},
        }))
        invoice = self.write("inv.json", json.dumps(openai_page([openai_result("gpt-4o, input_tokens", 0.012)])))
        row = {**self.ROW, "model": "openai/gpt-4o-2026-08-06", "spend": None, "input_tokens": 3000, "output_tokens": 0}
        row.pop("spend")
        # 3000 input tokens * $4/M = $0.012, from the exact prefixed dated-table entry (not bare gpt-4o $2/M).
        rc, res, err = self.reconcile(
            self.usage(row), invoice, "--prices", prices, "--provider", "openai"
        )
        self.assertEqual((rc, res["matched"]), (0, True), err)


class Item6InputErrors(CliCase):
    def test_missing_and_malformed_usage_files(self):
        bad = self.write("bad.jsonl", '{"model": "m", "cost_usd": 1}\n{broken\n')
        not_objects = self.write("list.jsonl", "[1, 2]\n")
        for path in (self.tmp / "nope.jsonl", bad, not_objects, self.tmp):
            for cmd in (
                ["attribute", "--usage", path],
                ["ci-gate", "--usage", path, "--max-usd", "1"],
                ["reconcile", "--usage", path, "--invoice", path],
                ["alert-payload", "--usage", path, "--team", "all", "--budget-usd", "1", "--elapsed-ratio", "1", "--secret", "s"],
            ):
                rc, out, err = self.run_cli(*cmd)
                self.assertEqual((rc, out), (3, ""), cmd)
                self.assertEqual(json.loads(err)["error"], "usage_file_error")
        self.assertIn("line 2", self.run_cli("attribute", "--usage", bad)[2])

    def alert(self, *extra, team="core"):
        usage = self.usage(cost_row("m", 0.8, team="core"))
        return self.run_cli(
            "alert-payload", "--team", team, "--usage", usage, "--budget-usd", "1", "--secret", "s", *extra
        )

    def test_unknown_team_is_an_error(self):
        rc, out, err = self.alert("--elapsed-ratio", "0.5", team="croe")
        self.assertEqual((rc, out), (3, ""))
        self.assertIn("core", json.loads(err)["detail"])

    def test_elapsed_ratio_range(self):
        for bad in ("5", "0", "-1", "nan"):
            rc, out, _ = self.alert("--elapsed-ratio", bad)
            self.assertEqual((rc, out), (3, ""), bad)
        rc, out, _ = self.alert("--elapsed-ratio", "0.001")
        self.assertEqual((rc, json.loads(out)["payload"]["projected_micro_usd"]), (0, 800_000_000))

    def test_alert_refuses_unmeasured_usage(self):
        usage = self.usage({"model": "m", "team": "core", "input_tokens": 1, "output_tokens": 1})
        rc, out, err = self.run_cli(
            "alert-payload", "--team", "core", "--usage", usage, "--budget-usd", "1", "--elapsed-ratio", "1", "--secret", "s"
        )
        self.assertEqual((rc, out, json.loads(err)["error"]), (4, "", "usage_not_measured"))

    def test_bad_arguments_do_not_share_the_discrepancy_exit_code(self):
        self.assertEqual(self.run_cli("reconcile", "--nope")[0], 3)
        usage = self.usage(cost_row("m", 1))
        self.assertEqual(self.reconcile(usage, usage, "--tolerance-bps", "10000")[0], 3)


class ReconcileMustMeasure(CliCase):
    def test_unmeasured_usage_never_reports_a_match(self):
        invoice = self.write("inv.csv", f"date,model,amount_usd\n{DAY},gpt-4o,1\n")
        for rows in (
            [],
            [cost_row("gpt-4o", 1), {"timestamp": DAY, "model": "x", "input_tokens": 1, "output_tokens": 1}],
            [{"model": "gpt-4o", "cost_usd": 1}],
        ):
            rc, res, _ = self.reconcile(self.usage(*rows), invoice)
            self.assertEqual((rc, res["matched"], res["measured"]), (4, False, False))

    def test_days_are_utc(self):
        usage = self.usage({"timestamp": "2026-11-30T23:30:00-05:00", "model": "gpt-4o", "cost_usd": 1})
        rc, _, _ = self.reconcile(usage, self.write("inv.csv", f"date,model,amount_usd\n{DAY},gpt-4o,1\n"))
        self.assertEqual(rc, 0)

    def test_cycle_does_not_silently_skip_undated_rows(self):
        rc, res = self.attribute(cost_row("m", 1), {"model": "m", "cost_usd": 9}, extra=["--cycle", "2026-12"])
        self.assertEqual((rc, res["unmeasured"][0]["reason"]), (4, "missing_date"))


class CycleArgument(CliCase):
    def test_incomplete_or_impossible_month_is_refused(self):
        usage = self.usage({"timestamp": "2026-11-05", "model": "m", "team": "core", "cost_usd": 1})
        alert = ["alert-payload", "--team", "core", "--budget-usd", "5", "--elapsed-ratio", "1", "--secret", "s"]
        commands = (["attribute", "--usage", usage], [*alert, "--usage", usage], [*alert, "--spent-usd", "1"])
        for cmd in commands:
            for bad in ("2026-1", "2026", "2026-13", "2026-00", "2026-11-05", "2026-11\n", ""):
                rc, out, err = self.run_cli(*cmd, "--cycle", bad)
                self.assertEqual((rc, out), (3, ""), (cmd[0], bad))
                self.assertIn("YYYY-MM", err)
            self.assertEqual(self.run_cli(*cmd, "--cycle", "2026-11")[0], 0)
            self.assertEqual(self.run_cli(*cmd)[0], 0)


class Timestamps(CliCase):
    def day(self, stamp):
        """The UTC day a row is counted on, or the reason why it is not."""
        for day in ("2026-11-30", "2026-12-01", "2026-12-02"):
            invoice = self.write("inv.csv", f"date,model,amount_usd\n{day},m,1\n")
            rc, res, _ = self.reconcile(self.usage({"timestamp": stamp, "model": "m", "cost_usd": 1}), invoice)
            if rc == 4:
                return res["unmeasured"][0]["reason"]
            if rc == 0:
                return day

    def test_zone_and_time_are_used(self):
        for stamp, day in {
            "2026-12-01": "2026-12-01",
            " 2026-12-01 ": "2026-12-01",
            "2026-12-01T10": "2026-12-01",
            "2026-12-01 23:59": "2026-12-01",
            "2026-12-01t23:59:59z": "2026-12-01",
            "2026-12-01T23:59:59,9Z": "2026-12-01",
            "2026-12-01 23:30:00 UTC": "2026-12-01",
            "2026-11-30 23:30:00.123 -0800 PST": "2026-12-01",
            "2026-11-30 23:30:00.123456789 -0800 PST m=+0.000012345": "2026-12-01",
            "2026-12-01 02:30:00 +0300 +03": "2026-11-30",
            "2026-12-01 10:00:00 +0000 UTC": "2026-12-01",
            "2026-12-01 23:30:00-08": "2026-12-02",
            "2026-12-01T23:30:00-0800": "2026-12-02",
            "2026-12-01T23:30:00.1-08:00": "2026-12-02",
            "2026-12-01T23:30:00.1234567-08:00": "2026-12-02",
            "2026-12-01T00:30:00+05:30": "2026-11-30",
        }.items():
            self.assertEqual(self.day(stamp), day, stamp)

    def test_unreadable_text_is_a_missing_date_not_a_guessed_day(self):
        for stamp in ("2026-12-01T25:99:00Z", "2026-12-01 23:30:00 PST", "2026-12-01T10:00:00-99:00", "2026-12-01Z",
                      "2026-12-01 or so", "2026-12-01T", "2026-12-011", "2026-02-30", "2026-12-01T10:00:00-08:",
                      "01/12/2026", True):
            self.assertEqual(self.day(stamp), "missing_date", stamp)

    def test_unreadable_invoice_date_is_refused(self):
        usage = self.usage(cost_row("m", 1))
        rc, _, err = self.reconcile(usage, self.write("inv.csv", f"date,model,amount_usd\n{DAY}T25:99:00Z,m,1\n"))
        self.assertEqual(rc, 3)
        self.assertIn("25:99", err)


class ContradictingTokens(CliCase):
    def price(self, usage):
        rc, res = self.attribute({"model": "claude-x", "usage": usage}, extra=["--prices", self.prices])
        return res["total_micro_usd"] if rc == 0 else res["unmeasured"][0]["reason"]

    def test_contradictions_are_unmeasured(self):
        chat = {"prompt_tokens": 100, "completion_tokens": 50}
        for usage in (
            {**chat, "total_tokens": 9000},
            {**chat, "total_tokens": 149},
            {**chat, "total_tokens": 0},
            {**chat, "completion_tokens_details": {"reasoning_tokens": 51}},
            {**chat, "reasoning_tokens": 51},
            {"input_tokens": 100, "output_tokens": 50, "output_tokens_details": {"reasoning_tokens": 51}},
            # Reasoning next to the output instead of inside it, as some OpenAI-compatible APIs report it.
            {**chat, "total_tokens": 190, "completion_tokens_details": {"reasoning_tokens": 40}},
            # Cached tokens inside the prompt must not be in the total a second time.
            {**chat, "total_tokens": 170, "prompt_tokens_details": {"cached_tokens": 20}},
            {"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 30, "total_tokens": 179},
        ):
            self.assertEqual(self.price(usage), "invalid_tokens", usage)

    def test_provider_shapes_still_work(self):
        chat = {"prompt_tokens": 100, "completion_tokens": 50}
        anthropic = {
            "input_tokens": 100,
            "output_tokens": 50,
            "cache_read_input_tokens": 30,
            "cache_creation_input_tokens": 10,
        }
        for usage, micro in (
            (chat, 1400),
            ({**chat, "total_tokens": 150}, 1400),
            ({**chat, "total_tokens": None}, 1400),
            ({**chat, "total_tokens": 150, "completion_tokens_details": {"reasoning_tokens": 50}}, 1400),
            ({**chat, "total_tokens": 150, "prompt_tokens_details": {"cached_tokens": 50}}, 1220),
            (anthropic, 1462),
            ({**anthropic, "total_tokens": 150}, 1462),
            ({**anthropic, "total_tokens": 190}, 1462),
            ({"prompt_tokens": 100, "total_tokens": 100}, 400),  # embeddings
        ):
            self.assertEqual(self.price(usage), micro, usage)

    def test_image_tokens_are_not_priced_as_text(self):
        for side in ("input", "output"):
            usage = {"input_tokens": 100, "output_tokens": 50, "total_tokens": 150}
            usage[f"{side}_tokens_details"] = {"image_tokens": 40, "text_tokens": 10}
            self.assertEqual(self.price(usage), "unsupported_usage")
            usage[f"{side}_tokens_details"] = {"image_tokens": 0}
            self.assertEqual(self.price(usage), 1400)


class Delivery(CliCase):
    ROOT = Path(__file__).resolve().parents[1]

    def read(self, name):
        return (self.ROOT / name).read_text(encoding="utf-8")

    def test_buyer_is_told_how_to_run_the_public_release(self):
        steps = [
            f"git clone --depth 1 --branch v{__version__} https://github.com/AllWorksAI/llm-budget-guard-pro.git",
            "cd llm-budget-guard-pro",
            "python3 -m venv .venv && . .venv/bin/activate",
            "pip install .",
            "lbg-pro reconcile --usage examples/usage.jsonl --invoice examples/invoice.json --prices examples/prices.json",
        ]
        for name in ("newbiz-product.yaml", "README.md"):
            found = [self.read(name).find(step) for step in steps]
            self.assertNotIn(-1, found, name)
            self.assertEqual(found, sorted(found), name)

    def test_license_statements_agree(self):
        for name in ("LICENSE", "README.md", "pyproject.toml"):
            self.assertIn("MIT", self.read(name), name)
            self.assertNotIn("Commercial", self.read(name), name)


class Examples(CliCase):
    def test_bundled_examples_print_exactly_the_expected_output(self):
        ex = Path(__file__).resolve().parents[1] / "examples"
        common = ["--usage", ex / "usage.jsonl", "--prices", ex / "prices.json"]
        cases = {
            "expected-reconcile.json": (0, ["reconcile", *common, "--invoice", ex / "invoice.json"]),
            "expected-reconcile-drift.json": (2, ["reconcile", *common, "--invoice", ex / "invoice-drift.json"]),
            "expected-attribute.json": (0, ["attribute", *common]),
            "expected-ci-gate.md": (0, ["ci-gate", *common, "--max-usd", "5", "--baseline-usd", "2.80"]),
        }
        for name, (expected_rc, argv) in cases.items():
            rc, out, err = self.run_cli(*argv)
            self.assertEqual((rc, out), (expected_rc, (ex / name).read_text(encoding="utf-8")), err)


if __name__ == "__main__":
    unittest.main()
