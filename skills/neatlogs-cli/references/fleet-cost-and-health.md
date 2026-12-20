# Fleet Cost, Latency, Error & Alert Health (`neatlogs-cli@0.4.0`)

Use this reference to measure spend, latency, error rates, period-over-period diffs, tool health, token waste, and alert fire evidence using shipped `neatlogs-cli@0.4.0` commands.

## 1. Analytics Commands & Slicing Flags

All primary `analytics` read commands require an inclusive RFC 3339 `--from` and exclusive `--to` window, and accept identical slice filters (`--workflow`, `--session`, `--status`, `--detection`):

| Question | Shipped `0.4.0` command | Notes |
| --- | --- | --- |
| High-level KPIs | `neatlogs analytics kpis --from <ts> --to <ts> --json` | Volume, latency, errors, token & cost totals |
| Period-over-period diff | `neatlogs analytics compare --baseline-from <t1> --baseline-to <t2> --comparison-from <t3> --comparison-to <t4> --json` | Direct baseline vs. comparison delta (`--workflow-name <name>`) |
| Time-series trend | `neatlogs analytics chart --from <ts> --to <ts> --granularity hour --json` | `--granularity minute_5\|hour\|day`, optional `--timezone <iana>` |
| Spend breakdown | `neatlogs analytics cost --from <ts> --to <ts> --json` | Token & USD cost slicing by workflow/model |
| Latency breakdown | `neatlogs analytics time --from <ts> --to <ts> --json` | Duration distribution & bottlenecks |
| Error breakdown | `neatlogs analytics errors --from <ts> --to <ts> --json` | Error rates & failure clusters |
| Tool reliability | `neatlogs analytics tools --from <ts> --to <ts> --json` | Per-tool volume, failures, latency |
| Detection volume | `neatlogs analytics detections --from <ts> --to <ts> --json` | Detection hit rates across the window |
| Token / retry waste | `neatlogs analytics waste --from <ts> --to <ts> --json` | Redundant calls, retries, cache misses |
| Cardinality & filter values | `neatlogs analytics facets --from <ts> --to <ts> --field workflowName --json` | `--field workflowName\|detections\|sessionId\|status`, `--limit`, `--search` |
| Bounded export | `neatlogs analytics export --request-stdin --json` | Fixed analytics projection from stdin JSON |

### Slicing by Workflow, Session, Status, or Detection

```bash
BASE=(neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT")

"${BASE[@]}" analytics kpis \
  --from '2026-04-01T00:00:00Z' --to '2026-04-08T00:00:00Z' \
  --workflow 'Support Copilot,Invoice Triage' --json

"${BASE[@]}" analytics cost \
  --from '2026-04-01T00:00:00Z' --to '2026-04-08T00:00:00Z' \
  --detection 'tool_loop_spike' --status ERROR --json

"${BASE[@]}" analytics facets \
  --from '2026-04-01T00:00:00Z' --to '2026-04-08T00:00:00Z' \
  --field workflowName --limit 50 --json
```

Use `analytics facets --field workflowName` to catch workflow cardinality explosions (`> 25` workflows per project indicates request IDs or routes leaked into `neatlogs.workflow.name`).

## 2. Alert Rules, Fire History, Fire Evidence & Dry-Run Testing

Requires `configuration:read` for reads and `configuration:write` plus `--dry-run` preview and explicit user authorization for mutations:

| Task | Shipped `0.4.0` command | Key flags |
| --- | --- | --- |
| List alert rules | `neatlogs alerts list --enabled all --limit 50 --json` | `--enabled all\|true\|false`, `--rule-type`, `--cursor`, `--all --max-items` |
| Inspect one rule | `neatlogs alerts get <alert-rule-id> --json` | Full rule condition & routing metadata |
| Alert fire history | `neatlogs alerts history --alert-rule-id <uuid> --start-time <ts> --end-time <ts> --json` | `--cursor`, `--all --max-items` |
| Fired event evidence | `neatlogs alerts fire-evidence <event-id> --max-traces 10 --json` | Correlated failing traces for one alert fire |
| Rule audit trail | `neatlogs alerts changes <alert-rule-id> --limit 25 --json` | Privacy-safe rule modification history |
| Dry-run / deliver test | `neatlogs alerts test <alert-rule-id> --mode dry-run --idempotency-key <uuid> --json` | Always start with `--mode dry-run`; use `deliver` only when explicitly approved |
| Create / update rule | `neatlogs --dry-run alerts create --body-stdin --idempotency-key <uuid>` | `alerts update <id> --body-stdin`; validate schema via `schema search alerts` |
| Toggle / delete rule | `neatlogs alerts enable <id>` / `alerts disable <id>` / `alerts delete <id> --confirm <id>` | Delete requires exact `--confirm <alert-rule-id>` |

## 3. Fleet Health Triage Sequence

1. **Quantify the regression window:** run `analytics compare` (or `analytics kpis` + `analytics chart`) across baseline and incident windows to separate cost, latency, error, and volume shifts.
2. **Isolate the culprit slice:** run `analytics facets --field workflowName`, then `analytics errors`, `analytics tools`, and `analytics waste` scoped to the affected `--workflow`.
3. **Pull exact alert fire evidence:** run `alerts history --start-time <t> --end-time <t>`, then `alerts fire-evidence <event-id> --max-traces 10 --json` (and `detections hits`) to retrieve concrete failing trace IDs.
4. **Drill into concrete traces:** hand failing trace IDs to `traces context <trace-id> --wait --json` and `traces diagnostics <trace-id> --json` (see [trace & session readback](trace-and-session-readback.md)) before proposing fixes.
5. **Distinguish missing data from zero:** absent token/cost fields on a provider response do not mean `$0` cost; report unavailable metrics explicitly.
