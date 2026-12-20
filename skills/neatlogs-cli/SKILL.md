---
name: neatlogs-cli
description: Inspect NeatLogs traces, sessions, incidents, detections, analytics, alerts, prompts, datasets, and evals with standalone neatlogs-cli@0.3.0. Covers binary disambiguation, auth isolation, pagination, exit codes, and 15 AI archetypes.
---

# NeatLogs CLI (`neatlogs-cli@0.3.0`)

Use this skill for **cloud project readback and operations** via standalone **`neatlogs-cli@0.3.0`**. For app instrumentation or trace export, use `neatlogs-py`, `neatlogs-ts`, `neatlogs-go`, or `neatlogs-ingest`.

## 1. Binary Disambiguation

Two npm packages ship a `neatlogs` binary; verify which resolves first:
- **`neatlogs-cli` (`0.3.0`)**: standalone Public API CLI (`npx neatlogs-cli@0.3.0 --version` or `npm install --global neatlogs-cli@0.3.0`).
- **`neatlogs` (TypeScript SDK)**: provides `neatlogs doctor` only, not Public API reads.

```bash
command -v neatlogs && neatlogs --version
npx neatlogs-cli@0.3.0 --version
```

## 2. Host & Credential Isolation

Target only the **dashboard/app origin** (`/api/v1/public/*`): `https://app.neatlogs.com`, `https://eu.app.neatlogs.com`, `https://staging.neatlogs.com`, `https://dev.neatlogs.com`, or an enabled localhost dev profile. Never send Public API reads to `ingest.neatlogs.com`, `eu.ingest.neatlogs.com`, or `/api/traces/v3/*`.

- **Never use `nli_*` or `NEATLOGS_API_KEY` for CLI reads.** Keep it solely for SDK trace export.
- **Never pass tokens or keys as CLI flag arguments**, in chat, logs, or repo files.
- **Humans (OAuth):** pass `--host`, `--profile`, and `--credential-source profile`.
- **Agents / CI:** expose an expiring `nlsa_` token in `NEATLOGS_TOKEN` from a secret store and pass `--credential-source token`.
- **Discovery (`projects list`):** never pass `--project` or `NEATLOGS_PROJECT_ID`; strip it per process with `env -u NEATLOGS_PROJECT_ID`.

```bash
NEATLOGS_CLI_HOST='https://app.neatlogs.com'
NEATLOGS_CLI_PROFILE='neatlogs-us'
BASE=(neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" --credential-source profile)
neatlogs --host "$NEATLOGS_CLI_HOST" profile list
"${BASE[@]}" auth login --device --scope context:read observability:read offline_access
env -u NEATLOGS_PROJECT_ID "${BASE[@]}" projects list --json
NEATLOGS_CLI_PROJECT='<project-uuid>'
"${BASE[@]}" --project "$NEATLOGS_CLI_PROJECT" whoami --json
```

If only `NEATLOGS_API_KEY` exists, stop and report CLI readback **blocked (waiting on human OAuth login or scoped service token)** without editing `.env`.

## 3. Shipped `0.3.0` Command Routing

Keep `--host`, `--project`, and `--credential-source` (plus `--profile` for OAuth) consistent on every command:

| Group | Shipped `0.3.0` commands | Primary use |
| --- | --- | --- |
| Auth & Profile | `auth login --device`, `auth status`, `auth logout`, `profile list/set/show/use`, `projects list/current/context`, `whoami` | Profiles, discovery, scopes |
| Traces | `traces list`, `traces get`, `traces context <id> --wait`, `traces spans list/get`, `traces raw-spans`, `traces payload`, `traces search`, `traces diagnostics`, `traces export` | Waterfall, anomalies, spans |
| Sessions | `sessions list`, `sessions get <id>`, `sessions export` | `sessionId`, `traceCount`, `traceName` |
| Incidents | `incidents list`, `incidents get`, `incidents evidence`, `incidents investigations`, `incidents investigate`, `incidents comments` | Cloud incidents (`schema search incidents`) |
| Detections | `detections list/get/preview/results/hits/trends/trace/backfill`, `detections code validate`, `detections trace-rules validate`, `detections create/update/enable/disable` | Authoring, backfills, calibration |
| Alerts | `alerts list/get/history/changes/fire-evidence`, `alerts create/update/enable/disable`, `alerts test <id> --mode dry-run` | Rules, history, dry-run tests |
| Analytics | `analytics kpis/chart/cost/time/errors/detections/tools/waste/facets/compare/export` | Spend, latency, errors, waste |
| Prompts | `prompts list/get/history/changelog/diff/compare/labels/tags` | Registry & version diffs |
| Evals & Datasets | `evals list/get/run/status/compare/gates/stats`, `evaluators list/get/preview/run`, `datasets list/get/cases/from-traces` | Datasets, evals, regressions |
| Skills & MCP | `skills list/get/import`, `mcp status/list/login/connect` | Hosted skills & MCP custody |
| Schema & API | `schema list`, `schema search <q>`, `schema show <op>`, `api <op>` | Offline OpenAPI & discovery |

Verify commands with `neatlogs --help` or `neatlogs schema search <q>`; never assume unshipped future commands exist.

## 4. JSON Envelope, Pagination & Exit Codes

- **Output:** `--json` returns `{ success, requestId, data }` (`data.page` holds `limit`, `hasMore`, `nextCursor`); `--jsonl` streams items; `--fields a,b` projects up to 32 fields.
- **Pagination:** pass `--cursor <nextCursor>` until `null`, or bounded `--all --max-items <1-1000>`. Label truncated reads partial.
- **Exit codes:** `0` ok, `1` eval gate failed, `2` usage, `3` auth (`UNAUTHORIZED`), `4` scope/role, `5` not found, `6` conflict (`TRACE_PROCESSING` on `--wait`—retry boundedly), `7` rate-limited, `8` timeout/network, `10` missing `--confirm`, `11` server error.

## 5. Modular References

- **Core:** [Auth & profiles](references/auth-and-profiles.md), [Trace & session readback](references/trace-and-session-readback.md), [Fleet cost & health](references/fleet-cost-and-health.md), [Prompts & evals](references/prompts-and-evals.md)
- **15 AI Archetypes:** [1–2 Chat & RAG](references/archetype-rag-conversational.md), [3–4 ReAct & HITL](references/archetype-tool-react-hitl.md), [5–6 Multi-agent & swarm](references/archetype-multi-agent-swarm.md), [7–8 Coding harness & sandbox](references/archetype-coding-sandbox.md), [9–10 Voice & multimodal](references/archetype-voice-multimodal.md), [11 Browser & computer-use](references/archetype-browser-computer-use.md), [12–13 Durable & scheduled](references/archetype-durable-background.md), [14–15 Cascade & extraction](references/archetype-cascade-extraction.md)
