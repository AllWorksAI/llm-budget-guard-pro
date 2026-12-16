"""Command-line interface for LLM Budget Guard Pro."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from . import engine


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="lbg-pro", description="LLM Budget Guard Pro CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_attr = sub.add_parser("attribute", help="Attribute JSONL usage across teams, projects, and models")
    p_attr.add_argument("--usage", required=True, type=Path)
    p_attr.add_argument("--cycle", default="", help="YYYY-MM prefix filter")

    p_rec = sub.add_parser("reconcile", help="Reconcile JSONL usage against provider CSV or JSONL billing export")
    p_rec.add_argument("--usage", required=True, type=Path)
    p_rec.add_argument("--invoice", required=True, type=Path)
    p_rec.add_argument("--tolerance-bps", type=int, default=200)

    p_ci = sub.add_parser("ci-gate", help="Enforce CI eval spend ceiling and regression limit")
    p_ci.add_argument("--usage", required=True, type=Path)
    p_ci.add_argument("--max-usd", required=True, type=float)
    p_ci.add_argument("--baseline-usd", type=float, default=None)
    p_ci.add_argument("--max-regression-pct", type=float, default=15.0)

    p_alert = sub.add_parser("alert-payload", help="Build HMAC-SHA256 signed burn-rate webhook payload")
    p_alert.add_argument("--team", required=True, help="Team identifier (or 'all' when aggregating --usage)")
    spend_group = p_alert.add_mutually_exclusive_group(required=True)
    spend_group.add_argument("--spent-usd", type=float, default=None, help="Explicit spent USD for the cycle")
    spend_group.add_argument("--usage", type=Path, default=None, help="Compute spent USD from usage JSONL")
    p_alert.add_argument("--cycle", default="", help="Optional YYYY-MM filter when --usage is supplied")
    p_alert.add_argument("--budget-usd", required=True, type=float)
    p_alert.add_argument("--elapsed-ratio", required=True, type=float, help="Cycle elapsed fraction in (0.0, 1.0]")
    p_alert.add_argument(
        "--secret",
        default="",
        help="HMAC signing secret (falls back to LBG_ALERT_SECRET environment variable)",
    )
    p_alert.add_argument(
        "--fail-on-alert",
        action="store_true",
        help="Exit with status 2 when projected cycle spend exceeds budget",
    )

    args = parser.parse_args(argv)
    if args.cmd == "attribute":
        res = engine.attribute_usage(engine.load_usage_jsonl(args.usage), cycle_prefix=args.cycle)
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "reconcile":
        try:
            res = engine.reconcile_invoice(
                engine.load_usage_jsonl(args.usage), args.invoice, tolerance_bps=args.tolerance_bps
            )
        except engine.InvoiceFormatError as exc:
            print(json.dumps({"ok": False, "error": "invoice_format_error", "detail": str(exc)}), file=sys.stderr)
            return 3
        print(json.dumps(res, indent=2))
        return 0 if res["matched"] else 2

    if args.cmd == "ci-gate":
        res = engine.evaluate_ci_gate(
            engine.load_usage_jsonl(args.usage),
            max_run_usd=args.max_usd,
            baseline_usd=args.baseline_usd,
            max_regression_pct=args.max_regression_pct,
        )
        print(res["markdown_summary"])
        return 0 if res["passed"] else 1

    if args.cmd == "alert-payload":
        secret = (args.secret or os.environ.get("LBG_ALERT_SECRET") or "").strip()
        if not secret:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "missing_signing_secret",
                        "detail": "Pass --secret or set LBG_ALERT_SECRET",
                    }
                ),
                file=sys.stderr,
            )
            return 3
        if args.usage is not None:
            attr = engine.attribute_usage(engine.load_usage_jsonl(args.usage), cycle_prefix=args.cycle)
            if args.team == "all":
                spent_micro = int(attr["total_micro_usd"])
            else:
                spent_micro = int(attr["by_team_micro_usd"].get(args.team, 0))
        else:
            spent_micro = engine.usd_to_micro(args.spent_usd)
        budget_micro = engine.usd_to_micro(args.budget_usd)
        res = engine.build_signed_burn_alert(
            team=args.team,
            spent_micro_usd=spent_micro,
            budget_micro_usd=budget_micro,
            elapsed_ratio=args.elapsed_ratio,
            signing_secret=secret,
        )
        print(json.dumps(res, indent=2))
        if args.fail_on_alert and res["payload"]["burn_alert"]:
            return 2
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
