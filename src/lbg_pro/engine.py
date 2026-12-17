"""Core integer micro-USD attribution, invoice reconciliation, CI spend gate, and signed alert payloads.

Export and usage shapes were checked on 2026-12-17 against:
- OpenAI Costs API: https://developers.openai.com/api/reference/resources/admin/subresources/organization/subresources/usage
  and the published spec https://github.com/openai/openai-openapi (GET /organization/costs)
- OpenAI cached / cache-write tokens: https://developers.openai.com/api/docs/guides/prompt-caching
- Anthropic cost report (legacy): https://platform.claude.com/docs/en/api/beta/organization/cost_report/retrieve
- Anthropic analytics cost: https://platform.claude.com/docs/en/api/beta/organization/analytics/cost/list
- Anthropic cache tokens: https://platform.claude.com/docs/en/build-with-claude/prompt-caching
- LiteLLM spend logs: https://github.com/BerriAI/litellm/blob/main/litellm/proxy/schema.prisma (LiteLLM_SpendLogs)
"""

from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import hmac
import io
import json
import math
import re
from pathlib import Path
from typing import Any, Iterator

MICRO_USD = 1_000_000
MICRO_USD_PER_CENT = 10_000
MAX_LISTED_ROWS = 20
# A date, or ISO 8601 / RFC 3339, or Go's default text "2026-12-01 23:30:00.123 -0800 PST m=+0.01".
# A zone name counts only after a numeric offset: on its own, "PST" cannot be converted reliably.
TIMESTAMP_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2})"
    r"(?:[Tt ](\d{2}(?::\d{2}){0,2})(?:(?<=:\d{2}:\d{2})[.,]\d+)?"
    r"(?: ?(?:(Z|z|UTC|GMT)|([+-]\d{2})(?::?(\d{2}))?(?: (?:[A-Z]+|[+-]\d{2,4}))?(?: m=[+-][\d.]+)?))?)?",
    re.ASCII,
)
DATED_MODEL_RE = re.compile(r"[-@](?:\d{4}-\d{2}-\d{2}|\d{8})$")

DATE_FIELDS = ("date", "start_time_iso", "usage_date_utc", "usage_date", "spend_date", "startTime", "timestamp")
MODEL_FIELDS = ("model", "line_item", "model_group")
USD_AMOUNT_FIELDS = ("amount_usd", "cost_usd", "total_cost_usd", "amount_value", "spend", "response_cost")

USAGE_DATE_FIELDS = ("timestamp", "at", "date", "startTime")
USAGE_COST_FIELDS = ("cost_usd", "spend", "response_cost")

PRICE_FIELDS = {
    "input_per_million": "input",
    "output_per_million": "output",
    "cache_read_per_million": "cache_read",
    "cache_write_per_million": "cache_write",
    "cache_write_long_per_million": "cache_write_long",
}
Prices = dict[str, dict[str, Decimal]]


class InvoiceFormatError(ValueError):
    """Raised when a billing export has an empty, malformed, or unrecognized schema."""


class UsageFormatError(ValueError):
    """Raised when a usage file cannot be read as JSON objects."""


class PriceFileError(ValueError):
    """Raised when a --prices file is missing, malformed, or ambiguous."""


class UnmeasurableError(ValueError):
    """Raised when the cost of one usage row cannot be known without guessing."""

    def __init__(self, reason: str, detail: str):
        super().__init__(detail)
        self.reason = reason


def _decimal(value: Any) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError("amount cannot be null or boolean")
    try:
        parsed = Decimal(str(value).strip())
    except InvalidOperation:
        raise ValueError(f"not a number: {value!r}") from None
    if not parsed.is_finite() or parsed.adjusted() > 15:
        raise ValueError(f"amount is not finite or out of range: {value!r}")
    return parsed


def usd_to_micro(value: float | int | str) -> int:
    return int(round(_decimal(value) * MICRO_USD))


