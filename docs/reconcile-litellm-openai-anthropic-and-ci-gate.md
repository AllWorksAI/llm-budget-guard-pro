# Offline LLM Invoice Reconciliation & PR Eval Spend Gate Guide (LiteLLM, OpenAI, Anthropic)

> Canonical web edition: <https://allworksai.com/products/llm-budget-guard-pro/guide> · Release wheel & SHA256SUMS: <https://github.com/AllWorksAI/llm-budget-guard-pro/releases/tag/v0.5.0> · Issue Forms: <https://github.com/AllWorksAI/llm-budget-guard-pro/issues/new/choose>

When multiple teams share LLM API keys or a proxy gateway, two operational questions come up every month:

1. **Does the provider's invoice agree with our own usage log?**
2. **Did a pull request's eval suite blow past its cost budget—or silently run an unpriced model?**

`LLM Budget Guard Pro` (`lbg-pro`) is a free, MIT-licensed, offline Python CLI and composite GitHub Action (`AllWorksAI/llm-budget-guard-pro@v0.5.0`) that answers both questions strictly in **integer micro-USD** (`1 USD = 1,000,000 micro-USD`) with zero network calls and zero runtime dependencies beyond Python 3.10+.

> **Not a live budget blocker:** `lbg-pro` is read-only and post-hoc. It reads local log and invoice files after the fact and cannot stop an in-flight API call or mutate a LiteLLM database. For real-time request blocking, use [LiteLLM proxy budgets](https://docs.litellm.ai/docs/proxy/users) or your provider's own spend limits.

## 1. Reconcile usage logs against OpenAI, Anthropic, or flat billing exports

Install from the pinned release tag and run against the synthetic fixtures included in the repository:

```bash
git clone --depth 1 --branch v0.5.0 https://github.com/AllWorksAI/llm-budget-guard-pro.git
cd llm-budget-guard-pro
python3 -m venv .venv && . .venv/bin/activate
pip install .

# Matching invoice -> exit code 0
lbg-pro reconcile --usage examples/usage.jsonl --invoice examples/invoice.json --prices examples/prices.json

# Invoice with unexplained spend -> exit code 2
lbg-pro reconcile --usage examples/usage.jsonl --invoice examples/invoice-drift.json --prices examples/prices.json
```

When the recorded log and billed export differ by more than `--tolerance-bps` (default `200`, i.e., 2% of the larger side), `reconcile` exits `2` and prints the UTC date, model, `recorded_micro_usd`, `billed_micro_usd`, `delta_micro_usd`, `drift_bps`, and matching invoice line items.

### Handling LiteLLM spend logs (`--provider openai|anthropic`)

`LiteLLM_SpendLogs` exports with `startTime`, `model`, `spend`, and `team_id` are accepted directly as JSON or JSONL. By default, model names are matched strictly (after removing a trailing date such as `-2026-08-06`). If your LiteLLM log prefixes model names with `openai/` or `anthropic/`, opt in explicitly:

```bash
lbg-pro reconcile --usage examples/litellm-spend.jsonl --invoice examples/invoice.json --provider openai
```

Only that single leading provider prefix is stripped from usage rows for matching and price lookup; billing rows and all other provider/router prefixes stay untouched.

### Supported invoice export shapes

- **OpenAI Costs API** (`GET /v1/organization/costs` with `group_by=line_item`)
- **Anthropic analytics cost** (`GET /v1/organizations/analytics/cost` with `time_bucket_width=1d`, `group_by[]=model`, `group_by[]=cost_type`)
- **Anthropic legacy cost report** (`GET /v1/organizations/cost_report` with `group_by[]=description`)
- **Flat CSV / JSON** containing one date column (`date`, `start_time_iso`, `usage_date_utc`, `usage_date`, `spend_date`, `startTime`, `timestamp`), one model column (`model`, `line_item`, `model_group`), and one USD amount column (`amount_usd`, `cost_usd`, `total_cost_usd`, `amount_value`, `spend`, `response_cost`, or integer `cost_micro_usd`).

## 2. Attribute spend by team, project, and model

```bash
lbg-pro attribute --usage examples/usage.jsonl --prices examples/prices.json
```

Rows with a recorded cost (`cost_micro_usd`, `cost_usd`, `spend`, or `response_cost`) are used as is; rows with only token counts require `--prices` (there is no built-in price list). If any row lacks a valid cost, date (where required), or price—or contains contradictory token counts—it is reported as **unmeasured** rather than silently treated as `$0`.

## 3. Gate pull-request eval spend in GitHub Actions

Use the composite GitHub Action to check an eval run's spend ceiling, regression baseline, and unpriced-model coverage, writing a Markdown table to `$GITHUB_STEP_SUMMARY`:

```yaml
name: "LLM Eval Spend Gate"
on: [pull_request]
jobs:
  eval-spend:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - id: gate
        uses: AllWorksAI/llm-budget-guard-pro@v0.5.0
        with:
          usage: evals/usage.jsonl
          prices: evals/prices.json
          max-usd: "5.00"
          baseline-usd: "2.80"
          max-regression-pct: "15"
```

### Exit codes

| Exit code | Meaning |
| --- | --- |
| `0` | All rows measured, within limits, invoice matched |
| `1` | `ci-gate`: hard ceiling or regression limit exceeded |
| `2` | `reconcile`: discrepancy beyond `--tolerance-bps`; `alert-payload --fail-on-alert`: projected over budget |
| `3` | Bad input: invalid arguments, missing/malformed file, unrecognized export, unknown `--team` |
| `4` | Unmeasured: no usage rows, or at least one row whose cost cannot be determined (takes precedence over `1` and `2`) |

## Scope and limitations

- **Read-only offline CLI**: no network requests, no telemetry, no database mutation, no real-time request enforcement.
- **USD integer micro-USD only**: each row is rounded to the nearest micro-USD; non-USD currencies are not supported.
- Export parsers were implemented from official API documentation (checked 2026-12-17) and **have not yet been validated against real customer billing exports**.
- Dated versions of the same base model are grouped together in `reconcile`, so opposite errors across two dated variants on the same UTC day can offset.
- One rate applies per model in `--prices` (batch, priority, regional, or long-context tiers require pre-recorded per-row costs).
- A recorded cost of `$0` is trusted as reported (rows with tokens and `$0` recorded cost are counted in `zero_cost_rows_with_tokens`).

## Free MIT CLI, planned pilot, and feedback

- **Free (MIT)**: full CLI (`reconcile`, `attribute`, `ci-gate`, `alert-payload`) and composite GitHub Action.
- **Team Deployment Pilot ($299 one-time, planned — not on sale yet)**: fixed-scope assistance reconciling one real provider export, adding one custom usage/invoice adapter, and wiring one PR spend gate (no instant checkout).

For export-format bugs (with synthetic sample rows only—never share real API keys or unredacted billing exports) or pilot interest, use the repository's [Issue Forms](https://github.com/AllWorksAI/llm-budget-guard-pro/issues/new/choose), email `content@allworksai.com`, or visit <https://allworksai.com/products/llm-budget-guard-pro/>.
