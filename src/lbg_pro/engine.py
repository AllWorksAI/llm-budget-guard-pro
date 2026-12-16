"""Core integer micro-USD attribution, CSV/JSONL invoice reconciliation, CI spend gate, and signed alerts."""

from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import math
import re
from pathlib import Path
from typing import Any

MICRO_USD = 1_000_000
DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")

DEFAULT_PRICING_MICRO_PER_1K: dict[str, tuple[int, int]] = {
    "gpt-4o": (2500, 10000),
    "gpt-4o-mini": (150, 600),
    "claude-3-5-sonnet": (3000, 15000),
    "claude-3-5-haiku": (800, 4000),
}

DATE_FIELDS = ("date", "start_time_iso", "usage_date_utc", "usage_date", "spend_date", "startTime", "timestamp")
MODEL_FIELDS = ("model", "line_item", "model_group")
USD_AMOUNT_FIELDS = ("amount_usd", "cost_usd", "total_cost_usd", "amount_value", "spend", "response_cost")


class InvoiceFormatError(ValueError):
    """Raised when a billing export has an empty, malformed, or unrecognized schema."""


def usd_to_micro(value: float | int | str) -> int:
    if isinstance(value, bool) or value is None:
        raise ValueError("USD amount cannot be null or boolean")
    text = str(value).strip()
    if not text:
        raise ValueError("USD amount cannot be empty")
    parsed = float(text)
    if not math.isfinite(parsed):
        raise ValueError(f"USD amount is not finite: {value!r}")
    return int(round(parsed * MICRO_USD))


def micro_to_usd_str(micro: int) -> str:
    sign = "-" if micro < 0 else ""
    val = abs(int(micro))
    return f"{sign}${val / MICRO_USD:.4f}"


def compute_event_cost_micro(event: dict[str, Any]) -> int:
    if "cost_micro_usd" in event and event["cost_micro_usd"] is not None:
        return int(event["cost_micro_usd"])
    if "cost_usd" in event and event["cost_usd"] is not None:
        return usd_to_micro(event["cost_usd"])
    model = str(event.get("model") or "").strip()
    in_rate, out_rate = DEFAULT_PRICING_MICRO_PER_1K.get(model, (1000, 3000))
    in_tok = int(event.get("input_tokens") or event.get("prompt_tokens") or 0)
    out_tok = int(event.get("output_tokens") or event.get("completion_tokens") or 0)
    return (in_tok * in_rate + out_tok * out_rate) // 1000


def load_usage_jsonl(path: Path) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for idx, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        obj = json.loads(stripped)
        if not isinstance(obj, dict):
            raise ValueError(f"usage JSONL line {idx} must be a JSON object")
        events.append(obj)
    return events


def attribute_usage(events: list[dict[str, Any]], *, cycle_prefix: str = "") -> dict[str, Any]:
    by_team: dict[str, int] = {}
    by_project: dict[str, int] = {}
    by_model: dict[str, int] = {}
    total_micro = 0
    counted = 0
    for ev in events:
        ts = str(ev.get("timestamp") or ev.get("at") or "")
        if cycle_prefix and not ts.startswith(cycle_prefix):
            continue
        cost = compute_event_cost_micro(ev)
        team = str(ev.get("team") or "unassigned")
        proj = str(ev.get("project") or "default")
        model = str(ev.get("model") or "unknown")
        by_team[team] = by_team.get(team, 0) + cost
        by_project[proj] = by_project.get(proj, 0) + cost
        by_model[model] = by_model.get(model, 0) + cost
        total_micro += cost
        counted += 1
    return {
        "events_counted": counted,
        "total_micro_usd": total_micro,
        "total_usd": micro_to_usd_str(total_micro),
        "by_team_micro_usd": dict(sorted(by_team.items())),
        "by_project_micro_usd": dict(sorted(by_project.items())),
        "by_model_micro_usd": dict(sorted(by_model.items())),
    }


