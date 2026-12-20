# Archetypes 14 & 15: Model Router / Cascade & Structured Extraction (`neatlogs-cli@0.4.0`)

Operational verification guide for **Archetype 14 (Model Router / Cascade Fallback)** and **Archetype 15 (Structured Extraction / Batch Classification)**.

## 1. Expected Span Hierarchy

### Archetype 14 — Model Router / Cascade Fallback
Show the routing decision and every attempted model tier explicitly under one `WORKFLOW` root so fallback rate, cost savings, and primary failures are measurable:
```text
WORKFLOW  "Ticket #5510 · Route & Answer"      (session_id=conv_5510, workflow="Support Router")
  ├── CHAIN  "model_router"                    (selected tier, routing reason, budget metadata)
  │     └── LLM  "gpt-4o-mini"                 (primary attempt: status=ERROR or low-confidence)
  ├── GUARDRAIL  "confidence_gate"             (triggers cascade to fallback model)
  └── LLM    "claude-sonnet-4"                 (fallback attempt: status=OK; distinct model_name)
```

### Archetype 15 — Structured Extraction / Batch Classification
Model each document/item (or bounded micro-batch) as one `WORKFLOW` trace under a shared `session_id` for the batch job:
```text
WORKFLOW  "Invoice #INV-204 · Extract"         (session_id=batch_20260401, workflow="Invoice Extraction")
  ├── LLM        "gemini-2.5-flash"            (JSON schema output + token counts)
  ├── GUARDRAIL  "json_schema_validate"        (pass/fail; triggers bounded repair if invalid)
  └── LLM        "gemini-2.5-flash"            (optional 1-shot schema repair on failure)
```
For single-shot stateless extraction with no guardrail/repair steps, a wrapped parentless `LLM` span is also a valid root when bound via `identify(session_id=batch_id)`.

## 2. 6-Level Semantic Naming & Measurement Rules

- **Workflow (`neatlogs.workflow.name`):** stable product feature (`"Support Router"`, `"Invoice Extraction"`), `2–25` per project—never create a separate workflow per model name (`gpt-4o-mini` vs `claude-sonnet-4`), because model breakdown is already tracked on `LLM` spans.
- **Session (`neatlogs.session.id` + `neatlogs.session.name`):** conversation ID for routers, or immutable batch-job ID for batch extraction; PII-safe root-only `neatlogs.session.name` (`<= 255` scalars, e.g. `"April 1 invoice batch"`).
- **Trace Title (root `span.name`):** distinct per item/turn (`"Invoice #INV-204 · Extract"`), never `"extract"`, `"classify"`, `"turn"`, or verbatim `workflow_name`.
- **Fallback & repair transparency:** record failed primary attempts and failed schema validations as distinct spans with `ERROR` (or guardrail fail) status—never swallow failed attempts before falling back, or cascade cost/latency stays invisible.

## 3. `neatlogs-cli@0.4.0` Inspection Commands

```bash
BASE=(neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT")

# 1. Inspect a cascaded or schema-repaired trace waterfall (verify both primary + fallback LLM spans)
"${BASE[@]}" traces context '<trace-id>' --wait --json
"${BASE[@]}" traces spans list '<trace-id>' --type LLM --limit 50 --json

# 2. Verify all items of a batch run group under one batch sessionId
"${BASE[@]}" sessions get '<batch-session-id>' --limit 50 --json

# 3. Measure cost, latency & retry waste across router/extraction workflows
"${BASE[@]}" analytics cost --from '<rfc3339-start>' --to '<rfc3339-end>' \
  --workflow 'Support Router' --json
"${BASE[@]}" analytics waste --from '<rfc3339-start>' --to '<rfc3339-end>' \
  --workflow 'Invoice Extraction' --json

# 4. Compare baseline vs. new router/extraction prompt or model via pinned evals
"${BASE[@]}" evals compare '<baseline-run-id>' '<candidate-run-id>' --new-failures-only --json
```

## 4. Failure Signatures & Remediation Signals

| Symptom in `0.4.0` output | Root cause | Fix |
| --- | --- | --- |
| Cascade fallback occurred, but `traces context` shows only the final `LLM` span | Primary provider failure swallowed before span recording or only fallback client wrapped | Wrap every provider client in the cascade so failed attempts record with `ERROR` |
| `analytics cost` rises despite cheap primary tier | High fallback or schema-repair rate hidden behind `status: OK` roots | Inspect `traces spans list --type LLM` counts per trace and `analytics waste` |
| Batch of 10,000 items pushed into a single trace (`dlq` or partial spans) | Entire batch wrapped in one mega-trace | Emit one trace per item (or small micro-batch) grouped under one batch `session_id` |
| `llm.model_name` missing or generic `"router"` on raw-HTTP gateway calls | Custom router omitted `neatlogs.llm.model_name` / `neatlogs.llm.provider` | Populate canonical `neatlogs.llm.model_name`, `provider`, and token counts per attempt |
| Invalid JSON outputs pass silently in production | No `GUARDRAIL` validation span or detection rule | Emit `GUARDRAIL` span on schema check and wire a detection + alert on parse failures |
