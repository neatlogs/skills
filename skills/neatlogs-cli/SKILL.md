---
name: neatlogs-cli
description: Inspect NeatLogs traces, sessions, fixes, findings, incidents, detections, analytics, alerts, prompts, datasets, evals, and agent guides with standalone neatlogs-cli@0.4.0. Covers binary disambiguation, ping, auth isolation, --dry-run, exit codes 0..15, and 15 AI archetypes.
---

# NeatLogs CLI (`neatlogs-cli@0.4.0`)

Use this skill for **cloud project readback, triage, and operations** via standalone **`neatlogs-cli@0.4.0`**. For app instrumentation or OTLP export, use `neatlogs-py`, `neatlogs-ts`, `neatlogs-go`, or `neatlogs-ingest`.

## 1. Binary Disambiguation & Reachability

Two npm packages ship `neatlogs`: standalone **`neatlogs-cli@0.4.0`** (Public API CLI) and **`neatlogs`** (TypeScript SDK, `neatlogs doctor` only). Before installing or invoking `neatlogs-cli`, check `npm view neatlogs-cli@0.4.0 version`; if unpublished and no local `0.4.0` binary exists, report CLI `0.4.0` commands **blocked** pending npm publication rather than claiming an upgrade or failing blindly. Verify reachability with unauthenticated `ping` (`0` headers, `GET /api/v1/public/ping`):

```bash
command -v neatlogs && neatlogs --version
npm view neatlogs-cli@0.4.0 version
npx neatlogs-cli@0.4.0 --version
neatlogs --host 'https://app.neatlogs.com' ping
```

## 2. Host, Credential Isolation & Global Flags

Target only the **dashboard/app origin** (`/api/v1/public/*`): `https://app.neatlogs.com`, `https://eu.app.neatlogs.com`, `https://staging.neatlogs.com`, `https://dev.neatlogs.com`, or an enabled localhost profile. Never send Public API reads to `ingest.neatlogs.com`, `eu.ingest.neatlogs.com`, or `/api/traces/v3/*`.

- **Never use `nli_*` or `NEATLOGS_API_KEY` for CLI reads.** `0.4.0` fails fast locally with exit `3` (`INVALID_CREDENTIAL`, `0` wire bytes). Never pass tokens in CLI args, chat, logs, or repo files.
- **Humans (keychain OAuth):** pass `--host`, `--profile`, and `--credential-source profile`. Headless sessions use two-phase Device OAuth (`auth login --device --no-wait` exits `14` pending; resume via `auth login --device --wait`).
- **Agents / CI:** pass an expiring `nlsa_` token via env `NEATLOGS_TOKEN` with `--credential-source token`.
- **Global flags:** `--dry-run` previews online Public API requests and `ping` offline with zero network I/O (not local/auth/agent/mcp/guest/schema/eval-runner commands), `--debug` logs redacted diagnostics to stderr, and `--allow-file-custody` permits protected custody files (`auth login --allow-file-credentials` enables protected credential fallback only when no OS keychain works).
- **Discovery:** strip `--project` and `NEATLOGS_PROJECT_ID` (`env -u NEATLOGS_PROJECT_ID`) before `projects list`.

```bash
NEATLOGS_CLI_HOST='https://app.neatlogs.com'
NEATLOGS_CLI_PROFILE='neatlogs-us'
BASE=(neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" --credential-source profile)
"${BASE[@]}" auth login --device --no-wait --scope context:read observability:read offline_access
# After browser approval:
"${BASE[@]}" auth login --device --wait --timeout 120
env -u NEATLOGS_PROJECT_ID "${BASE[@]}" projects list --json
NEATLOGS_CLI_PROJECT='<project-uuid>'
"${BASE[@]}" --project "$NEATLOGS_CLI_PROJECT" whoami --json
```

If only `NEATLOGS_API_KEY` exists, stop and report CLI readback **blocked (waiting on human OAuth login or scoped service token)** without editing `.env`.

## 3. Command Routing (`0.4.0`)

Keep `--host`, `--project`, and `--credential-source` consistent across commands; load the matching reference for exact subcommands and flags:

| Domain | Highlights in `0.4.0` | Reference |
| --- | --- | --- |
| Auth, Workspace & Agent | `ping`, `auth`, `profile`, `projects context`, `whoami`, `agent` (guide, install, list, check), `schema`, `api`, `mcp` | [Auth, profiles & agent guides](references/auth-and-profiles.md) |
| Traces & Sessions | `traces` (context, diagnostics, compare, `traces log` up to 700 KiB, spans, raw-spans, payload), `sessions` (list/get return `sessionName` when CLI `Prefer: return=session-name` and host `SESSION_TITLE_ROLLUP_ENABLED` are enabled) | [Trace & session readback](references/trace-and-session-readback.md) |
| Fixes, Findings & Incidents | `fixes` (alias `triage`), `findings create`, `incidents` (list, get, evidence, investigations, publish) | `neatlogs-incident-triage` |
| Fleet & Alerts | `analytics` (kpis, chart, cost, time, errors, tools, waste, facets, compare), `alerts` (history, fire-evidence, test), `detections` | [Fleet cost & health](references/fleet-cost-and-health.md) |
| Prompts & Evals | `prompts` (history, diff, compare), `evals` (run, status, compare, gates), `evaluators`, `datasets` | [Prompts & evals](references/prompts-and-evals.md) |

Preview writes with `--dry-run`, verify flags via `neatlogs --help` or `neatlogs schema search <q>`, and never invent commands outside `0.4.0`.

## 4. Envelope, Pagination & Exit Codes (`0..15`)

- **Output & pagination:** `--json` returns `{ success, requestId, data }`; `--jsonl` streams items; `--fields` projects up to 32 paths. Follow `--cursor` until `null` or bound with `--all --max-items`.
- **Exit codes:** 0 ok, 1 eval gate fail, 2 usage, 3 auth (`nli_*` fast-fail), 4 scope or role, 5 not found, 6 conflict (`TRACE_PROCESSING`), 7 rate limit, 8 network timeout, 9 partial bulk, 10 missing `--confirm`, 11 server error, 12 billing required, 13 `EvalIncomplete` (`NEATLOGS_CLI_COMPAT_EXIT_CODES=0.3` maps 13 to 4), 14 `AuthorizationPending`, 15 reserved.

## 5. Archetype References (15 AI Archetypes)

[1–2 Chat & RAG](references/archetype-rag-conversational.md) · [3–4 ReAct & HITL](references/archetype-tool-react-hitl.md) · [5–6 Multi-agent & swarm](references/archetype-multi-agent-swarm.md) · [7–8 Coding harness & sandbox](references/archetype-coding-sandbox.md) · [9–10 Voice & multimodal](references/archetype-voice-multimodal.md) · [11 Browser & computer-use](references/archetype-browser-computer-use.md) · [12–13 Durable & scheduled](references/archetype-durable-background.md) · [14–15 Cascade & extraction](references/archetype-cascade-extraction.md)