def micro_to_usd_str(micro: int) -> str:
    whole, frac = divmod(abs(int(micro)), MICRO_USD)
    return f"{'-' if micro < 0 else ''}${whole}.{frac:06d}"


def canonical_model(name: str) -> str:
    """Reduce an invoice line item or dated variant to its model: 'gpt-4o-2024-08-06, input' -> 'gpt-4o'."""
    return DATED_MODEL_RE.sub("", name.split(",", 1)[0].strip()) or name


def _reconcile_model(name: str, provider: str | None = None) -> str:
    """Canonical model key for reconciliation; opt-in provider strips one matching LiteLLM prefix only."""
    text = name.split(",", 1)[0].strip()
    if provider:
        prefix = f"{provider.lower()}/"
        if text.lower().startswith(prefix):
            text = text[len(prefix):]
    return DATED_MODEL_RE.sub("", text) or text or name


def _model_price(model: str, prices: Prices | None, provider: str | None = None) -> dict[str, Decimal] | None:
    """Exact name wins, then dated variant of the same name; opt-in provider adds only that provider's bare name."""
    table = prices or {}
    candidates = [model, DATED_MODEL_RE.sub("", model)]
    if provider:
        candidates.append(_reconcile_model(model, provider))
    return next((table[c] for c in candidates if c in table), None)


