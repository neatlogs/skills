# Public API Authentication and Operation Selection (`neatlogs-cli@0.3.0`)

Use this reference for `neatlogs-cli@0.3.0` host profiles, credential isolation, scope recovery, and direct Public API HTTP calls (`/api/v1/public/*`). For the expanded CLI reference and archetype guides, use the `neatlogs-cli` skill.

## Host and Credential Boundary

| Caller | Credential | Selection |
| --- | --- | --- |
| Human | CLI browser OAuth or `auth login --device` | App-origin `--host`, `--profile <name>`, `--credential-source profile` |
| Agent or CI | Expiring `nlsa_` service-account token (`NEATLOGS_TOKEN`) | `--host`, `--project <uuid>`, `--credential-source token` |
| Existing Public API client | Project-bound legacy `nlpk_` public API key where permitted | Public API legacy key carrier and its bound project |
| Application exporting telemetry | `nli_*` SDK ingest key (`NEATLOGS_API_KEY`) | SDK ingest endpoint only — never authorizes Public API/CLI reads |

Always pass explicit `--credential-source profile` (human OAuth) or `--credential-source token` (`NEATLOGS_TOKEN`). In default `auto` mode, an exported `NEATLOGS_API_KEY` (an SDK ingest key) takes precedence over saved OAuth profiles and triggers `401 UNAUTHORIZED`. Never place tokens or API keys in CLI arguments, chat, logs, or repository files.

The Public API host is the regional dashboard origin (`https://app.neatlogs.com`, `https://eu.app.neatlogs.com`, `https://staging.neatlogs.com`, `https://dev.neatlogs.com`, or an explicitly enabled localhost dev profile). Never send Public API reads to `ingest.neatlogs.com` or `eu.ingest.neatlogs.com`. OAuth tokens are bound to their issuer and host; create separate profiles per region and never rebind an authenticated profile to another origin.

For a direct HTTP read on the app origin, call `GET /api/v1/public/traces/{traceId}` with `Authorization: Bearer <token>` and `x-project-id: <project-uuid>`. Successful responses return `{ "success": true, "requestId": "...", "data": ... }`; errors use the Public API problem envelope. Never parse dashboard-internal `/api/traces/v3/*` payloads as Public API responses.

## Authentication & Scope Recovery (`0.3.0`)

- `MISSING_HOST` (exit `2`): pass the regional dashboard origin via `--host` on login and reads.
- `MISSING_PROJECT_ID` (exit `2`): run `env -u NEATLOGS_PROJECT_ID neatlogs ... projects list --json` (neither `--project` nor `NEATLOGS_PROJECT_ID` may be set), then pass `--project <uuid>` on project-scoped calls.
- `UNAUTHORIZED` (exit `3`): confirm `--credential-source profile` or `token` is explicit so `NEATLOGS_API_KEY` does not interfere; refresh login with `auth login --device` or mint a fresh `nlsa_` service token. With only an SDK ingest key, use SDK Doctor and mark CLI readback waiting on a human.
- `FORBIDDEN` (exit `4`): inspect `whoami --json` (`data.credential.scopes`). Re-authenticate if a required scope (`context:read`, `observability:read`, `configuration:read`, `evaluation:read`) is missing; if scopes are present, the project role lacks that permission.
- `auth status`: verifies credentials online with `context:read` and no project selected, but does not prove project access or resource scopes—always confirm with project-scoped `whoami --json`.
- `NOT_FOUND` (exit `5`): verify the exact trace/session ID, `--project` UUID, and regional `--host`.

## Operation Discovery (`schema` & `api`)

```bash
neatlogs schema list
neatlogs schema search traces
neatlogs schema show get_api_v1_public_traces_traceId
```

`schema` commands run offline against the release-embedded OpenAPI contract; add `--live --catalog-version 2` (or `3`/`4`) to verify deployment enablement on the target host. Prefer curated CLI commands; use `neatlogs api <operationId>` only when no curated subcommand exists. For list endpoints, use `--cursor <nextCursor>` or bounded `--all --max-items <1-1000>`; never collect unbounded pages without a ceiling.
