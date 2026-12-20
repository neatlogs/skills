# Trace & Session Readback & Logging (`neatlogs-cli@0.4.0`)

Use this reference for trace waterfall inspection, browserless diagnostics, side-by-side comparison, session hygiene (`sessionName`), and `traces log` ingestion.

## 1. Core Trace & Session Commands (`0.4.0`)

Keep `--host`, `--profile` (or `--credential-source token`), `--credential-source`, and `--project` consistent across every read and pagination step:

| Task | Shipped `0.4.0` command | Key flags |
| --- | --- | --- |
| List / inspect sessions | `neatlogs sessions list --limit 10 --json` / `sessions get <id> --limit 20 --json` | `--from`, `--to`, `--workflow`, `--status`, `--cursor`, `--all --max-items` |
| Export session | `neatlogs sessions export <session-id> --format json` | `--format json\|markdown\|csv` |
| List traces | `neatlogs traces list --limit 10 --json` | `--from`, `--to`, `--workflow`, `--session`, `--status`, `--cursor`, `--all --max-items` |
| Waterfall & anomalies | `neatlogs traces context <trace-id> --wait --json` | `--limit <1-50>`, `--wait`, `--wait-ms <0-15000>` |
| Diagnostics / compare | `neatlogs traces diagnostics <trace-id> --json` / `traces compare --body-stdin --json` | Browserless timing & deep links; bounded JSON diff |
| Log agent trace (`700 KiB`) | `neatlogs traces log --body-stdin --idempotency-key <uuid> --json` | `--workflow`, `--session-id`, `--session-name`, `--trace-name`, `--input`, `--output` |
| Trace metadata & spans | `neatlogs traces get <id> --wait --json` / `traces spans list <id> --limit 50 --json` | `traces spans get <id> <span-id>`, `--cursor`, `--status`, `--type`, `--all --max-items` |
| Search & evaluations | `neatlogs traces search "<q>" --json` / `traces semantic-search "<q>"` | `traces evaluations <id>`, `traces export <id> --format json\|markdown\|csv` |
| Raw spans / payload (authz) | `neatlogs traces raw-spans <id> --limit 50 --json` / `traces payload <id> <span-id> --fields input,output --json` | Separate permission; verifies emitted topology or payload (`--include-media`) |

## 2. Exact `0.4.0` JSON Response Fields

- **`sessions list`** (`data.sessions[]`): `sessionId`, optional `sessionName` (returned when a CLI build supporting session-title negotiation sends `Prefer: return=session-name` and the target host enables `SESSION_TITLE_ROLLUP_ENABLED`), `workflowName`, `status`, `traceCount`, `lastActivityAt`, plus `data.page.{limit,hasMore,nextCursor}`.
- **`sessions get <session-id>`**: `data.session` (`sessionId`, optional `sessionName`, `workflowName`, `status`, `traceCount`, `spansCount`) and `data.traces[]` (`traceId`, `traceName`, `workflowName`, `status`, `startedAt`), plus `data.page`. If `sessionName` is omitted because either the CLI build or the target host has not enabled session-title negotiation, inspect root span names or verify root-only `neatlogs.session.name` (`<= 255` scalars, never raw prompts) statically (`doc_verified`).
- **`traces get`** (`data`): `traceId`, `sessionId`, `traceName`, `workflowName`, `status`, `finalizationStatus`, `spansCount`, `llmCallsCount`, `toolCallsCount`, `totalTokens` (no `spans` array).
- **`traces context`**: `trace_id`, `session_id`, `name`, `workflow`, `framework`, `tags`, `invoked_tools`, `status`, `finalization_status`, `duration_ms`, `span_count`, `returned_span_count`, `partial_span_page`, `pagination`, `total_tokens`, `total_cost_usd`, `anomalies`, `spans`.
- **`traces spans list`** (`data.spans[]`): `spanId`, `parentSpanId`, `spanName`, `spanType`, `status`, `promptTokens`, `completionTokens`, `totalTokens`, plus `data.page`.

## 3. Trace Logging (`traces log`, `700 KiB`)

Submit a high-level execution trace (up to `700 KiB`) via `--body-stdin` or flags after previewing with `--dry-run`, getting approval, and setting a UUID `--idempotency-key`:

```bash
neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT" --dry-run \
  traces log --workflow 'Release Verifier' --session-id 'rel_2026_q4' \
  --session-name 'Release 4.2 check' --trace-name 'Release 4.2 · Smoke run' \
  --idempotency-key '<uuid>' --json
```

## 4. Finalization Polling (`--wait`, Exit `6`) & Projection Honesty

- `--wait` polls up to `15,000` ms (max 20 polls). **Exit `6` (`TRACE_PROCESSING`)** or `finalizationStatus: "pending"` means still finalizing—retry boundedly or report `pending`/`blocked`, never pass. **`finalizationStatus: "dlq"`** is an ingestion failure. **Exit `8`** is timeout/network.
- **Pagination:** check `data.page.hasMore` and `partial_span_page`; follow `--cursor <nextCursor>` or `--all --max-items <1-1000>` before asserting all spans were checked.
- **Finalized vs. emitted topology:** `traces context` and `traces spans list` read the canonical finalized projection (`spans_simplified`), which can repair missing parents or fold extra roots. Use separately authorized `traces raw-spans <trace-id>` when emitted root topology matters, or mark it unverified.
- **Zero tokens:** `totalTokens: 0` alone is not an SDK bug when a provider omits usage fields.