def _extract_billing_record(raw: dict[str, Any], *, row_num: int) -> dict[str, Any]:
    day_raw = ""
    for field in DATE_FIELDS:
        val = raw.get(field)
        if val is not None and str(val).strip():
            day_raw = str(val).strip()
            break
    if not day_raw:
        if isinstance(raw.get("start_time"), (int, float)) and not isinstance(raw.get("start_time"), bool):
            from datetime import datetime, timezone

            day_raw = datetime.fromtimestamp(float(raw["start_time"]), tz=timezone.utc).strftime("%Y-%m-%d")
        else:
            raise InvoiceFormatError(
                f"row {row_num}: missing recognized date field (expected one of {', '.join(DATE_FIELDS)})"
            )
    day = day_raw[:10]
    if not DATE_PREFIX_RE.match(day):
        raise InvoiceFormatError(f"row {row_num}: invalid ISO date prefix {day_raw!r}")

    model = ""
    for field in MODEL_FIELDS:
        val = raw.get(field)
        if val is not None and str(val).strip():
            model = str(val).strip()
            break
    if not model:
        raise InvoiceFormatError(
            f"row {row_num}: missing recognized model/line_item field (expected one of {', '.join(MODEL_FIELDS)})"
        )

    billed_micro: int | None = None
    if raw.get("cost_micro_usd") is not None and str(raw.get("cost_micro_usd")).strip() != "":
        try:
            val_int = int(str(raw["cost_micro_usd"]).strip())
        except ValueError as exc:
            raise InvoiceFormatError(f"row {row_num}: invalid integer cost_micro_usd {raw['cost_micro_usd']!r}") from exc
        billed_micro = val_int
    else:
        found_amount: Any = None
        has_amount_key = False
        for field in USD_AMOUNT_FIELDS:
            if field in raw:
                has_amount_key = True
                found_amount = raw.get(field)
                break
        if not has_amount_key and isinstance(raw.get("amount"), dict) and "value" in raw["amount"]:
            has_amount_key = True
            found_amount = raw["amount"].get("value")
        if not has_amount_key:
            raise InvoiceFormatError(
                f"row {row_num}: missing recognized cost column (expected one of {', '.join(USD_AMOUNT_FIELDS)} or cost_micro_usd)"
            )
        try:
            billed_micro = usd_to_micro(found_amount)
        except (TypeError, ValueError) as exc:
            raise InvoiceFormatError(f"row {row_num}: invalid USD amount {found_amount!r}") from exc

    return {"date": day, "model": model, "billed_micro_usd": billed_micro}


def load_billing_export(invoice_path: Path) -> list[dict[str, Any]]:
    if not invoice_path.is_file():
        raise InvoiceFormatError(f"invoice file not found: {invoice_path}")
    content = invoice_path.read_text(encoding="utf-8-sig")
    non_empty_lines = [ln for ln in content.splitlines() if ln.strip()]
    if not non_empty_lines:
        raise InvoiceFormatError("billing export file is empty")

    suffix = invoice_path.suffix.lower()
    is_jsonl = suffix in {".jsonl", ".ndjson"} or non_empty_lines[0].lstrip().startswith("{")

    records: list[dict[str, Any]] = []
    if is_jsonl:
        for idx, line in enumerate(non_empty_lines, start=1):
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                raise InvoiceFormatError(f"line {idx}: malformed JSONL billing row: {exc.msg}") from exc
            if not isinstance(obj, dict):
                raise InvoiceFormatError(f"line {idx}: JSONL billing row must be a JSON object")
            if obj.get("object") == "page" and isinstance(obj.get("data"), list):
                for sub_idx, item in enumerate(obj["data"], start=1):
                    if not isinstance(item, dict):
                        raise InvoiceFormatError(f"line {idx} item {sub_idx}: expected JSON object")
                    records.append(_extract_billing_record(item, row_num=sub_idx))
            else:
                records.append(_extract_billing_record(obj, row_num=idx))
    else:
        reader = csv.DictReader(io.StringIO(content))
        if not reader.fieldnames:
            raise InvoiceFormatError("CSV billing export is missing header fieldnames")
        for idx, row in enumerate(reader, start=1):
            if None in row and row[None]:
                raise InvoiceFormatError(f"row {idx}: extra unmapped CSV columns detected")
            if not any(str(v or "").strip() for v in row.values()):
                continue
            records.append(_extract_billing_record(row, row_num=idx))

    if not records:
        raise InvoiceFormatError("billing export contains zero data rows")
    return records


