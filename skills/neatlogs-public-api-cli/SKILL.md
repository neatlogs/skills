---
name: neatlogs-public-api-cli
description: Compatibility quickstart and forwarding stub for NeatLogs Public API and neatlogs-cli@0.4.0 reads. Use the neatlogs-cli skill for the full modular CLI command reference, fixes, findings, incidents, detections, analytics, alerts, prompts, evals, agent guides, and 15 AI archetype verification guides.
---

# NeatLogs Public API and CLI (`0.4.0` Compatibility Guide)

> **Primary skill:** Use **`neatlogs-cli`** for the full modular `neatlogs-cli@0.4.0` command hub (traces, sessions, fixes, findings, incidents, detections, analytics, alerts, prompts, evals, agent guides, and all 15 AI archetype verification guides). This package remains self-contained for existing installs and direct Public API HTTP reads.

Use this skill only for **cloud project reads and management** on `/api/v1/public/*`. For instrumenting application code or exporting telemetry, use `neatlogs-py`, `neatlogs-ts`, `neatlogs-go`, or `neatlogs-ingest`.

## 1. Supported Client, Host & Credential Boundary

- **Binary disambiguation & registry preflight:** standalone **`neatlogs-cli@0.4.0`** provides the Public API `neatlogs` CLI (`npx neatlogs-cli@0.4.0 --version` or `npm install --global neatlogs-cli@0.4.0`). Check `npm view neatlogs-cli@0.4.0 version` before installing or invoking `neatlogs-cli@0.4.0`; if not yet published in the registry and no local `0.4.0` binary is installed, report CLI `0.4.0` commands **blocked** pending npm publication rather than claiming an upgrade or failing blindly. It is separate from the TypeScript SDK `neatlogs` package, whose `neatlogs` binary provides SDK `doctor` only.
- **Reachability precheck:** run `neatlogs --host "$NEATLOGS_CLI_HOST" ping` (`0`-header unauthenticated `GET /api/v1/public/ping`) before signing in.
- **Dashboard/app origin only:** pass `--host` as `https://app.neatlogs.com`, `https://eu.app.neatlogs.com`, `https://staging.neatlogs.com`, `https://dev.neatlogs.com`, or an explicitly enabled localhost dev profile. Never send Public API reads to `ingest.neatlogs.com`, `eu.ingest.neatlogs.com`, or `/api/traces/v3/*`.
- **Credential isolation:** `nli_*` / `NEATLOGS_API_KEY` is strictly for SDK trace ingest and **never** authorizes Public API/CLI reads; `0.4.0` fails fast locally with exit `3` (`INVALID_CREDENTIAL`, `0` wire bytes). Never pass tokens or API keys in CLI flag arguments, chat, logs, or repo files.
  - **Humans:** OAuth profile (`--host`, `--profile`, `--credential-source profile`); headless uses two-phase `auth login --device --no-wait` (exit `14` pending) then `auth login --device --wait`.
  - **Agents / CI:** expiring `nlsa_` service-account token in `NEATLOGS_TOKEN` with `--credential-source token`.
  - **Only `NEATLOGS_API_KEY` available:** use installed SDK Doctor for controlled probe verification and mark CLI readback **blocked (waiting on human OAuth login or scoped service token)** without editing `.env`.

## 2. `neatlogs-cli@0.4.0` Quickstart

```bash
command -v neatlogs && neatlogs --version
NEATLOGS_CLI_HOST='https://app.neatlogs.com'
NEATLOGS_CLI_PROFILE='neatlogs-us'
neatlogs --host "$NEATLOGS_CLI_HOST" ping
neatlogs --host "$NEATLOGS_CLI_HOST" profile list
neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile auth login --device --no-wait \
  --scope context:read observability:read offline_access
# After browser approval:
neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile auth login --device --wait --timeout 120
env -u NEATLOGS_PROJECT_ID neatlogs --host "$NEATLOGS_CLI_HOST" \
  --profile "$NEATLOGS_CLI_PROFILE" --credential-source profile projects list --json
NEATLOGS_CLI_PROJECT='<project-uuid>'
neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT" whoami --json
neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT" traces context '<trace-id>' --wait --json
```

*(For unattended token runs, omit `--profile` and use `--credential-source token` with `NEATLOGS_TOKEN`. Use `--dry-run` to preview online Public API requests and `ping` offline.)*

## 3. Safe Readback & Local References

- `projects list` must receive neither `--project` nor `NEATLOGS_PROJECT_ID` (`env -u NEATLOGS_PROJECT_ID` strips it per process).
- `traces context <trace-id> --wait --json` polls until finalized (exit `6` / `TRACE_PROCESSING` means still pending—retry boundedly; `finalization_status: "dlq"` requires investigation).
- `sessions list` and `sessions get` return `sessionName` when a CLI build supporting session-title negotiation sends `Prefer: return=session-name` and the target host enables `SESSION_TITLE_ROLLUP_ENABLED` (if omitted because either side has not enabled negotiation, inspect root span names or record static `doc_verified` checks).
- `traces get` returns metadata only (no `spans` array). Follow `data.page.nextCursor` on `traces spans list` (or `--all --max-items <1-1000>`) before claiming all spans were checked. Use separately authorized `traces raw-spans` if emitted root topology matters.
- Discover the release-embedded contract offline with `neatlogs schema list`, `neatlogs schema search <query>`, and `neatlogs schema show <operationId>`.

Read the local references bundled in this package:
- [Public API authentication & operation selection](references/auth-and-operations.md)
- [Trace & session readback (`0.4.0`)](references/trace-readback.md)
