# Post-Instrumentation CLI Readability Gate

Instrumentation is **not** complete after a local build or exporter flush. Prove both runtime capture and trace readability on a real exercised workflow before reporting completion.

## Step 1 — SDK Doctor Proof

Complete the language skill's `## Safety gate` first:

1. Local Doctor (`--local --json`) passes with `format_version: "neatlogs.doctor/v2"`, matching `runtime.language`, and `runtime.schema_version: "2"`.
2. With separate explicit user approval, run authenticated Doctor probe (`--probe --json`) to confirm controlled four-span ingest and readback.
3. Doctor proves only the controlled SDK fixture. Verify the real workflow in Step 2 and Step 3.

## Step 2 — CLI Auth Boundary (`neatlogs-cli` `0.3.0`)

Terminal readback uses standalone **`neatlogs-cli` (`>= 0.3.0`)** against the **dashboard/app host** (`https://app.neatlogs.com`, `https://eu.app.neatlogs.com`, `https://staging.neatlogs.com`, or `https://dev.neatlogs.com`).

- **Never send an SDK ingest key (`nli_*` / `NEATLOGS_API_KEY`) to CLI public API reads.**
- **Never edit `.env`** to add or swap CLI credentials, and never put tokens in CLI arguments, logs, or output.
- Use one explicit credential source:
  - Human OAuth profile: `--credential-source profile --profile "$NEATLOGS_CLI_PROFILE"`
  - Service token: `--credential-source token` with `NEATLOGS_TOKEN` in the process environment
- **If neither CLI credential is available** (only `NEATLOGS_API_KEY` exists), **stop and report this gate as `blocked` (waiting on human OAuth login)** without editing `.env`, and ask the user to log in or verify in the dashboard.

Confirm CLI version and project access first:

```bash
neatlogs --version
neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT" whoami --json
```

*(For service-token runs, replace `--profile "$NEATLOGS_CLI_PROFILE" --credential-source profile` with `--credential-source token`.)*

## Step 3 — 4-Case Readability Verification

Exercise one representative real workflow (two or more turns for conversational apps), flush/shutdown cleanly, then run these four `neatlogs-cli` `0.3.0` checks:

### Case 1 — Workflow & Session List Hygiene (`sessions list`)

```bash
neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT" \
  sessions list --limit 10 --json
```

Confirm low-cardinality workflow names (`2–25`/project), immutable `session_id`, PII-safe `session_name` (`<= 255` scalars, never raw user prompts), and zero `/health` or non-AI CRUD noise.

### Case 2 — Multi-Turn Session Grouping (`sessions get`)

```bash
neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT" \
  sessions get "<session-id>" --limit 20 --json
```

Confirm all test turns group under one `<session-id>` with distinct per-turn trace titles (never `"turn"` or verbatim `workflow_name`).

### Case 3 — Trace Waterfall & Anomaly Check (`traces context`)

```bash
neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT" \
  traces context "<trace-id>" --wait --json
```

Confirm finalized status (if exit `6` / `TRACE_PROCESSING`, retry boundedly or report pending/blocked), one meaningful `WORKFLOW` root, expected `AGENT`/`LLM`/`TOOL`/`RETRIEVER` tree, zero duplicate spans, zero `HTTP` AI spans, populated I/O, and no anomalies.

### Case 4 — Boundary Continuity & Honest Disposition

- For cross-service (`A8`) flows, confirm caller and callee share one `trace_id` in `traces context` and that any new child `session_id` resets `neatlogs.session.name`.
- Report each check honestly as **passed**, **failed**, **blocked**, or **not run**. Never claim completion while the real workflow trace stays unverified.
