# Auth, Regional Profiles, and Scope Recovery (`neatlogs-cli@0.3.0`)

Use this reference before configuring profiles, service tokens, scopes, or direct `neatlogs api` calls.

## 1. Approved Hosts & Regional Profiles

One CLI package supports every approved cloud deployment. Always use the **dashboard/app origin**, never an SDK ingest host (`ingest.neatlogs.com`, `eu.ingest.neatlogs.com`) or an internal backend origin:

| Environment | Dashboard / Public API `--host` | Suggested `--profile` |
| --- | --- | --- |
| US Production | `https://app.neatlogs.com` | `neatlogs-us` |
| EU Production | `https://eu.app.neatlogs.com` | `neatlogs-eu` |
| Staging | `https://staging.neatlogs.com` | `neatlogs-staging` |
| Dev | `https://dev.neatlogs.com` | `neatlogs-dev` |

OAuth tokens are bound to their issuer and host. Never rebind an already-authenticated profile to a different host; inspect `profile list` / `profile show` first and create a distinct profile name per region:

```bash
neatlogs profile list
neatlogs profile set neatlogs-eu --host 'https://eu.app.neatlogs.com'
neatlogs --host 'https://eu.app.neatlogs.com' --profile neatlogs-eu \
  --credential-source profile auth login --device \
  --scope context:read observability:read offline_access
env -u NEATLOGS_PROJECT_ID neatlogs --host 'https://eu.app.neatlogs.com' \
  --profile neatlogs-eu --credential-source profile projects list --json
neatlogs profile set neatlogs-eu --host 'https://eu.app.neatlogs.com' --project '<eu-project-uuid>'
```

## 2. Credential Sources & Strict Boundary

| Caller | Credential | Required CLI flag | Notes |
| --- | --- | --- | --- |
| Human interactive / headless | Browser OAuth or `auth login --device` (OS keychain) | `--credential-source profile --profile <name>` | Add `--allow-file-credentials` only if no OS keychain works |
| Unattended agent / CI | Expiring `nlsa_` service-account token in `NEATLOGS_TOKEN` | `--credential-source token` | Bind minimum projects & scopes; store in secret vault |
| App telemetry export | `nli_*` SDK ingest key in `NEATLOGS_API_KEY` | **Never used by CLI reads** | Stays in app env; explicit `--credential-source` ignores it |

Why explicit `--credential-source` matters: the default `auto` mode prefers environment variables over saved OAuth profiles. If `NEATLOGS_API_KEY` (an SDK ingest key) is exported in the same shell, `auto` can pick it up and fail with `401 UNAUTHORIZED` even after `auth login` succeeds. Always pass `--credential-source profile` (human) or `--credential-source token` (agent/CI).

## 3. Minimal OAuth & Service-Account Scopes

Request only the scopes needed for the task; inspect active resource scopes via project-scoped `whoami --json` (`data.credential.scopes`):

- **Read-only trace, session & analytics inspection:** `context:read observability:read` (plus `offline_access` on human OAuth login for refresh; `offline_access` does not appear in `whoami`).
- **Detections & alerts reads:** add `configuration:read`.
- **Detections, alerts & prompt mutations (explicitly authorized):** add `configuration:write`.
- **Evaluations & local experiments:** add `evaluation:read` (and `evaluation:write` only when creating/running evals).

`auth status` verifies credentials online with `context:read` without project selection, but does **not** prove project membership or resource scopes. Always confirm with project-scoped `whoami --json`.

## 4. Error & Exit-Code Recovery

| Error / Exit | Cause | Recovery |
| --- | --- | --- |
| `MISSING_HOST` (exit `2`) | No `--host` or profile host bound | Pass explicit `--host` (dashboard origin, never ingest host) |
| `MISSING_PROJECT_ID` (exit `2`) | Command requires a project UUID | Run `env -u NEATLOGS_PROJECT_ID neatlogs ... projects list --json`, then pass `--project <uuid>` |
| `UNAUTHORIZED` (exit `3`) | Expired token, wrong host profile, or `NEATLOGS_API_KEY` leaked in `auto` mode | Pass explicit `--credential-source profile` or `token`; re-run `auth login --device` or mint a fresh `nlsa_` token |
| `FORBIDDEN` (exit `4`) | Missing scope or insufficient project role | Check `whoami --json` (`data.credential.scopes`). Re-login if a scope is missing; if scopes are present, project role lacks permission—report blocker |
| `NOT_FOUND` (exit `5`) | Wrong trace/session ID, wrong project UUID, or wrong region host | Confirm `whoami --json` project UUID and host match the ingest target |
| Profile / host mismatch | Saved profile points to another origin | Pick an unused profile name for the new host; do not overwrite an existing region's profile |

## 5. Offline Contract & Live Discovery (`schema` / `api`)

Before relying on a gated or newly deployed operation, verify both the CLI's embedded contract and server availability:

```bash
neatlogs schema list
neatlogs schema search incidents
neatlogs schema show get_api_v1_public_traces_traceId
```

`schema` commands run offline by default. Add `--live --catalog-version 2` (or `3`/`4` with explicit scope) to confirm the target host enables an operation. Prefer curated commands; use `neatlogs api <operationId>` only when no curated subcommand exists, and require `--confirm` + `--idempotency-key <uuid>` for authorized writes.