def _parse_utc(value: Any) -> datetime | None:
    """Parse timestamp text or Unix seconds/milliseconds. Text without an offset is taken as UTC.

    Text that does not match as a whole is refused: its date part alone could be the wrong UTC day.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, tz=timezone.utc)
        match = TIMESTAMP_RE.fullmatch(str(value).strip())
        if not match:
            return None
        day, time, _, hours, minutes = match.groups()
        offset = f"{hours}:{minutes or '00'}" if hours else "+00:00"
        return datetime.fromisoformat(f"{day}T{time or '00'}{offset}").astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _utc_day(value: Any) -> str:
    parsed = _parse_utc(value)
    return parsed.strftime("%Y-%m-%d") if parsed else ""


def _first_present(raw: dict[str, Any], fields: tuple[str, ...]) -> Any:
    return next((raw[f] for f in fields if raw.get(f) is not None and str(raw[f]).strip()), None)


def _json_documents(text: str) -> Iterator[Any]:
    """Yield every JSON value in JSONL, a pretty-printed document, or several of them; arrays are flattened."""
    decoder = json.JSONDecoder()
    pos = 0
    while True:
        while pos < len(text) and text[pos].isspace():
            pos += 1
        if pos >= len(text):
            return
        try:
            obj, pos = decoder.raw_decode(text, pos)
        except json.JSONDecodeError as exc:
            raise ValueError(f"line {exc.lineno}: malformed JSON: {exc.msg}") from exc
        if isinstance(obj, list):
            yield from obj
        else:
            yield obj


def load_usage_jsonl(path: Path) -> list[dict[str, Any]]:
    try:
        events = list(_json_documents(path.read_text(encoding="utf-8-sig")))
    except (OSError, ValueError) as exc:
        raise UsageFormatError(f"cannot read usage file {path}: {exc}") from exc
    for idx, obj in enumerate(events, start=1):
        if not isinstance(obj, dict):
            raise UsageFormatError(f"usage row {idx} must be a JSON object")
    return events


def load_prices(path: Path) -> Prices:
    """Load {model: {input_per_million, output_per_million, ...}} in USD from JSON, or the same columns from CSV."""
    try:
        text = path.read_text(encoding="utf-8-sig")
        rows: list[tuple[str, dict[str, Any]]]
        if path.suffix.lower() == ".json" or text.lstrip().startswith("{"):
            table = json.loads(text, parse_float=Decimal)
            if not isinstance(table, dict) or not all(isinstance(v, dict) for v in table.values()):
                raise ValueError("expected a JSON object of {model: {price fields}}")
            rows = list(table.items())
        else:
            rows = [(str(r.pop("model", None) or ""), r) for r in csv.DictReader(io.StringIO(text))]
        prices: Prices = {}
        for raw_name, raw in rows:
            name = raw_name.strip()
            if not name or name in prices:
                raise ValueError(f"missing or duplicate model name {name!r}")
            unknown = [str(k) for k in raw if k not in PRICE_FIELDS]
            if unknown:
                raise ValueError(f"{name}: unknown price field(s) {unknown}; use {', '.join(PRICE_FIELDS)}")
            entry = {PRICE_FIELDS[k]: _decimal(v) for k, v in raw.items() if v is not None and str(v).strip()}
            if "input" not in entry or "output" not in entry:
                raise ValueError(f"{name}: input_per_million and output_per_million are required")
            if min(entry.values()) < 0:
                raise ValueError(f"{name}: prices cannot be negative")
            prices[name] = entry
        if not prices:
            raise ValueError("no prices found")
    except (OSError, ValueError, csv.Error) as exc:
        raise PriceFileError(f"cannot use price file {path}: {exc}") from exc
    return prices


def _count(raw: dict[str, Any], key: str) -> int | None:
    value = raw.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value < 0 or value % 1:
        raise UnmeasurableError("invalid_tokens", f"{key} must be a non-negative integer, got {value!r}")
    return int(value)


def _either_count(raw: dict[str, Any], first: str, second: str) -> int | None:
    a, b = _count(raw, first), _count(raw, second)
    if a and b and a != b:
        raise UnmeasurableError("invalid_tokens", f"{first}={a} and {second}={b} disagree")
    return a or b if a or b else (a if a is not None else b)


def _split_writes(total: int | None, breakdown: Any, short_key: str, long_key: str) -> tuple[int, int]:
    """Split cache-write tokens into (default lifetime, long lifetime). Without a breakdown, all are default."""
    if not isinstance(breakdown, dict) or not breakdown:
        return total or 0, 0
    short, long = _count(breakdown, short_key) or 0, _count(breakdown, long_key) or 0
    if total is not None and short + long != total:
        raise UnmeasurableError("invalid_tokens", f"cache write breakdown {short}+{long} does not equal {total}")
    return short, long


def _billable_tokens(event: dict[str, Any]) -> dict[str, int]:
    """Read flat or nested `usage` token counts into separately priced parts.

    OpenAI counts cached and cache-write tokens inside the input count; Anthropic reports them next to it.
    """
    usage = event.get("usage")
    if usage is not None and not isinstance(usage, dict):
        raise UnmeasurableError("invalid_tokens", "usage must be an object")
    fields = {**event, **(usage or {})}
    tokens_in = _either_count(fields, "input_tokens", "prompt_tokens")
    tokens_out = _either_count(fields, "output_tokens", "completion_tokens")
    if tokens_out is None and tokens_in is not None and _count(fields, "total_tokens") == tokens_in:
        tokens_out = 0  # embeddings report only prompt and total tokens
    if tokens_in is None or tokens_out is None:
        raise UnmeasurableError("missing_tokens", "row has no cost and no complete input/output token counts")

    def details(*keys: str) -> dict[str, Any]:
        return next((fields[k] for k in keys if isinstance(fields.get(k), dict)), {})

    in_details = details("input_tokens_details", "prompt_tokens_details")
    out_details = details("output_tokens_details", "completion_tokens_details")
    for kind in ("audio", "image"):
        if _count(in_details, f"{kind}_tokens") or _count(out_details, f"{kind}_tokens"):
            raise UnmeasurableError("unsupported_usage", f"{kind} tokens are not covered by text token prices")
    if _count(details("server_tool_use"), "web_search_requests"):
        raise UnmeasurableError("unsupported_usage", "web search requests are not covered by token prices")

    inside_read = _count(in_details, "cached_tokens") or 0
    inside_write = _split_writes(
        _count(in_details, "cache_write_tokens"),
        in_details.get("cache_write_tokens_details"),
        "ttl_30m_tokens",
        "ttl_12h_tokens",
    )
    beside_read = _count(fields, "cache_read_input_tokens") or 0
    beside_write = _split_writes(
        _count(fields, "cache_creation_input_tokens"),
        fields.get("cache_creation"),
        "ephemeral_5m_input_tokens",
        "ephemeral_1h_input_tokens",
    )
    inside, beside = inside_read + sum(inside_write), beside_read + sum(beside_write)
    known = {"cached_tokens", "cache_write_tokens"}, {"cache_read_input_tokens", "cache_creation_input_tokens"}
    unknown = [
        key
        for raw, names in zip((in_details, fields), known)
        for key, value in raw.items()
        if "cache" in key and key.endswith("tokens") and key not in names and value
    ]
    if unknown or (beside and (inside or fields.get("input_tokens") is None)):
        raise UnmeasurableError(
            "ambiguous_cache_tokens",
            f"cannot tell whether cache tokens are part of the input count ({unknown or 'mixed field styles'})",
        )
    if inside > tokens_in:
        raise UnmeasurableError("invalid_tokens", f"cache tokens {inside} exceed input tokens {tokens_in}")
    reasoning = max(_count(out_details, "reasoning_tokens") or 0, _count(fields, "reasoning_tokens") or 0)
    if reasoning > tokens_out:
        raise UnmeasurableError("invalid_tokens", f"reasoning tokens {reasoning} exceed output tokens {tokens_out}")
    # Anthropic sends no total. A proxy that adds one may or may not include the cache tokens next to the input.
    total, parts = _count(fields, "total_tokens"), tokens_in + tokens_out
    if total is not None and total not in (parts, parts + beside):
        raise UnmeasurableError("invalid_tokens", f"total_tokens {total} is not input {tokens_in} + output {tokens_out}")
    return {
        "input": tokens_in - inside,
        "output": tokens_out,
        "cache_read": inside_read + beside_read,
        "cache_write": inside_write[0] + beside_write[0],
        "cache_write_long": inside_write[1] + beside_write[1],
    }


def compute_event_cost_micro(event: dict[str, Any], prices: Prices | None = None, provider: str | None = None) -> int:
    """Return the row's recorded cost, or tokens times the supplied prices. Never guesses: raises UnmeasurableError."""
    for field in ("cost_micro_usd", *USAGE_COST_FIELDS):
        if event.get(field) is None:
            continue
        try:
            parsed = _decimal(event[field])
        except ValueError as exc:
            raise UnmeasurableError("invalid_cost", f"{field}: {exc}") from exc
        if parsed < 0:
            raise UnmeasurableError("negative_cost", f"{field} is negative: {event[field]!r}")
        if field != "cost_micro_usd":
            return int(round(parsed * MICRO_USD))
        if parsed % 1:
            raise UnmeasurableError("invalid_cost", f"cost_micro_usd must be an integer, got {event[field]!r}")
        return int(parsed)

    tokens = _billable_tokens(event)
    model = str(event.get("model") or "").strip()
    price = _model_price(model, prices, provider)
    if price is None:
        raise UnmeasurableError("unpriced_model", f"no recorded cost and no price supplied for model {model!r}")
    missing = [part for part, count in tokens.items() if count and part not in price]
    if missing:
        raise UnmeasurableError("unpriced_cache_tokens", f"no {' or '.join(missing)} price supplied for {model!r}")
    # USD per million tokens is the same number as micro-USD per token.
    return int(round(sum((count * price[part] for part, count in tokens.items() if count), Decimal(0))))


