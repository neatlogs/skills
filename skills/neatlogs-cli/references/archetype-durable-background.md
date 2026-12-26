# Archetypes 12 & 13: Durable Queue & Scheduled / Webhook Workers (`neatlogs-cli@0.4.0`)

Operational verification guide for **Archetype 12 (Durable Temporal / Queue-Backed AI Workflow)** and **Archetype 13 (Scheduled Cron / Event / Webhook Triage Worker)**.

## 1. Expected Span Hierarchy

### Archetype 12 — Durable Temporal / Queue-Backed Workflow
Long-running durable workflows span retries, worker restarts, and async sleeps. Model **each activity/job attempt as one trace** linked by the durable workflow's immutable `session_id` (and propagate W3C `traceparent` when producer-to-consumer continuity is immediate):
```text
Trace 1 (Attempt 1 — transient failure):
  WORKFLOW  "Order #8821 enrichment · Activity 1" (session_id=wf_8821, workflow="Order Enrichment")
    ├── TOOL  "fetch_erp_record"
    └── LLM   "classify_line_items"               (status=ERROR, rate-limit)

Trace 2 (Attempt 2 — durable retry success):
  WORKFLOW  "Order #8821 enrichment · Activity 2" (session_id=wf_8821, workflow="Order Enrichment")
    ├── LLM   "classify_line_items"               (status=OK)
    └── TOOL  "write_enriched_order"              (idempotent sink write)
```

### Archetype 13 — Scheduled Cron / Event / Webhook Triage Worker
```text
WORKFLOW  "Webhook triage #ev_904"             (session_id=acct_44, workflow="Webhook Triage")
  ├── CHAIN  "dedupe_and_enrich"
  │     └── TOOL  "fetch_event_context"
  ├── LLM    "triage_severity"                 (structured decision + tokens)
  └── TOOL   "route_to_queue"                  (target queue / ticket label)
```
Exclude non-AI health pings, empty queue polls, and no-op cron ticks—open a `WORKFLOW` span **only** when AI work executes.

## 2. 6-Level Semantic Naming & Lifecycle Rules

- **Workflow (`neatlogs.workflow.name`):** one stable bucket per worker/job family (`"Order Enrichment"`, `"Webhook Triage"`), `2–25` per project. Never put job UUIDs, cron timestamps, or queue partition IDs in `workflow_name`.
- **Session (`neatlogs.session.id` + `neatlogs.session.name`):** bind the durable workflow/entity/batch ID as `session_id` so retries and multi-stage activities group together; set PII-safe root-only `neatlogs.session.name` (`<= 255` scalars, e.g. `"Order #8821 enrichment"`).
- **Trace Title (root `span.name`):** distinct per job/activity/event (`"<Safe Entity> · Activity <N>"` or `"Webhook triage #<shortId>"`), never `"job"`, `"worker"`, or verbatim `workflow_name`.
- **Flush & shutdown discipline:** short-lived workers, queue consumers, and cron processes **must** flush and shut down the SDK exporter before exiting (and on `SIGTERM`), or trailing spans silently drop.

## 3. `neatlogs-cli@0.4.0` Inspection Commands

```bash
BASE=(neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT")

# 1. Confirm zero empty-poll noise and healthy workflow cardinality
"${BASE[@]}" analytics facets --from '<rfc3339-start>' --to '<rfc3339-end>' \
  --field workflowName --json

# 2. Verify durable workflow retries/activities group under one sessionId
"${BASE[@]}" sessions get '<durable-workflow-id>' --limit 30 --json

# 3. Inspect failing or retried job traces
"${BASE[@]}" traces list --workflow 'Order Enrichment' --status ERROR --limit 20 --json
"${BASE[@]}" traces context '<trace-id>' --wait --json

# 4. Monitor worker error rates, throughput trends & latency over time
"${BASE[@]}" analytics chart --from '<rfc3339-start>' --to '<rfc3339-end>' \
  --workflow 'Webhook Triage' --granularity hour --json
"${BASE[@]}" analytics errors --from '<rfc3339-start>' --to '<rfc3339-end>' \
  --workflow 'Webhook Triage' --json
```

## 4. Failure Signatures & Remediation Signals

| Symptom in `0.4.0` output | Root cause | Fix |
| --- | --- | --- |
| Cron/worker runs succeed locally, zero traces appear in `traces list` | Process exited before OTLP batch exporter flushed | Call SDK `flush()` / `shutdown()` in worker teardown and signal handlers |
| Thousands of empty 1-span traces with `llmCallsCount: 0` | Root span opened on every empty queue poll or cron tick | Open `WORKFLOW` root only after dequeuing real AI work |
| Durable retries scatter across unrelated sessions | New random `session_id` per retry attempt | Pass the stable durable workflow/job ID as `session_id` across attempts |
| Cross-queue consumer breaks parent link on sync handoff | W3C `traceparent` header not carried in queue message attributes | Inject `traceparent`/`tracestate` on enqueue and extract on dequeue |
| Single trace spans days of Temporal sleep timers | One root span kept open across durable timers | End trace per activity/step and correlate via shared `session_id` |
