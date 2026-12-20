# Auth, Profiles, Exit Codes & Agent Guides (`neatlogs-cli@0.4.0`)

Use this reference before configuring profiles, two-phase Device OAuth, service tokens, project context, or `agent list/guide/install/check` workspace files.

## 1. Reachability (`ping`) & Regional Profiles

Run `neatlogs --host <origin> ping` before signing in to verify HTTPS reachability with **0 headers** and no credentials (`GET /api/v1/public/ping`, `redirect: "error"`). Always target a **dashboard/app origin**, never an SDK ingest host (`ingest.neatlogs.com`, `eu.ingest.neatlogs.com`):

| Environment | Dashboard / Public API `--host` | Suggested `--profile` |
| --- | --- | --- |
| US / EU Production | `https://app.neatlogs.com` / `https://eu.app.neatlogs.com` | `neatlogs-us` / `neatlogs-eu` |
| Staging / Dev | `https://staging.neatlogs.com` / `https://dev.neatlogs.com` | `neatlogs-staging` / `neatlogs-dev` |

OAuth tokens bind to their issuer and host. Never rebind an authenticated profile to another origin; inspect `profile list` / `profile show` and create one profile per region:

```bash
neatlogs --host 'https://eu.app.neatlogs.com' ping
neatlogs profile set neatlogs-eu --host 'https://eu.app.neatlogs.com'
# Two-phase headless Device OAuth (keychain-backed):
neatlogs --host 'https://eu.app.neatlogs.com' --profile neatlogs-eu \
  --credential-source profile auth login --device --no-wait \
  --scope context:read observability:read offline_access
# Exits 14 (AuthorizationPending); after browser approval:
neatlogs --host 'https://eu.app.neatlogs.com' --profile neatlogs-eu \
  --credential-source profile auth login --device --wait --timeout 120
env -u NEATLOGS_PROJECT_ID neatlogs --host 'https://eu.app.neatlogs.com' \
  --profile neatlogs-eu --credential-source profile projects list --json
neatlogs profile set neatlogs-eu --host 'https://eu.app.neatlogs.com' --project '<eu-project-uuid>'
```

## 2. Credential Boundary, `nli_*` Fast-Fail & Global Flags

| Caller | Credential | Flag / Handling |
| --- | --- | --- |
| Human interactive / headless | Browser OAuth or `auth login --device` (`--no-wait` / `--wait`) in OS keychain | `--credential-source profile --profile <name>` (add `--allow-file-credentials` on `auth login` only when no keychain works) |
| Unattended agent / CI | Expiring `nlsa_` service-account token in `NEATLOGS_TOKEN` | `--credential-source token` (minimum scopes & project bindings) |
| App telemetry export | `nli_*` SDK ingest key in `NEATLOGS_API_KEY` | **Never used by CLI reads** — `0.4.0` fails fast locally with exit `3` (`INVALID_CREDENTIAL`, `0` wire bytes) |

Key `0.4.0` global flags: `--dry-run` (offline preview of online Public API requests and `ping`, `0` network bytes, `[REDACTED]` auth; not local/auth/agent/mcp/guest/schema/eval-runner commands), `--debug` (redacted stderr diagnostics), and `--allow-file-custody` (protected execution custody files when keychain custody is unavailable). Pass explicit `--credential-source profile` or `token` so an app shell's `NEATLOGS_API_KEY` never wins `auto` selection.

## 3. Minimal Scopes, Project Context & Agent Guides

Inspect active scopes with project-scoped `whoami --json` (`data.credential.scopes`; `auth status` checks credentials online without project membership):
- **Reads:** `context:read observability:read` (+ `offline_access` on human login).
- **Detections, alerts, prompts & triage writes:** `configuration:read` / `configuration:write`.
- **Evaluations & experiments:** `evaluation:read` / `evaluation:write`.
- **Project context:** read glossary/memories via `neatlogs projects context --include-memories --json`; update with `--dry-run`, approval, `--expected-version <n>`, and `--idempotency-key <uuid>` via `neatlogs projects set-context`.
- **Bundled agent guides (`agent list/guide/install/check`):** tracks SHA-256 hashes in `.neatlogs-managed.json` and refuses symlinks or `..` traversal:

```bash
neatlogs agent list --json
neatlogs agent guide claude-code
neatlogs agent install claude-code --dir .
neatlogs agent check --dir . --json
```

Discover operations offline via `neatlogs schema list`, `neatlogs schema search <q>`, and `neatlogs schema show <op>` (add `--live --catalog-version 2` to confirm target host enablement). Prefer curated commands; use `neatlogs api <op>` only when no curated subcommand exists.

## 4. Exit Codes (`0..15`) & Recovery

| Exit | Meaning | Recovery |
| --- | --- | --- |
| `0` / `1` | Success / `EvalGateFailed` | Inspect failing gate metrics on exit `1` |
| `2` | Usage (`MISSING_HOST`, `MISSING_PROJECT_ID`) | Pass app-origin `--host`; run `env -u NEATLOGS_PROJECT_ID ... projects list --json` |
| `3` | `Authentication` (`UNAUTHORIZED`, `nli_*` fast-fail) | Never use `nli_*`; pass `--credential-source profile\|token`, re-login or mint fresh `nlsa_` |
| `4` | `Authorization` (`FORBIDDEN`) | Check `whoami --json` scopes; re-login if scope missing, else project role lacks permission |
| `5` / `6` | `NotFound` / `Conflict` (`TRACE_PROCESSING`) | Verify host/project/ID; retry `TRACE_PROCESSING` boundedly or report pending |
| `7` / `8` | `RateLimitedOrUnavailable` / `Network` | Back off boundedly; re-check before retrying mutations |
| `9` / `10` | `PartialBulk` / `DestructiveConfirmation` | Inspect per-item errors (`9`) or pass `--confirm <id>` after approval (`10`) |
| `11` / `12` | `ServerOrContract` / `BillingRequired` | Report request ID (`11`) or credit limit (`12`) without mutating billing |
| `13` | `EvalIncomplete` (`EVAL_RUN_INCOMPLETE`) | Separate execution error from quality score (`NEATLOGS_CLI_COMPAT_EXIT_CODES=0.3` maps `13 -> 4`) |
| `14` / `15` | `AuthorizationPending` / Reserved | Finish browser Device OAuth approval, then run `auth login --device --wait` |
