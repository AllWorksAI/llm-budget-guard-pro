# LLM Budget Guard Pro

Local-first CLI & Python toolkit for engineering teams running LLM agents, RAG pipelines, and CI evals.
Zero prompt or telemetry exfiltration: runs 100% locally and inside your CI runners.

## Included Capabilities
1. **Team & Feature Attribution (`lbg-pro attribute`)**: Aggregates JSONL usage logs across teams, projects, models, and billing cycles using integer micro-USD accounting.
2. **Provider Invoice Reconciler (`lbg-pro reconcile`)**: Compares internal usage logs against OpenAI, Anthropic, LiteLLM, or standard CSV and JSONL billing exports, failing fast on malformed exports and flagging line-item drift.
3. **CI Eval Spend Gate (`lbg-pro ci-gate`)**: Fails pull requests when an eval suite exceeds a per-run ceiling or regresses beyond baseline spend tolerance, emitting a GitHub Actions Markdown summary table.
4. **Signed Burn-Rate Alert (`lbg-pro alert-payload`)**: Builds HMAC-SHA256 signed webhook payloads from live usage logs or explicit spend totals when projected cycle spend exceeds budget.

## Quick Verification
```bash
lbg-pro --help
lbg-pro attribute --help
lbg-pro reconcile --help
lbg-pro ci-gate --help
lbg-pro alert-payload --help
```

## Support & Refunds
Contact `content@allworksai.com` with your order ID for delivery assistance, bug reports, or 14-day refund requests.