def reconcile_invoice(
    usage_events: list[dict[str, Any]],
    invoice_path: Path,
    *,
    tolerance_bps: int = 200,
) -> dict[str, Any]:
    billing_rows = load_billing_export(invoice_path)

    recorded_by_day_model: dict[tuple[str, str], int] = {}
    for ev in usage_events:
        day = str(ev.get("timestamp") or ev.get("date") or "")[:10]
        model = str(ev.get("model") or "unknown").strip()
        key = (day, model)
        recorded_by_day_model[key] = recorded_by_day_model.get(key, 0) + compute_event_cost_micro(ev)

    billed_by_day_model: dict[tuple[str, str], int] = {}
    for item in billing_rows:
        key = (item["date"], item["model"])
        billed_by_day_model[key] = billed_by_day_model.get(key, 0) + int(item["billed_micro_usd"])

    all_keys = sorted(set(recorded_by_day_model) | set(billed_by_day_model))
    discrepancies: list[dict[str, Any]] = []
    total_recorded = sum(recorded_by_day_model.values())
    total_billed = sum(billed_by_day_model.values())
    for day, model in all_keys:
        rec = recorded_by_day_model.get((day, model), 0)
        bil = billed_by_day_model.get((day, model), 0)
        diff = bil - rec
        base = max(bil, rec, 1)
        drift_bps = abs(diff) * 10_000 // base
        if drift_bps > tolerance_bps:
            discrepancies.append(
                {
                    "date": day,
                    "model": model,
                    "recorded_micro_usd": rec,
                    "billed_micro_usd": bil,
                    "delta_micro_usd": diff,
                    "drift_bps": drift_bps,
                }
            )
    return {
        "matched": len(discrepancies) == 0,
        "invoice_rows_parsed": len(billing_rows),
        "total_recorded_micro_usd": total_recorded,
        "total_billed_micro_usd": total_billed,
        "net_delta_micro_usd": total_billed - total_recorded,
        "discrepancy_count": len(discrepancies),
        "discrepancies": discrepancies,
    }


def evaluate_ci_gate(
    events: list[dict[str, Any]],
    *,
    max_run_usd: float,
    baseline_usd: float | None = None,
    max_regression_pct: float = 15.0,
) -> dict[str, Any]:
    attr = attribute_usage(events)
    actual_micro = int(attr["total_micro_usd"])
    cap_micro = usd_to_micro(max_run_usd)
    reasons: list[str] = []
    if actual_micro > cap_micro:
        reasons.append(f"run spend {micro_to_usd_str(actual_micro)} exceeded hard cap {micro_to_usd_str(cap_micro)}")
    reg_pct: float | None = None
    if baseline_usd is not None and baseline_usd > 0:
        base_micro = usd_to_micro(baseline_usd)
        reg_pct = round(((actual_micro - base_micro) / base_micro) * 100.0, 2)
        if reg_pct > max_regression_pct:
            reasons.append(
                f"spend regressed +{reg_pct:.2f}% vs baseline {micro_to_usd_str(base_micro)} (limit +{max_regression_pct:.2f}%)"
            )
    passed = len(reasons) == 0
    md_lines = [
        "### LLM Budget Guard Pro — CI Spend Gate",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Status | {'PASS' if passed else 'FAIL'} |",
        f"| Run Spend | {micro_to_usd_str(actual_micro)} |",
        f"| Hard Ceiling | {micro_to_usd_str(cap_micro)} |",
    ]
    if reg_pct is not None:
        md_lines.append(f"| vs Baseline | {reg_pct:+.2f}% |")
    for r in reasons:
        md_lines.append(f"\n- Violation: {r}")
    return {
        "passed": passed,
        "actual_micro_usd": actual_micro,
        "cap_micro_usd": cap_micro,
        "regression_pct": reg_pct,
        "reasons": reasons,
        "markdown_summary": "\n".join(md_lines),
    }


def build_signed_burn_alert(
    *,
    team: str,
    spent_micro_usd: int,
    budget_micro_usd: int,
    elapsed_ratio: float,
    signing_secret: str,
) -> dict[str, Any]:
    if not signing_secret:
        raise ValueError("signing_secret is required to sign burn-rate alert payload")
    projected = int(round(spent_micro_usd / max(elapsed_ratio, 0.01)))
    over_budget = projected > budget_micro_usd
    body_obj = {
        "team": team,
        "spent_micro_usd": int(spent_micro_usd),
        "budget_micro_usd": int(budget_micro_usd),
        "projected_micro_usd": projected,
        "burn_alert": over_budget,
    }
    canonical = json.dumps(body_obj, sort_keys=True, separators=(",", ":"))
    sig = hmac.new(signing_secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    return {"payload": body_obj, "canonical_json": canonical, "signature_sha256": sig}
