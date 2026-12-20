# Incident Root-Cause & Fix Verification Workflow (`neatlogs-cli@0.3.0`)

Use this reference to classify AI incident root causes, quantify blast radius, verify fixes offline and in `dev`/staging, and close the loop cleanly without unshipped CLI commands.

## 1. Correlating Signals Across `0.3.0` Surfaces

Start from whichever entry trigger fired, then link all four layers:

1. **Trigger & Incident Signal Discovery:**
   - From hosted MCP incident inspection: check `neatlogs mcp status` (or `neatlogs mcp proxy --endpoint <url> --issuer <url> --client-id <id>`) to pull linked trace IDs from hosted incident tools, then inspect those traces via `neatlogs-cli@0.3.0`.
   - From an alert fire window: `alerts history --alert-rule-id <uuid> --start-time <ts1> --end-time <ts2> --json` -> `traces list --from <ts1> --to <ts2> --status ERROR --json` and `traces search <query> --from <ts1> --to <ts2> --json`.
   - From a detection spike: `detections get <detection-id> --json` -> `detections hits <detection-id> --limit 25 --json` or `detections results <detection-id> --from <ts> --to <ts> --json`.
2. **Trace, Span & Evaluation Evidence:**
   - Run `traces context <trace-id> --wait --json` for finalized waterfall, `invoked_tools`, `anomalies`, `duration_ms`, and `total_cost_usd`.
   - Run `traces spans list <trace-id> --status ERROR --limit 50 --json` to pinpoint exact failing spans; run `traces spans list <trace-id> --all --max-items 500 --json` whenever `partial_span_page: true`.
   - Run `traces evaluations <trace-id> --json` to inspect attached evaluation scores.
   - Use `traces payload <trace-id> <span-id> --fields input,output --json` **only** when safe metadata is insufficient and the user authorized payload access; keep payloads redacted and local.
   - Compare a healthy baseline trace against a failing trace side by side using `traces context <trace-id> --wait --json` and `traces spans list <trace-id> --limit 50 --json` (or `traces get <trace-id> --wait --json`).
3. **Session & Fleet Blast Radius:**
   - Inspect `sessions list --workflow <workflow> --limit 20 --json` and `sessions get <session-id> --limit 25 --json` to see whether the failure began on Turn 1 or mid-conversation (context drift, compaction loss, or tool-state corruption).
   - Quantify fleet impact by running `analytics kpis`, `analytics errors`, `analytics tools`, `analytics time`, `analytics cost`, and `analytics waste` across both a baseline `--from`/`--to` window and the incident `--from`/`--to` window scoped by `--workflow`.
4. **Prompt / Code / Model Change Correlation:**
   - Check recent prompt edits with `prompts list --json`, `prompts history <prompt-id> --json`, and `prompts diff <from-id> <to-id> --json`.
   - Check recent alert/detection edits with `alerts changes <alert-rule-id> --json` and `detections history <detection-id> --json`.

## 2. AI Failure Taxonomy & Typical Root Causes

| Category | Evidence pattern in `0.3.0` | Typical root cause |
| --- | --- | --- |
| **Model / Provider Regression** | `LLM` spans show spikes in `ERROR`, timeouts, or `finish_reason` shifts after prompt/model change | Provider outage, rate limit, deprecated model ID, or prompt regression (`prompts diff`) |
| **Tool / Integration Failure** | `analytics tools` error spike; `TOOL` spans fail with schema/HTTP errors before `LLM` retry loops | Upstream API change, bad tool parameter schema, missing timeout, or auth expiry |
| **Agent Loop / Token Waste** | `traces context` shows repeating `LLM` -> `TOOL` cycles and `analytics waste` surge | Missing max-step cap, unhelpful tool error message causing retries, or broken stop condition |
| **RAG / Context Degradation** | `RETRIEVER` returns empty/low-score docs or `RERANKER` fails, causing hallucinated answers | Index staleness, embedding model mismatch, filter bug, or context truncation |
| **Telemetry / Pipeline Issue** | `finalization_status: "dlq"` or missing child spans (`traces raw-spans`) | Oversized span payloads, broken W3C `traceparent`, or missing exporter shutdown flush |

## 3. Verification & Safe State Updates

1. **Synthesize a minimal reproduction:** capture a **synthetic, PII-free** test case that reproduces the failure locally (never commit raw customer trace payloads into unit tests or datasets).
2. **Validate the fix:** run unit/integration tests and, when evaluation checks exist, compare baseline vs. candidate via `evals run <file> --dataset <id> --label <label>` + `evals compare <baseline-run> <candidate-run> --new-failures-only --json`.
3. **Verify post-fix traces live:** after deploying to `dev`/staging, exercise the repaired flow and confirm clean finalized traces with `traces context <trace-id> --wait --json` and zero new `detections hits`.
4. **Authorized incident publication only:** in `0.3.0`, `incidents publish --request-stdin` and `incidents publish-review --request-stdin` are the only two `incidents` CLI subcommands; run either only after explicit owner approval, reusing a saved `--idempotency-key <uuid>` on retries.
5. **Report cleanly:** list verified facts (`trace_id`, `span_id`, counts), root cause, fix commit/test evidence, and every check marked **passed**, **failed**, **blocked**, or **not run**.
