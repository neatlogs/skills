# Trace and Session Readback (`neatlogs-cli@0.4.0`)

Use this reference for safe Public API trace and session readback on `neatlogs-cli@0.4.0`. Always pass the same `--host`, `--credential-source` (`profile` + `--profile`, or `token`), and `--project` binding on every read and pagination step.

## Commands and Public API Routes

| Need | `neatlogs-cli@0.4.0` command | Public API route |
| --- | --- | --- |
| Reachability precheck | `neatlogs --host <origin> ping` | `GET /api/v1/public/ping` (`0` headers) |
| Waterfall & anomaly context | `neatlogs traces context <trace-id> --wait --json` | Trace + finalized span tree projection |
| Browserless diagnostics | `neatlogs traces diagnostics <trace-id> --json` | Trace waterfall timing, deep links & anomalies |
| Exact trace metadata | `neatlogs traces get <trace-id> --wait --json` | `GET /api/v1/public/traces/{traceId}` |
| Safe span metadata page | `neatlogs traces spans list <trace-id> --limit 50 --json` | `GET /api/v1/public/traces/{traceId}/spans?limit=50` |
| Single safe span | `neatlogs traces spans get <trace-id> <span-id> --json` | `GET /api/v1/public/traces/{traceId}/spans/{spanId}` |
| Session list & multi-turn readback | `neatlogs sessions list --limit 10 --json` / `sessions get <session-id> --limit 20 --json` | `GET /api/v1/public/sessions` / `/sessions/{sessionId}` (negotiated `Prefer: return=session-name`) |
| High-level trace log (`700 KiB`) | `neatlogs traces log --body-stdin --idempotency-key <uuid> --json` | `POST /api/v1/public/traces/log` |
| Bounded safe export | `neatlogs traces export <trace-id> --format json` | `GET /api/v1/public/traces/{traceId}/export?format=json` |

## Response Shapes (`0.4.0`)

- **`traces get`** (`data`): `traceId`, `sessionId`, `traceName`, `workflowName`, `status`, `finalizationStatus`, `spansCount`, `llmCallsCount`, `toolCallsCount`, `totalTokens`. Does **not** contain a `spans` array.
- **`traces context`**: returns snake_case waterfall diagnostics (`trace_id`, `session_id`, `name`, `workflow`, `status`, `finalization_status`, `span_count`, `returned_span_count`, `partial_span_page`, `pagination`, `total_tokens`, `total_cost_usd`, `invoked_tools`, `anomalies`, `spans`).
- **`traces spans list`** (`data`): `spans[]` (`spanId`, `parentSpanId`, `spanName`, `spanType`, `status`, `promptTokens`, `completionTokens`, `totalTokens`) and `page` (`limit`, `hasMore`, `nextCursor`).
- **`sessions list` / `sessions get`**: CLI builds supporting session-title negotiation send `Prefer: return=session-name` and return `sessionName` alongside `sessionId`, `workflowName`, `status`, `traceCount`, and per-turn `traces[].traceName` when `SESSION_TITLE_ROLLUP_ENABLED` is enabled on the target host. If `sessionName` is omitted because either the CLI build or the target host has not enabled session-title negotiation, inspect root span names or verify root-only `neatlogs.session.name` statically (`doc_verified`).

## Pagination, Finalization & Projection Honesty

1. **Wait for finalization:** pass `--wait` (up to `15,000` ms) on `traces context` or `traces get`. Exit `6` (`TRACE_PROCESSING`) or `finalizationStatus: "pending"` means still finalizing—retry boundedly or report `pending`/`blocked`. `finalizationStatus: "dlq"` is a failure requiring investigation, not another flush.
2. **Complete cursor pagination:** `traces spans list` pages are `1–50` spans. Follow `--cursor <nextCursor>` until `null` or use `--all --max-items <1-1000>`. If `partial_span_page: true` or a safety ceiling stops collection early, report the result as partial.
3. **Finalized projection vs. emitted topology:** `traces context` and `traces spans list` read the canonical finalized public projection (`spans_simplified`), where finalization can repair missing parent links or fold extra roots beneath one canonical root. A clean single root in public spans proves what users see, **not** that the app emitted one root. When emitted topology matters, use separately authorized `traces raw-spans <trace-id>` or report emitted topology as unverified.
4. **Payload & token honesty:** routine metadata reads do not require `traces payload` access. `totalTokens: 0` alone does not prove an SDK bug when a provider omits usage counts. Never treat HTTP acceptance or exporter flush as proof of persisted trace quality.
