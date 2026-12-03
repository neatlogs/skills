# Error analysis from traces

Error analysis comes before any test, and it should take minutes, not an hour. Fetch in bulk, read, name the categories, move on.

## Fetch (one command)

```bash
/tmp/nl sandbox context --workflow <workflow-name> --traces 50 > ctx.json
# optional: --from 2026-11-15 (date-only or RFC 3339) to skip older traces
# .traces[] = {traceId, startedAt, status, input, output, truncated, error?}  (root span; no .data envelope)
```

- `input` / `output` are the root span's previews, cut to 4096 chars. Usually that is enough to read the failure.
- Only for a trace with `truncated: true` you need in full: `/tmp/nl traces raw-spans <trace-id> --limit 50` for the span id, then `/tmp/nl traces payload <trace-id> <span-id> --fields input,output` (in parallel, `xargs -P 8`).
- A trace with `error` could not be read; a whole section that failed is listed in `.errors[]`.
- Need more than 50 traces or a status filter: one `/tmp/nl traces list --workflow <name> --from <YYYY-MM-DD> --limit 50 --all --max-items 200` (ids in `.data.traces[].traceId`), then `raw-spans` in parallel. `traces get` / `traces export` return metadata only; do not loop over them.
- No workflow name? Run `traces list --from <YYYY-MM-DD> --limit 50` once without `--workflow` and read `workflowName`.

## Read and note (open coding)

One line per failing trace: the first thing that went wrong, with the trace id. Ignore downstream consequences.

Good: `tr_8a1 · needs_human parsed from free text "YES, but..." as NO`. Weak: `tr_8a1 · bad answer`.

For a cost or latency goal, sort by `totalCostUsd` / `durationMs` and read where the money or time goes.

## Group (axial coding)

| Category | Count | Kind |
|---|---|---|
| Escalation flag parsed from free text | 14 | bug |
| Policy section 4 triggers too broad | 6 | prompt |
| Billing vs account confused | 3 | judgment |

- Stop once about 3 categories cover the failures you read; do not keep sampling for completeness.
- **bug** and **prompt** categories get field graders; a **judgment** category gets field graders too wherever the outcome can be written as fields.
- Keep the trace ids per category: they become `traceIds` for `datasets from-traces` and the contract's `categories`.
- Also note traces the agent handles correctly: they become control cases.
- Few or no traces: still proceed. Invent cases from the goal and the agent's code to fill the gaps; with none from traces the evidence label is Synthetic, so tell the user to turn on tracing.