def _has_tokens(event: dict[str, Any]) -> bool:
    nested = event.get("usage")
    sources = (event, nested if isinstance(nested, dict) else {})
    names = ("input_tokens", "prompt_tokens", "output_tokens", "completion_tokens", "total_tokens")
    return any(raw.get(name) for raw in sources for name in names)


def _measure(
    events: list[dict[str, Any]], prices: Prices | None, *, need_date: bool = False, cycle_prefix: str = "",
    provider: str | None = None
) -> tuple[list[tuple[dict[str, Any], str, int]], dict[str, Any]]:
    """Cost every row in scope. Returns (event, UTC day, micro-USD) rows and a report on what could not be measured."""
    rows: list[tuple[dict[str, Any], str, int]] = []
    failures: list[dict[str, Any]] = []
    for idx, event in enumerate(events, start=1):
        when = _first_present(event, USAGE_DATE_FIELDS)
        day = _utc_day(when)
        if cycle_prefix and day and not day.startswith(cycle_prefix):
            continue
        try:
            if (need_date or cycle_prefix) and not day:
                problem = "no date" if when is None else f"cannot read {when!r} as a date"
                raise UnmeasurableError("missing_date", f"{problem} in {', '.join(USAGE_DATE_FIELDS)}")
            rows.append((event, day, compute_event_cost_micro(event, prices, provider)))
        except UnmeasurableError as exc:
            model = str(event.get("model") or "unknown")
            failures.append({"row": idx, "model": model, "reason": exc.reason, "detail": str(exc)})
    why = None
    if failures:
        why = f"{len(failures)} of {len(failures) + len(rows)} usage rows could not be measured"
    elif not rows:
        why = "no usage rows to measure"
    return rows, {
        "measured": why is None,
        "not_measured_reason": why,
        "unmeasured_rows": len(failures),
        "unpriced_models": sorted({f["model"] for f in failures if f["reason"] == "unpriced_model"}),
        "unmeasured": failures[:MAX_LISTED_ROWS],
        "zero_cost_rows_with_tokens": sum(1 for event, _, cost in rows if cost == 0 and _has_tokens(event)),
    }


