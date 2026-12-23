# Post-Instrumentation CLI Readability Gate

Instrumentation is **not** complete after a build or exporter flush. Prove runtime capture and trace readability on a real workflow first.

## Step 1 — SDK Doctor Proof

Complete the language skill's `## Safety gate` first (`neatlogs-ingest` direct HTTP/OTLP users have no SDK Doctor and skip to Step 2):

1. Local Doctor (`--local --json`) passes (`neatlogs.doctor/v2`, matching `runtime.language`, `runtime.schema_version: "2"`).
2. With separate explicit user approval, run Doctor probe (`--probe --json`) to confirm four-span ingest and readback.
3. Doctor proves only the controlled SDK fixture; verify the real workflow in Steps 2–3.

## Step 2 — CLI Auth Boundary (`neatlogs-cli` `0.4.0`)

Terminal readback uses standalone **`neatlogs-cli` (`>= 0.4.0`)** (distinct from the TS SDK's `neatlogs` Doctor binary) against the **dashboard/app host** (`https://{app,eu.app,staging,dev}.neatlogs.com`). Check `npm view neatlogs-cli@0.4.0 version` before installing or invoking `neatlogs-cli`; if unpublished and no local `0.4.0` binary exists, report CLI `0.4.0` commands **blocked** pending npm publication rather than claiming an upgrade or failing blindly.

- **Never send an SDK ingest key (`nli_*` / `NEATLOGS_API_KEY`) to CLI reads.** `0.4.0` fails fast locally with exit `3` (`INVALID_CREDENTIAL`, `0` wire bytes).
- **Never edit `.env`** for CLI credentials or put tokens in args, logs, or output.
- Pass one explicit source: `--credential-source profile --profile "$NEATLOGS_CLI_PROFILE"` (keychain OAuth; headless uses `auth login --device --no-wait` / `--wait`, exit `14` pending) or `--credential-source token` with `NEATLOGS_TOKEN`.
- **If only `NEATLOGS_API_KEY` exists**, stop and report **`blocked` (waiting on human OAuth login)** without editing `.env`; ask the user to log in or check the dashboard.

Confirm binary, unauthenticated `ping`, and project access first:

```bash
neatlogs --version
neatlogs --host "$NEATLOGS_CLI_HOST" ping
BASE=(neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT")
"${BASE[@]}" whoami --json
```

*(Token runs: pass `--credential-source token` without `--profile`.)*

## Step 3 — 4-Case Readability Verification

Exercise one real workflow (2+ turns for chat apps), flush/shutdown cleanly, then run these `0.4.0` checks:

### Case 1 — Workflow & Session List Hygiene (`sessions list`)

```bash
"${BASE[@]}" sessions list --limit 10 --json
```

Verify live (`live_verified`): low-cardinality `workflowName` (`2–25`/project), immutable `sessionId`, expected `traceCount`, zero `/health` or CRUD noise, and PII-safe `sessionName` (`<= 255` scalars, never raw prompts) when CLI `Prefer: return=session-name` and host `SESSION_TITLE_ROLLUP_ENABLED` negotiation are enabled; if omitted by either side, inspect root span names or record static `neatlogs.session.name` emission (`doc_verified`).

### Case 2 — Multi-Turn Session Grouping (`sessions get`)

```bash
"${BASE[@]}" sessions get "<session-id>" --limit 20 --json
```

Verify live (`live_verified`): all turns group under one `sessionId` with matching `traceCount`, expected `sessionName` (when returned), and distinct per-turn `traceName` titles (never `"turn"` or verbatim `workflowName`).

### Case 3 — Trace Waterfall & Anomaly Check (`traces context`)

```bash
"${BASE[@]}" traces context "<trace-id>" --wait --json
```

Verify live (`live_verified`): finalized status (exit `6` / `TRACE_PROCESSING`: retry boundedly or report pending/blocked), one meaningful `WORKFLOW` root with distinct `name`, expected `AGENT`/`LLM`/`TOOL`/`RETRIEVER` tree, zero duplicate or `HTTP` AI spans, populated I/O, and no anomalies.

### Case 4 — Boundary Continuity & Honest Disposition

- For cross-service (`A8`) flows, verify live (`live_verified`) in `traces context` and `sessions get --json` that caller and callee share `trace_id`, `session_id`, `workflow`, per-turn `name`, and child-session `sessionName` reset (or inspect root span names / static child `neatlogs.session.name` as `doc_verified` when negotiation is disabled).
- Report each check as **passed**, **failed**, **blocked**, or **not run**. Never claim completion with an unverified real trace.
