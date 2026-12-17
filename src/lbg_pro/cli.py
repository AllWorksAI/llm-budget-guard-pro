"""Command-line interface for LLM Budget Guard Pro."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
from typing import NoReturn

from . import engine

EXIT_CODES = """exit codes:
  0  ok: measured, within limits, invoice matched
  1  ci-gate: spend limit or regression limit exceeded
  2  reconcile: discrepancies found; alert-payload --fail-on-alert: projected over budget
  3  bad input: arguments, missing or malformed file, unrecognised export, unknown team
  4  could not measure: no usage rows, or rows whose cost cannot be known"""


class _Parser(argparse.ArgumentParser):
    """argparse exits 2 on bad arguments, which would read as 'discrepancies found'. Use 3 instead."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(3, f"{self.prog}: error: {message}\n")


def _cycle(text: str) -> str:
    """A shorter prefix such as 2026-1 would silently select October to December."""
    if not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", text):
        raise argparse.ArgumentTypeError(f"must be YYYY-MM with a month from 01 to 12, got {text!r}")
    return text


def _fail(code: int, error: str, detail: str) -> int:
    print(json.dumps({"ok": False, "error": error, "detail": detail}), file=sys.stderr)
    return code


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(
        prog="lbg-pro",
        description="LLM Budget Guard Pro CLI",
        epilog=EXIT_CODES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_attr = sub.add_parser("attribute", help="Attribute JSONL usage across teams, projects, and models")
    p_attr.add_argument("--usage", required=True, type=Path)
    p_attr.add_argument("--cycle", type=_cycle, help="Only count this UTC month, YYYY-MM")

    p_rec = sub.add_parser("reconcile", help="Reconcile JSONL usage against a provider cost export (JSON, JSONL or CSV)")
    p_rec.add_argument("--usage", required=True, type=Path)
    p_rec.add_argument("--invoice", required=True, type=Path)
    p_rec.add_argument("--tolerance-bps", type=int, default=200)
    p_rec.add_argument(
        "--provider",
        choices=("openai", "anthropic"),
        default=None,
        help="Strip one leading <provider>/ prefix from usage model names only (bill models stay as-is)",
    )

    p_ci = sub.add_parser("ci-gate", help="Enforce CI eval spend ceiling and regression limit")
    p_ci.add_argument("--usage", required=True, type=Path)
    p_ci.add_argument("--max-usd", required=True, type=float)
    p_ci.add_argument("--baseline-usd", type=float, default=None)
    p_ci.add_argument("--max-regression-pct", type=float, default=15.0)

    p_alert = sub.add_parser("alert-payload", help="Print an HMAC-SHA256 signed burn-rate JSON payload (sends nothing)")
    p_alert.add_argument("--team", required=True, help="Team identifier (or 'all' when aggregating --usage)")
    spend_group = p_alert.add_mutually_exclusive_group(required=True)
    spend_group.add_argument("--spent-usd", type=float, default=None, help="Explicit spent USD for the cycle")
    spend_group.add_argument("--usage", type=Path, default=None, help="Compute spent USD from usage JSONL")
    p_alert.add_argument("--cycle", type=_cycle, help="Only count this UTC month, YYYY-MM, when --usage is supplied")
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

    for p in (p_attr, p_rec, p_ci, p_alert):
        p.add_argument(
            "--prices",
            type=Path,
            default=None,
            help="JSON or CSV with USD prices per million tokens, for usage rows that carry no cost",
        )

    args = parser.parse_args(argv)
    try:
        return _run(args)
    except engine.UsageFormatError as exc:
        return _fail(3, "usage_file_error", str(exc))
    except engine.PriceFileError as exc:
        return _fail(3, "price_file_error", str(exc))
    except engine.InvoiceFormatError as exc:
        return _fail(3, "invoice_format_error", str(exc))
    except ValueError as exc:
        return _fail(3, "invalid_argument", str(exc))


def _run(args: argparse.Namespace) -> int:
    prices = engine.load_prices(args.prices) if args.prices else None
    if args.cmd == "attribute":
        res = engine.attribute_usage(engine.load_usage_jsonl(args.usage), cycle_prefix=args.cycle or "", prices=prices)
        print(json.dumps(res, indent=2))
        return 0 if res["measured"] else 4

    if args.cmd == "reconcile":
        res = engine.reconcile_invoice(
            engine.load_usage_jsonl(args.usage), args.invoice,
            tolerance_bps=args.tolerance_bps, prices=prices, provider=args.provider
        )
        print(json.dumps(res, indent=2))
        if not res["measured"]:
            return 4
        return 0 if res["matched"] else 2

    if args.cmd == "ci-gate":
        res = engine.evaluate_ci_gate(
            engine.load_usage_jsonl(args.usage),
            max_run_usd=args.max_usd,
            baseline_usd=args.baseline_usd,
            max_regression_pct=args.max_regression_pct,
            prices=prices,
        )
        print(res["markdown_summary"])
        if not res["measured"]:
            return 4
        return 0 if res["passed"] else 1

    if args.cmd == "alert-payload":
        secret = (args.secret or os.environ.get("LBG_ALERT_SECRET") or "").strip()
        if not secret:
            return _fail(3, "missing_signing_secret", "Pass --secret or set LBG_ALERT_SECRET")
        if args.usage is not None:
            attr = engine.attribute_usage(
                engine.load_usage_jsonl(args.usage), cycle_prefix=args.cycle or "", prices=prices
            )
            by_team = attr["by_team_micro_usd"]
            if not attr["measured"]:
                detail = [attr["not_measured_reason"], *(f"row {f['row']}: {f['detail']}" for f in attr["unmeasured"])]
                return _fail(4, "usage_not_measured", "; ".join(detail))
            if args.team != "all" and args.team not in by_team:
                return _fail(3, "unknown_team", f"team {args.team!r} is not in the usage; found: {', '.join(by_team)}")
            spent_micro = attr["total_micro_usd"] if args.team == "all" else by_team[args.team]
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