def attribute_usage(
    events: list[dict[str, Any]], *, cycle_prefix: str = "", prices: Prices | None = None
) -> dict[str, Any]:
    by_team: dict[str, int] = {}
    by_project: dict[str, int] = {}
    by_model: dict[str, int] = {}
    total_micro = 0
    rows, report = _measure(events, prices, cycle_prefix=cycle_prefix)
    for ev, _, cost in rows:
        team = str(ev.get("team") or ev.get("team_id") or "unassigned")
        proj = str(ev.get("project") or "default")
        model = str(ev.get("model") or "unknown")
        by_team[team] = by_team.get(team, 0) + cost
        by_project[proj] = by_project.get(proj, 0) + cost
        by_model[model] = by_model.get(model, 0) + cost
        total_micro += cost
    return {
        "events_counted": len(rows),
        "total_micro_usd": total_micro,
        "total_usd": micro_to_usd_str(total_micro),
        "by_team_micro_usd": dict(sorted(by_team.items())),
        "by_project_micro_usd": dict(sorted(by_project.items())),
        "by_model_micro_usd": dict(sorted(by_model.items())),
        **report,
    }


def _require_usd(currency: Any, where: str) -> None:
    if currency is not None and str(currency).strip().lower() not in ("", "usd"):
        raise InvoiceFormatError(f"{where}: currency {currency!r} is not supported, only USD")


def _billed_micro(amount: Any, unit_micro: int, where: str) -> int:
    try:
        return int(round(_decimal(amount) * unit_micro))
    except ValueError as exc:
        raise InvoiceFormatError(f"{where}: invalid amount {amount!r}") from exc


def _bucket_day(raw: dict[str, Any], start_key: str, end_key: str, where: str) -> str:
    start, end = _parse_utc(raw.get(start_key)), _parse_utc(raw.get(end_key))
    if start is None or end is None:
        raise InvoiceFormatError(f"{where}: missing or invalid {start_key}/{end_key}")
    if end - start > timedelta(days=1):
        raise InvoiceFormatError(f"{where}: covers more than one day; request daily buckets (1d)")
    return start.strftime("%Y-%m-%d")


