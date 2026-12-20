# LLM Budget Guard Pro

**Free and open source (MIT).** An offline command-line tool that answers two questions from files you already have:

- **Who spent it?** Attribute LLM spend in your usage log to teams, projects and models.
- **Does the bill agree with our log?** Compare the log with a provider cost export, per UTC day and model.

It also has a CI check that fails when a run costs too much, or when its cost cannot be established.
It makes no network calls, needs no account, and has no dependencies beyond Python 3.10+.

**Use something else to enforce budgets.** This tool reads files after the fact and cannot stop a request.
To block spend, use [LiteLLM proxy budgets](https://docs.litellm.ai/docs/proxy/users) or your provider's own limits.

## Team deployment pilot (planned, not for sale yet)

The CLI is free and MIT-licensed. For a small number of teams we are validating a separate, fixed-scope paid
**Team Deployment Pilot** ($299 one-time, planned — no instant checkout): help reconciling one real provider
billing export, adding one custom usage/invoice adapter, and wiring one pull-request spend gate, with 30 days
of email support for that integration.

If you have tried the free CLI and want to discuss a pilot, email
[content@allworksai.com](mailto:content@allworksai.com?subject=Team%20Deployment%20Pilot%20Interest%3A%20LLM%20Budget%20Guard)
with the subject `Team Deployment Pilot Interest: LLM Budget Guard`. This is an interest discussion, not an
order; nothing is charged. Do not send API keys or real billing exports until we agree how they will be handled.

## Quickstart

Requires Python 3.10+. Clone the pinned release, install it in a virtual environment, and stay in the repository folder: the examples below read files from `examples/`. All example data is synthetic: the models, prices and amounts are made up.

Zero-git install from the release wheel (checksums in `SHA256SUMS.txt` on the [v0.5.0 release](https://github.com/AllWorksAI/llm-budget-guard-pro/releases/tag/v0.5.0)):

```bash
pip install https://github.com/AllWorksAI/llm-budget-guard-pro/releases/download/v0.5.0/llm_budget_guard_pro-0.5.0-py3-none-any.whl
lbg-pro --help
```

Or clone the immutable release tag to run the synthetic examples:

```bash
git clone --depth 1 --branch v0.5.0 https://github.com/AllWorksAI/llm-budget-guard-pro.git
cd llm-budget-guard-pro
python3 -m venv .venv && . .venv/bin/activate
pip install .
```

You can also run the package without cloning (the examples are in the repository):

```bash
pip install git+https://github.com/AllWorksAI/llm-budget-guard-pro.git@v0.5.0
lbg-pro --help
```

`pip` builds from source, so it fetches build dependencies from PyPI unless you already have them.

**1. An invoice that agrees with the log** (exit code 0, output in `examples/expected-reconcile.json`):

```bash
lbg-pro reconcile --usage examples/usage.jsonl --invoice examples/invoice.json --prices examples/prices.json
```

**2. An invoice with spend the log does not explain** (exit code 2, output in `examples/expected-reconcile-drift.json`):

```bash
lbg-pro reconcile --usage examples/usage.jsonl --invoice examples/invoice-drift.json --prices examples/prices.json
```

The result names the day, the model and the invoice lines behind the $0.80 gap:

```json
{
  "date": "2026-12-02",
  "model": "example-large",
  "recorded_micro_usd": 1200000,
  "billed_micro_usd": 2000000,
  "delta_micro_usd": 800000,
  "drift_bps": 4000,
  "invoice_line_items": [
    "example-large-2026-01-01, input_tokens",
    "example-large-2026-01-01, output_tokens"
  ],
  "usage_models": [
    "example-large"
  ]
}
```

**3. Spend by team, project and model** (output in `examples/expected-attribute.json`):

```bash
lbg-pro attribute --usage examples/usage.jsonl --prices examples/prices.json
```

**4. A CI gate** (output in `examples/expected-ci-gate.md`, a Markdown table you can append to `$GITHUB_STEP_SUMMARY`):

```bash
lbg-pro ci-gate --usage examples/usage.jsonl --prices examples/prices.json --max-usd 5 --baseline-usd 2.80
```

**5. The same gate without prices** exits 4, because two rows have tokens but no known cost:

```bash
lbg-pro ci-gate --usage examples/usage.jsonl --max-usd 5
```

**6. A signed burn-rate payload.** This prints JSON and sends nothing; delivering it is up to you:

```bash
lbg-pro alert-payload --team search --usage examples/usage.jsonl --prices examples/prices.json --cycle 2026-12 --budget-usd 5 --elapsed-ratio 0.5 --secret demo-secret
```

`signature_sha256` is the HMAC-SHA256 of the exact `canonical_json` string. In real use, set `LBG_ALERT_SECRET`
instead of passing `--secret`, which other users on the machine can see in the process list.

## GitHub Action (CI spend gate)

The repository is also a composite GitHub Action that runs `ci-gate` in your workflow and appends the Markdown
summary to the job summary. It installs the package inside the runner and makes no network calls except that pip
build/install step.

```yaml
- uses: AllWorksAI/llm-budget-guard-pro@v0.5.0
  with:
    usage: evals/usage.jsonl        # required
    prices: evals/prices.json       # optional, for rows without a recorded cost
    max-usd: "5.00"                 # hard ceiling
    baseline-usd: "2.80"            # optional regression baseline
    max-regression-pct: "15"        # optional, default 15
```

The step fails on exit 1 (ceiling or regression exceeded) or exit 4 (one or more rows could not be measured), so
an unpriced model is never treated as free. Exit 3 reports bad input. The action exposes `exit-code` and `summary`
(path to the Markdown report) as outputs.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Measured, within limits, invoice matched |
| 1 | `ci-gate`: spend limit or regression limit exceeded |
| 2 | `reconcile`: discrepancies found. `alert-payload --fail-on-alert`: projected over budget |
| 3 | Bad input: arguments (including a `--cycle` that is not `YYYY-MM`), a missing or malformed file, an unrecognised export, an unknown `--team` |
| 4 | Could not measure: no usage rows, or at least one row whose cost cannot be known |

Code 4 takes precedence over 1 and 2. The output lists the total number of unmeasured rows and details for the first 20.

## Usage file

One JSON object per line. A JSON array of the same objects also works.

| Field | Meaning |
| --- | --- |
| `timestamp`, `at`, `date` or `startTime` | A date or time, see below. Converted to UTC; no offset means UTC. Required by `reconcile` and `--cycle` |
| `model` | Model name |
| `cost_micro_usd` (integer), `cost_usd`, `spend` or `response_cost` | Recorded cost, in that order of preference. Used as is |
| `input_tokens` / `prompt_tokens`, `output_tokens` / `completion_tokens` | Used only when there is no recorded cost. Flat, or inside a `usage` object as provider SDKs return |
| `team` or `team_id`, `project` | Optional, for attribution |

Times can be a plain `YYYY-MM-DD`, ISO 8601 such as `2026-12-01T23:30:00.123Z` or `2026-12-01 23:30:00-08`, Go's default
`2026-12-01 23:30:00.123 -0800 PST`, or Unix seconds or milliseconds. Where a date is required, a row with anything else is
unmeasured with the reason `missing_date`, including a zone name without an offset (`23:30:00 PST`). The day is never guessed.

A row is also unmeasured, never counted as $0 or estimated, when it has a negative or invalid cost, incomplete token counts,
a model without a price, cache tokens without a cache price or in a mix of provider styles, audio or image tokens, or web
search requests. The same holds for token counts that contradict each other: a `total_tokens` that is not input plus output
(with or without Anthropic's separate cache tokens), or more `reasoning_tokens` than output tokens. Some providers leave
reasoning tokens out of the output count, so such rows need a recorded cost.

Cached tokens are read from OpenAI's `*_tokens_details` (part of the input count) and Anthropic's
`cache_read_input_tokens` / `cache_creation_input_tokens` (in addition to the input count).

## LiteLLM spend-log example

LiteLLM's `LiteLLM_SpendLogs` rows can be exported as JSON or JSONL and read directly: `startTime`, `model`, `spend` and `team_id` are recognised. By default model names must still agree exactly (after removing a trailing date). If your LiteLLM log names models with a provider prefix such as `openai/gpt-4o-2026-08-06`, opt in with `--provider openai` (or `--provider anthropic`): only that one prefix is removed from usage model names for matching and price lookup; bill models and all other prefixes stay unchanged.

The synthetic all-OpenAI `examples/litellm-spend.jsonl` reconciles against `examples/invoice.json` with exit code 0:

```bash
lbg-pro reconcile --usage examples/litellm-spend.jsonl --invoice examples/invoice.json --provider openai
```

## Prices file

There is no built-in price list. Rows without a recorded cost need `--prices`, with the prices you actually pay in USD
per million tokens. Use JSON as in `examples/prices.json`, or a CSV with a `model` column and these columns:

| Column | Required |
| --- | --- |
| `input_per_million`, `output_per_million` | Yes |
| `cache_read_per_million` | If rows have cache reads |
| `cache_write_per_million` | If rows have cache writes (OpenAI 30 minutes, Anthropic 5 minutes, or lifetime not recorded) |
| `cache_write_long_per_million` | If rows have long cache writes (OpenAI 12 hours, Anthropic 1 hour) |

An exact model name wins. Otherwise a trailing date is ignored, so `gpt-4o-2024-08-06` uses the price of `gpt-4o`.

## Invoice exports

| Export | How to request it | Shape checked against |
| --- | --- | --- |
| OpenAI Costs API | `GET /v1/organization/costs` with `group_by=line_item` | [API reference](https://developers.openai.com/api/reference/resources/admin/subresources/organization/subresources/usage) |
| Anthropic analytics cost | `GET /v1/organizations/analytics/cost` with `time_bucket_width=1d`, `group_by[]=model`, `group_by[]=cost_type` | [API reference](https://platform.claude.com/docs/en/api/beta/organization/analytics/cost/list) |
| Anthropic cost report (legacy) | `GET /v1/organizations/cost_report` with `group_by[]=description` | [API reference](https://platform.claude.com/docs/en/api/beta/organization/cost_report/retrieve) |

The documentation was read on 2026-12-17. Save the response as is, compact or pretty-printed. If it has several pages, put
them all in one file in order; a file whose last page still says `has_more: true` is refused. Anthropic amounts are in cents
and are converted.

Flat CSV or JSON rows work too, with one date column (`date`, `start_time_iso`, `usage_date_utc`, `usage_date`, `spend_date`,
`startTime`, `timestamp`), one model column (`model`, `line_item`, `model_group`) and one USD column (`amount_usd`,
`cost_usd`, `total_cost_usd`, `amount_value`, `spend`, `response_cost`, or integer `cost_micro_usd`).

Invoice lines are matched by model: the text after the first comma and a trailing date are dropped, so
`gpt-4o-2024-08-06, input_tokens` is compared with `gpt-4o`. A discrepancy is reported when the two sides differ by more
than `--tolerance-bps` (default 200, which is 2% of the larger side).

## Limits

- The export formats were implemented from the providers' documentation. They have not been tried on a real customer export.
  Dashboard CSV downloads have not been checked; their columns must match the names above.
- Dated versions of one model are combined in `reconcile`, so opposite errors in two versions on one day can cancel out.
- Provider-prefixed LiteLLM usage names are matched only when you pass `--provider openai` or `--provider anthropic`; only that single leading prefix is removed from usage rows. Without the flag, and for every other provider or router prefix, names must agree exactly (after stripping a trailing date).
- One price applies per model. Batch, priority, fast, regional and long-context rates are not modelled. If you use them,
  record the cost per row.
- A recorded cost of $0 is trusted, including one a proxy wrote because it did not know the price. Such rows are counted in
  `zero_cost_rows_with_tokens` when they have tokens.
- Recorded costs are only as good as their source. Discounts, credits and charges that are not per model, such as web search,
  appear as differences.
- Each row is rounded to the nearest micro-USD.
- Only USD is supported.

## Guides

- [Offline LLM Invoice Reconciliation & PR Eval Spend Gate Guide (LiteLLM, OpenAI, Anthropic)](docs/reconcile-litellm-openai-anthropic-and-ci-gate.md)

## Getting help

Open an issue at <https://github.com/AllWorksAI/llm-budget-guard-pro/issues> or write to `content@allworksai.com`.
Bug reports with a minimal synthetic usage/invoice pair are especially useful.

## License

MIT, see [`LICENSE`](LICENSE). You may use, modify, redistribute and embed it, including commercially.

> Canonical web guide: <https://allworksai.com/products/llm-budget-guard-pro/guide> · Feedback & pilot inquiry forms: <https://github.com/AllWorksAI/llm-budget-guard-pro/issues/new/choose>
