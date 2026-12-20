# Post-Instrumentation CLI Readability Gate

Instrumentation is **not** complete after a build or exporter flush. Prove runtime capture and trace readability on a real workflow first.

## Step 1 — SDK Doctor Proof

Complete the language skill's `## Safety gate` first (`neatlogs-ingest` direct HTTP/OTLP users have no SDK Doctor and skip to Step 2):

1. Local Doctor (`--local --json`) passes (`neatlogs.doctor/v2`, matching `runtime.language`, `runtime.schema_version: "2"`).
2. With separate explicit user approval, run Doctor probe (`--probe --json`) to confirm four-span ingest and readback.
3. Doctor proves only the controlled SDK fixture; verify the real workflow in Steps 2–3.

## Step 2 — CLI Auth Boundary (`neatlogs-cli` `0.3.0`)

Terminal readback uses standalone **`neatlogs-cli` (`>= 0.3.0`)** against the **dashboard/app host** (`https://app.neatlogs.com`, `https://eu.app.neatlogs.com`, `https://staging.neatlogs.com`, or `https://dev.neatlogs.com`). Confirm via `npx neatlogs-cli@0.3.0 --version`—standalone `neatlogs-cli` is distinct from the TS SDK's `neatlogs` Doctor binary.

- **Never send an SDK ingest key (`nli_*` / `NEATLOGS_API_KEY`) to CLI public API reads.**
- **Never edit `.env`** for CLI credentials, and never put tokens in args, logs, or output.
- Pass one explicit source: `--credential-source profile --profile "$NEATLOGS_CLI_PROFILE"` (OAuth) or `--credential-source token` with env `NEATLOGS_TOKEN`.
- **If only `NEATLOGS_API_KEY` exists**, stop and report **`blocked` (waiting on human OAuth login)** without editing `.env`; ask the user to log in or check the dashboard.

Confirm version and project access first (`BASE` sets the shared host/auth/project flags):

```bash
neatlogs --version
BASE=(neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT")
"${BASE[@]}" whoami --json
```

*(For token runs, replace `--profile "$NEATLOGS_CLI_PROFILE" --credential-source profile` with `--credential-source token`.)*

## Step 3 — 4-Case Readability Verification

Exercise one real workflow (2+ turns for chat apps), flush/shutdown cleanly, then run these `0.3.0` checks:

### Case 1 — Workflow & Session List Hygiene (`sessions list`)

```bash
"${BASE[@]}" sessions list --limit 10 --json
```

Verify live (`live_verified`): low-cardinality `workflowName` (`2–25`/project), immutable `sessionId` grouping, expected `traceCount`, and zero `/health` or non-AI CRUD noise. On `0.3.0`, `sessions list`/`traces context` omit `sessionName`—verify PII-safe root-only `neatlogs.session.name` (`<= 255` scalars, never raw prompts) statically at emission (`doc_verified`; confirm `sessionName` in JSON on `0.4.0+` + `S7`).

### Case 2 — Multi-Turn Session Grouping (`sessions get`)

```bash
"${BASE[@]}" sessions get "<session-id>" --limit 20 --json
```

Verify live (`live_verified`): all test turns group under one `sessionId` with matching `traceCount` and distinct per-turn `traceName` titles (never `"turn"` or verbatim `workflowName`).

### Case 3 — Trace Waterfall & Anomaly Check (`traces context`)

```bash
"${BASE[@]}" traces context "<trace-id>" --wait --json
```

Verify live (`live_verified`): finalized status (exit `6` / `TRACE_PROCESSING`: retry boundedly or report pending/blocked), one meaningful `WORKFLOW` root with distinct `name`, expected `AGENT`/`LLM`/`TOOL`/`RETRIEVER` tree, zero duplicate or `HTTP` AI spans, populated I/O, and no anomalies.

### Case 4 — Boundary Continuity & Honest Disposition

- For cross-service (`A8`) flows, verify live (`live_verified`) in `traces context` that caller and callee share `trace_id` with expected `session_id`, `workflow`, and per-turn `name`. On `0.3.0`, verify child-session `neatlogs.session.name` reset statically at emission (`doc_verified`; confirm `sessionName` in JSON on `0.4.0+` + `S7`).
- Report each check as **passed**, **failed**, **blocked**, or **not run**. Never claim completion with an unverified real trace.