def _record(day: str, label: Any, model: Any, billed_micro: int, where: str, group_hint: str) -> dict[str, Any]:
    name = str(model or label or "").strip()
    if not name:
        raise InvoiceFormatError(f"{where}: cost is not broken down by model; request it with {group_hint}")
    return {
        "date": day,
        "model": canonical_model(name),
        "line_item": str(label or name).strip(),
        "billed_micro_usd": billed_micro,
    }


def _extract_page_item(item: Any, where: str) -> list[dict[str, Any]]:
    """Read one `data[]` entry: an OpenAI or Anthropic daily bucket, an Anthropic analytics row, or a flat row."""
    if not isinstance(item, dict):
        raise InvoiceFormatError(f"{where}: expected JSON object")
    if isinstance(item.get("group"), dict) and isinstance(item.get("cost"), dict):
        group, cost = item["group"], item["cost"]
        day = _bucket_day(item, "starting_at", "ending_at", where)
        _require_usd(cost.get("currency"), where)
        billed = _billed_micro(cost.get("amount"), MICRO_USD_PER_CENT, where)
        hint = "group_by[]=model and group_by[]=cost_type"
        return [_record(day, group.get("model") or group.get("cost_type"), None, billed, where, hint)]
    if not isinstance(item.get("results"), list):
        return [_extract_billing_record(item, where=where)]

    anthropic = "starting_at" in item
    day = _bucket_day(item, *(("starting_at", "ending_at") if anthropic else ("start_time", "end_time")), where)
    records = []
    for idx, result in enumerate(item["results"], start=1):
        spot = f"{where} result {idx}"
        if not isinstance(result, dict) or "amount" not in result:
            raise InvoiceFormatError(f"{spot}: missing cost amount (is this a usage export instead of a cost export?)")
        amount = result["amount"]
        if anthropic:  # decimal string in cents
            _require_usd(result.get("currency"), spot)
            billed = _billed_micro(amount, MICRO_USD_PER_CENT, spot)
            label, hint = result.get("description"), "group_by[]=description"
        else:  # {"value": dollars, "currency": "usd"}
            if not isinstance(amount, dict):
                raise InvoiceFormatError(f"{spot}: amount must be an object with value and currency")
            _require_usd(amount.get("currency"), spot)
            billed = _billed_micro(amount.get("value"), MICRO_USD, spot)
            label, hint = result.get("line_item"), "group_by=line_item"
        records.append(_record(day, label, result.get("model"), billed, spot, hint))
    return records


def _extract_billing_record(raw: dict[str, Any], *, where: str) -> dict[str, Any]:
    day_raw = _first_present(raw, (*DATE_FIELDS, "start_time"))
    if day_raw is None:
        raise InvoiceFormatError(f"{where}: missing recognized date field (expected one of {', '.join(DATE_FIELDS)})")
    day = _utc_day(day_raw)
    if not day:
        raise InvoiceFormatError(f"{where}: cannot read {day_raw!r} as a date")

    model = _first_present(raw, MODEL_FIELDS)
    if model is None:
        raise InvoiceFormatError(
            f"{where}: missing recognized model/line_item field (expected one of {', '.join(MODEL_FIELDS)})"
        )
    _require_usd(_first_present(raw, ("currency", "amount_currency")), where)

    amount = raw.get("amount")
    usd_field = next((f for f in USD_AMOUNT_FIELDS if f in raw), None)
    if raw.get("cost_micro_usd") is not None and str(raw["cost_micro_usd"]).strip():
        billed = _billed_micro(raw["cost_micro_usd"], 1, where)
        if str(billed) != str(raw["cost_micro_usd"]).strip():
            raise InvoiceFormatError(f"{where}: invalid integer cost_micro_usd {raw['cost_micro_usd']!r}")
    elif usd_field:
        billed = _billed_micro(raw[usd_field], MICRO_USD, where)
    elif isinstance(amount, dict) and "value" in amount:
        _require_usd(amount.get("currency"), where)
        billed = _billed_micro(amount["value"], MICRO_USD, where)
    else:
        raise InvoiceFormatError(
            f"{where}: missing recognized cost column (expected one of {', '.join(USD_AMOUNT_FIELDS)} or cost_micro_usd)"
        )
    return _record(day, raw.get("line_item"), model, billed, where, "a model column")


