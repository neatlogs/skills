---
name: neatlogs-telemetry-audit
description: Use when auditing an already-instrumented codebase and live NeatLogs traces or sessions against the 6-level semantic naming contract and 4-case neatlogs-cli@0.4.0 readability gate. Detects raw prompt titles, root-equals-workflow collapse, missing sessions, child-session title leakage, unredacted PII/secrets, orphan or duplicate spans, and missing token/model attributes.
---

# NeatLogs Telemetry Audit

Use this skill to audit an **existing** NeatLogs integration—both statically in source code and live via **`neatlogs-cli@0.4.0`**—and produce an evidence-backed remediation checklist before changing instrumentation.

## 1. Audit Preconditions & Auth Boundary

1. Confirm the CLI binary (`command -v neatlogs && neatlogs --version` or `npx neatlogs-cli@0.4.0 --version`) is standalone `neatlogs-cli@0.4.0`, not the TypeScript SDK's `neatlogs` Doctor executable, and verify host reachability with unauthenticated `neatlogs --host "$NEATLOGS_CLI_HOST" ping`.
2. Target the **dashboard/app host** (`https://app.neatlogs.com`, `https://eu.app.neatlogs.com`, `https://staging.neatlogs.com`, or `https://dev.neatlogs.com`), never an SDK ingest host.
3. Use `--credential-source profile --profile "$NEATLOGS_CLI_PROFILE"` (keychain OAuth; headless uses `auth login --device --no-wait` / `--wait`, exit `14` pending) or `--credential-source token` with `NEATLOGS_TOKEN` (expiring `nlsa_` token). **Never send `nli_*` / `NEATLOGS_API_KEY` to CLI reads** (`0.4.0` fails fast locally with exit `3`, `0` wire bytes), never put tokens in CLI arguments, and never edit `.env`.
4. If only `NEATLOGS_API_KEY` is present, complete the **static source audit** (`doc_verified`) and mark live CLI checks **blocked (waiting on human OAuth login or scoped service token)**.

## 2. Static Repository Audit (`file:line`)

Scan all AI entry points, wrappers, decorators, and manual spans before touching code:

1. **6-Level Naming Contract:**
   - **Workflow (`2–25`/project):** verify low-cardinality `neatlogs.workflow_name` / `neatlogs.workflow.name` with zero request IDs, user IDs, or HTTP route explosions.
   - **Session ID & Title:** verify immutable opaque `neatlogs.session.id` reused across turns and optional root-only `neatlogs.session.name` (`<= 255` Unicode scalars) sourced from safe metadata—**never** raw user prompts.
   - **Trace Title:** verify distinct per-turn/per-run root `span.name` (`"<Safe Title> · Turn <N>"`), never echoing `workflow_name` verbatim or bare `"turn"` / `"chat"` / `"run"`.
   - **Cross-service (`A8`) child-session reset:** when a callee opens a **new** `session_id`, confirm it explicitly sets or clears `neatlogs.session.name` so it cannot inherit the parent's title.
2. **Capture Ownership & Exclusions:**
   - Exactly **one** capture owner per LLM/tool/retriever call (no wrapper + manual `LLM` span stacking).
   - Zero `/health`, `/metrics`, static assets, CORS preflight, or non-AI CRUD middleware roots.
   - Canonical `neatlogs.retriever.*` (never legacy `neatlogs.retrieval.*`); manual/raw-HTTP `LLM` spans populate `neatlogs.llm.model_name`, `provider`, `input`, `output`, and `token_count.{prompt,completion,total}`.
   - PII & secret hygiene: redact bearer tokens, API keys, passwords, and sensitive customer fields before span capture; confirm exporter `flush()`/`shutdown()` on worker/serverless teardown.

## 3. Live 4-Case CLI Readability Audit (`neatlogs-cli@0.4.0`)

```bash
neatlogs --host "$NEATLOGS_CLI_HOST" ping
BASE=(neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT")

# Verify project binding & scopes first
"${BASE[@]}" whoami --json

# Case 1 — Workflow cardinality & session hygiene (negotiated Prefer: return=session-name)
"${BASE[@]}" analytics facets --from '<rfc3339-start>' --to '<rfc3339-end>' \
  --field workflowName --limit 50 --json
"${BASE[@]}" sessions list --limit 20 --json

# Case 2 — Multi-turn grouping, sessionName & distinct per-turn traceName
"${BASE[@]}" sessions get '<session-id>' --limit 20 --json

# Case 3 — Finalized waterfall, diagnostics, anomalies & full span tree
"${BASE[@]}" traces context '<trace-id>' --wait --json
"${BASE[@]}" traces diagnostics '<trace-id>' --json
"${BASE[@]}" traces spans list '<trace-id>' --all --max-items 500 --json
```

*(CLI builds supporting session-title negotiation send `Prefer: return=session-name` on `sessions list`/`get` and return `sessionName` when `SESSION_TITLE_ROLLUP_ENABLED` is enabled on the target host; if `sessionName` is omitted because either the CLI build or host has not enabled negotiation, inspect root span names or verify root-only `neatlogs.session.name` statically as `doc_verified`.)*

## 4. Defect Matrix & Honest Reporting

Every finding must cite concrete `file:line` or exact `trace_id`/`session_id` evidence:

- **Critical (P0/P1):** unredacted PII/secrets in span I/O or titles, raw user prompts in `neatlogs.session.name` / root `span.name`, `finalization_status: "dlq"`, missing spans from un-flushed workers, or duplicate `LLM` capture owners inflating cost/tokens.
- **High (P2):** `root == workflow` or `"turn"`/`"chat"` collapse, rotating/missing `session_id`, workflow cardinality `> 25`, `/health` noise, orphan spans (`traces raw-spans` when authorized), child-session title inheritance, or missing model/token attributes on manual LLM spans.
- Report each check separately as **passed**, **failed**, **blocked**, or **not run**. Remember `traces spans list` reads the finalized projection (`spans_simplified`), not raw emitted roots; mark emitted topology unverified unless `traces raw-spans` ran.

Load [the full audit checklist & remediation playbook](references/audit-checklist-and-remediation.md) for severity rules, grep patterns, and exact per-defect fix patterns.
