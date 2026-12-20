# Post-Instrumentation CLI Readability Gate

Instrumentation is **not** complete after a build or exporter flush. Prove runtime capture and trace readability on a real workflow first.

## Step 1 — SDK Doctor Proof

Complete the language skill's `## Safety gate` first:

1. Local Doctor (`--local --json`) passes (`neatlogs.doctor/v2`, matching `runtime.language`, `runtime.schema_version: "2"`).
2. With separate explicit user approval, run Doctor probe (`--probe --json`) to confirm four-span ingest and readback.
3. Doctor proves only the controlled SDK fixture; verify the real workflow in Steps 2–3.

## Step 2 — CLI Auth Boundary (`neatlogs-cli` `0.3.0`)

Terminal readback uses standalone **`neatlogs-cli` (`>= 0.3.0`)** against the **dashboard/app host** (`https://app.neatlogs.com`, `https://eu.app.neatlogs.com`, `https://staging.neatlogs.com`, or `https://dev.neatlogs.com`).

- **Never send an SDK ingest key (`nli_*` / `NEATLOGS_API_KEY`) to CLI public API reads.**
- **Never edit `.env`** for CLI credentials, and never put tokens in args, logs, or output.
- Use one explicit credential source:
  - OAuth profile: `--credential-source profile --profile "$NEATLOGS_CLI_PROFILE"`
  - Service token: `--credential-source token` with env `NEATLOGS_TOKEN`
- **If only `NEATLOGS_API_KEY` exists**, stop and report this gate **`blocked` (waiting on human OAuth login)** without editing `.env`; ask the user to log in or check the dashboard.

Confirm CLI version and project access first:

```bash
neatlogs --version
neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT" whoami --json
```

*(For token runs, replace `--profile "$NEATLOGS_CLI_PROFILE" --credential-source profile` with `--credential-source token`.)*

## Step 3 — 4-Case Readability Verification

Exercise one real workflow (2+ turns for chat apps), flush/shutdown cleanly, then run these `neatlogs-cli` `0.3.0` checks:

### Case 1 — Workflow & Session List Hygiene (`sessions list`)

```bash
neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT" \
  sessions list --limit 10 --json
```

Verify live (`live_verified`): low-cardinality `workflowName` (`2–25`/project), immutable `sessionId` grouping, expected `traceCount`, and zero `/health` or non-AI CRUD noise. On `0.3.0`, `sessions list`/`traces context` do not yet return `sessionName` — verify PII-safe root-only `neatlogs.session.name` (`<= 255` scalars, never raw prompts) statically at the root-span emission site (`doc_verified`; confirm `sessionName` in CLI JSON automatically on `0.4.0+` against an `S7`-enabled host).

### Case 2 — Multi-Turn Session Grouping (`sessions get`)

```bash
neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT" \
  sessions get "<session-id>" --limit 20 --json
```

Verify live (`live_verified`): all test turns group under one `sessionId` with matching `traceCount` and distinct per-turn `trace.name` titles (never `"turn"` or verbatim `workflowName`).

### Case 3 — Trace Waterfall & Anomaly Check (`traces context`)

```bash
neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT" \
  traces context "<trace-id>" --wait --json
```

Verify live (`live_verified`): finalized status (exit `6` / `TRACE_PROCESSING`: retry boundedly or report pending/blocked), one meaningful `WORKFLOW` root with distinct `trace.name`, expected `AGENT`/`LLM`/`TOOL`/`RETRIEVER` tree, zero duplicate or `HTTP` AI spans, populated I/O, and no anomalies.

### Case 4 — Boundary Continuity & Honest Disposition

- For cross-service (`A8`) flows, verify live (`live_verified`) in `traces context` that caller and callee share `trace_id` with expected `sessionId`, `workflowName`, and per-turn `trace.name`. On `0.3.0` (`sessionName` not yet returned), verify child-session `neatlogs.session.name` reset statically at the root-span emission site (`doc_verified`; confirm `sessionName` in CLI JSON on `0.4.0+` + `S7`).
- Report each check as **passed**, **failed**, **blocked**, or **not run**. Never claim completion with an unverified real trace.