def load_billing_export(invoice_path: Path) -> list[dict[str, Any]]:
    try:
        content = invoice_path.read_text(encoding="utf-8-sig")
    except (OSError, ValueError) as exc:
        raise InvoiceFormatError(f"cannot read invoice file {invoice_path}: {exc}") from exc
    if not content.strip():
        raise InvoiceFormatError("billing export file is empty")

    records: list[dict[str, Any]] = []
    if invoice_path.suffix.lower() in {".json", ".jsonl", ".ndjson"} or content.lstrip()[0] in "{[":
        try:
            documents = list(_json_documents(content))
        except ValueError as exc:
            raise InvoiceFormatError(str(exc)) from exc
        more_pages = False
        for idx, doc in enumerate(documents, start=1):
            if isinstance(doc, dict) and isinstance(doc.get("data"), list):
                more_pages = bool(doc.get("has_more"))
                for sub_idx, item in enumerate(doc["data"], start=1):
                    records.extend(_extract_page_item(item, f"document {idx} item {sub_idx}"))
            else:
                records.extend(_extract_page_item(doc, f"row {idx}"))
        if more_pages:
            raise InvoiceFormatError("export is incomplete: the last page has has_more=true; append the remaining pages")
    else:
        try:
            rows = list(csv.DictReader(io.StringIO(content)))
        except csv.Error as exc:
            raise InvoiceFormatError(f"malformed CSV: {exc}") from exc
        for idx, row in enumerate(rows, start=1):
            if None in row and row[None]:
                raise InvoiceFormatError(f"row {idx}: extra unmapped CSV columns detected")
            if not any(str(v or "").strip() for v in row.values()):
                continue
            records.append(_extract_billing_record(row, where=f"row {idx}"))

    if not records:
        raise InvoiceFormatError("billing export contains zero data rows")
    return records


def reconcile_invoice(
    usage_events: list[dict[str, Any]],
    invoice_path: Path,
    *,
    tolerance_bps: int = 200,
    prices: Prices | None = None,
    provider: str | None = None,
) -> dict[str, Any]:
    if not 0 <= tolerance_bps < 10_000:
        raise ValueError("tolerance_bps must be between 0 and 9999 (10000 would accept any difference)")
    billing_rows = load_billing_export(invoice_path)
    if provider is not None and provider not in ("openai", "anthropic"):
        raise ValueError("provider must be 'openai' or 'anthropic'")
    usage_rows, report = _measure(usage_events, prices, need_date=True, provider=provider)

    recorded: dict[tuple[str, str], int] = {}
    billed: dict[tuple[str, str], int] = {}
    usage_models: dict[tuple[str, str], set[str]] = {}
    line_items: dict[tuple[str, str], set[str]] = {}
    for ev, day, cost in usage_rows:
        name = str(ev.get("model") or "unknown").strip()
        key = (day, _reconcile_model(name, provider))
        recorded[key] = recorded.get(key, 0) + cost
        usage_models.setdefault(key, set()).add(name)
    for item in billing_rows:
        key = (item["date"], item["model"])
        billed[key] = billed.get(key, 0) + item["billed_micro_usd"]
        line_items.setdefault(key, set()).add(item["line_item"])

    discrepancies: list[dict[str, Any]] = []
    total_recorded = sum(recorded.values())
    total_billed = sum(billed.values())
    for key in sorted(set(recorded) | set(billed)):
        rec, bil = recorded.get(key, 0), billed.get(key, 0)
        drift_bps = abs(bil - rec) * 10_000 // max(bil, rec, 1)
        if drift_bps > tolerance_bps:
            discrepancies.append(
                {
                    "date": key[0],
                    "model": key[1],
                    "recorded_micro_usd": rec,
                    "billed_micro_usd": bil,
                    "delta_micro_usd": bil - rec,
                    "drift_bps": drift_bps,
                    "invoice_line_items": sorted(line_items.get(key, ())),
                    "usage_models": sorted(usage_models.get(key, ())),
                }
            )
    return {
        "matched": report["measured"] and not discrepancies,
        "invoice_rows_parsed": len(billing_rows),
        "total_recorded_micro_usd": total_recorded,
        "total_billed_micro_usd": total_billed,
        "net_delta_micro_usd": total_billed - total_recorded,
        "discrepancy_count": len(discrepancies),
        "discrepancies": discrepancies,
        **report,
    }


