# Trace & Session Readback (`neatlogs-cli@0.3.0`)

Use this reference for end-to-end trace waterfall inspection, multi-turn session hygiene checks, finalization polling, and honest projection boundaries.

## 1. Core Readback Commands

Keep the same `--host`, `--profile` (or `--credential-source token`), `--credential-source`, and `--project` binding across every read and pagination step:

| Task | Shipped `0.3.0` command | Key flags |
| --- | --- | --- |
| List sessions | `neatlogs sessions list --limit 10 --json` | `--from`, `--to`, `--workflow`, `--status`, `--cursor`, `--all --max-items` |
| Inspect multi-turn session | `neatlogs sessions get <session-id> --limit 20 --json` | `--cursor`, `--all --max-items` |
| Export session | `neatlogs sessions export <session-id> --format json` | `--format json\|markdown\|csv` |
| List traces | `neatlogs traces list --limit 10 --json` | `--from`, `--to`, `--workflow`, `--session`, `--status`, `--cursor`, `--all --max-items` |
| Waterfall & anomaly context | `neatlogs traces context <trace-id> --wait --json` | `--limit <1-50>`, `--wait`, `--wait-ms <0-15000>` |
| Safe trace metadata | `neatlogs traces get <trace-id> --wait --json` | `--wait`, `--wait-ms` |
| Safe span tree (paginated) | `neatlogs traces spans list <trace-id> --limit 50 --json` | `--cursor`, `--status`, `--type`, `--wait`, `--all --max-items` |
| Single safe span | `neatlogs traces spans get <trace-id> <span-id> --json` | `--wait`, `--wait-ms` |
| Search / semantic search | `neatlogs traces search "<query>" --json` | `traces semantic-search "<query>"`, `--workflow`, `--session`, `--from`, `--to` |
| Trace evaluations / export | `neatlogs traces evaluations <trace-id> --json` | `traces export <trace-id> --format json\|markdown\|csv` |
| Raw emitted spans (authz) | `neatlogs traces raw-spans <trace-id> --limit 50 --json` | Separate permission; verifies emitted topology |
| Span payload (authz) | `neatlogs traces payload <trace-id> <span-id> --fields input,output --json` | Separate permission; `--include-media` |

## 2. Exact `0.3.0` JSON Response Fields

- **`sessions list`** (`data.sessions[]`): `sessionId`, `workflowName`, `status`, `traceCount`, `lastActivityAt`, plus `data.page.{limit,hasMore,nextCursor}`.
- **`sessions get <session-id>`**: `data.session` (`sessionId`, `workflowName`, `status`, `traceCount`, `spansCount`) and `data.traces[]` (each with `traceId`, `traceName`, `workflowName`, `status`, `startedAt`), plus `data.page`.
  - Note: in `0.3.0`, `sessions list` and `sessions get` do **not** return `sessionName` yet. Verify root-only `neatlogs.session.name` (`<= 255` scalars, never raw prompts) statically at the emission site until a future CLI/API release adds session-title readback.
- **`traces get <trace-id>`** (`data`): `traceId`, `sessionId`, `traceName`, `workflowName`, `status`, `finalizationStatus`, `spansCount`, `llmCallsCount`, `toolCallsCount`, `totalTokens`. It does **not** return a `spans` array.
- **`traces context <trace-id>`**: returns a waterfall summary (`trace_id`, `session_id`, `name`, `workflow`, `framework`, `tags`, `invoked_tools`, `status`, `finalization_status`, `duration_ms`, `span_count`, `returned_span_count`, `partial_span_page`, `pagination`, `total_tokens`, `total_cost_usd`, `anomalies`, `spans`).
- **`traces spans list <trace-id>`** (`data.spans[]`): `spanId`, `parentSpanId`, `spanName`, `spanType`, `status`, `promptTokens`, `completionTokens`, `totalTokens`, plus `data.page`.

## 3. Waiting for Finalization (`--wait`, Exit Code `6`)

Traces finalize asynchronously after SDK flush:

```bash
neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT" \
  traces context "<trace-id>" --wait --wait-ms 15000 --json
```

- `--wait` polls up to `15,000` ms (max 20 polls) using server retry hints.
- **Exit `6` (`TRACE_PROCESSING`) or `finalizationStatus: "pending"`:** trace is still finalizing. Retry boundedly; if still pending after your retry budget, report `pending`/`blocked`—never report pass.
- **`finalizationStatus: "dlq"`:** ingestion/finalization failure requiring investigation, never "just waiting for flush."
- **Exit `8` (`REQUEST_TIMEOUT`):** wait budget or network timed out; re-check before retrying writes.

## 4. Full Cursor Pagination & Projection Honesty

- `traces spans list` defaults to a bounded page (`1–50`). Check `data.page.hasMore` and follow `--cursor <nextCursor>` until `null`, or use `--all --max-items <N>` (`1–1000`).
- In `traces context`, check `partial_span_page`. If `true`, fetch all remaining spans with `traces spans list` before asserting "all spans checked" or "zero duplicates."
- **Finalized projection vs. emitted topology:** `traces context` and `traces spans list` read the canonical finalized public projection (`spans_simplified`), where finalization can repair missing parent links or fold extra roots under one canonical root. Therefore a clean single root in `traces spans list` proves what users see, **not** that the app emitted a single root. When emitted topology matters, run separately authorized `traces raw-spans <trace-id>` or explicitly mark emitted topology unverified.
- **Zero tokens:** `totalTokens: 0` alone is not an SDK bug; some providers/models omit usage fields. Check provider semantics first.