def evaluate_ci_gate(
    events: list[dict[str, Any]],
    *,
    max_run_usd: float,
    baseline_usd: float | None = None,
    max_regression_pct: float = 15.0,
    prices: Prices | None = None,
) -> dict[str, Any]:
    """Compare run spend with the limits. `passed` is never true when any row could not be measured."""
    cap_micro = usd_to_micro(max_run_usd)
    base_micro = None if baseline_usd is None else usd_to_micro(baseline_usd)
    if base_micro is not None and base_micro <= 0:
        raise ValueError("baseline must be greater than $0; omit it to skip the regression check")
    if not math.isfinite(max_regression_pct):
        raise ValueError("max_regression_pct must be a finite number")

    attr = attribute_usage(events, prices=prices)
    actual_micro = int(attr["total_micro_usd"])
    reasons: list[str] = []
    if actual_micro > cap_micro:
        reasons.append(f"run spend {micro_to_usd_str(actual_micro)} exceeded hard cap {micro_to_usd_str(cap_micro)}")
    reg_pct: float | None = None
    if base_micro is not None:
        exact_pct = (actual_micro - base_micro) / base_micro * 100.0
        reg_pct = round(exact_pct, 2)
        if exact_pct > max_regression_pct:
            reasons.append(
                f"spend regressed +{reg_pct:.2f}% vs baseline {micro_to_usd_str(base_micro)} (limit +{max_regression_pct:.2f}%)"
            )
    measured = bool(attr["measured"])
    passed = measured and not reasons
    status = "FAIL (NOT MEASURED)" if not measured else "PASS" if passed else "FAIL"
    md_lines = [
        "### LLM Budget Guard Pro — CI Spend Gate",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Status | {status} |",
        f"| {'Run Spend' if measured else 'Measured Part Of Run Spend'} | {micro_to_usd_str(actual_micro)} |",
        f"| Hard Ceiling | {micro_to_usd_str(cap_micro)} |",
    ]
    if reg_pct is not None:
        md_lines.append(f"| vs Baseline | {reg_pct:+.2f}% |")
    for r in reasons:
        md_lines.append(f"\n- Violation: {r}")
    if not measured:
        md_lines.append(f"\n- Not measured: {attr['not_measured_reason']}")
        md_lines.extend(
            f"  - row {f['row']} ({f['model']}): {f['reason']}: {f['detail']}" for f in attr["unmeasured"]
        )
    if attr["zero_cost_rows_with_tokens"]:
        md_lines.append(f"\n- Check: {attr['zero_cost_rows_with_tokens']} row(s) have tokens but count as $0")
    return {
        "passed": passed,
        "measured": measured,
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
    if not 0 < elapsed_ratio <= 1:
        raise ValueError(f"elapsed_ratio must be in (0, 1], got {elapsed_ratio}")
    if spent_micro_usd < 0 or budget_micro_usd < 0:
        raise ValueError("spent and budget cannot be negative")
    projected = int(round(spent_micro_usd / Decimal(str(elapsed_ratio))))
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
