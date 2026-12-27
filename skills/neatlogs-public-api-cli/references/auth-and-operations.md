# Public API Authentication and Operation Selection (`neatlogs-cli@0.4.0`)

Use this reference for `neatlogs-cli@0.4.0` host profiles, reachability checks (`ping`), credential isolation, exit codes, and direct Public API HTTP calls (`/api/v1/public/*`). For the expanded CLI reference and archetype guides, use the `neatlogs-cli` skill.

## Host and Credential Boundary

| Caller | Credential | Selection |
| --- | --- | --- |
| Human | CLI browser OAuth or two-phase `auth login --device --no-wait` / `--wait` | App-origin `--host`, `--profile <name>`, `--credential-source profile` |
| Agent or CI | Expiring `nlsa_` service-account token (`NEATLOGS_TOKEN`) | `--host`, `--project <uuid>`, `--credential-source token` |
| Existing Public API client | Project-bound legacy `nlpk_` public API key where permitted | Public API legacy key carrier and its bound project |
| Application exporting telemetry | `nli_*` SDK ingest key (`NEATLOGS_API_KEY`) | SDK ingest endpoint only — `0.4.0` fails fast locally with exit `3` (`0` wire bytes) |

Always pass explicit `--credential-source profile` (human OAuth) or `--credential-source token` (`NEATLOGS_TOKEN`). In default `auto` mode, an exported `NEATLOGS_API_KEY` (an SDK ingest key) takes precedence over saved OAuth profiles and triggers local exit `3` (`INVALID_CREDENTIAL`) or `401 UNAUTHORIZED`. Never place tokens or API keys in CLI arguments, chat, logs, or repository files.

The Public API host is the regional dashboard origin (`https://app.neatlogs.com`, `https://eu.app.neatlogs.com`, `https://staging.neatlogs.com`, `https://dev.neatlogs.com`, or an explicitly enabled localhost dev profile). Run `neatlogs --host <origin> ping` (`0`-header unauthenticated `GET /api/v1/public/ping`) to verify reachability without credentials. Never send Public API reads to `ingest.neatlogs.com` or `eu.ingest.neatlogs.com`. OAuth tokens are bound to their issuer and host; create separate profiles per region and never rebind an authenticated profile to another origin.

For a direct HTTP read on the app origin, call `GET /api/v1/public/traces/{traceId}` with `Authorization: Bearer <token>` and `x-project-id: <project-uuid>`. Successful responses return `{ "success": true, "requestId": "...", "data": ... }`; errors use the Public API problem envelope. Never parse dashboard-internal `/api/traces/v3/*` payloads as Public API responses.

## Authentication, Global Flags & Exit Recovery (`0.4.0`)

- **Global flags:** `--dry-run` previews online Public API requests and `ping` offline (`0` network bytes, `[REDACTED]` auth; not local/auth/agent/mcp/guest/schema/eval-runner commands); `--debug` prints redacted diagnostics to stderr; `--allow-file-custody` permits protected custody files; `auth login --allow-file-credentials` permits protected file credentials only when no OS keychain works.
- `MISSING_HOST` / `MISSING_PROJECT_ID` (exit `2`): pass the regional dashboard origin via `--host`; discover `--project` with `env -u NEATLOGS_PROJECT_ID neatlogs ... projects list --json`.
- `UNAUTHORIZED` / `INVALID_CREDENTIAL` (exit `3`): confirm `--credential-source profile` or `token` is explicit so `nli_*` (`NEATLOGS_API_KEY`) never interferes; refresh via `auth login --device` or mint a fresh `nlsa_` token.
- `FORBIDDEN` (exit `4`): inspect `whoami --json` (`data.credential.scopes`; `auth status` checks credentials without project selection). Re-authenticate if a required scope (`context:read`, `observability:read`, `configuration:read`, `evaluation:read`) is missing; if scopes are present, the project role lacks that permission.
- `NOT_FOUND` (exit `5`): verify the exact trace/session ID, `--project` UUID, and regional `--host`.
- `BillingRequired` (exit `12`): report credit/billing limit without modifying billing.
- `EvalIncomplete` (exit `13`): evaluation run did not finish (`NEATLOGS_CLI_COMPAT_EXIT_CODES=0.3` maps `13 -> 4` for legacy scripts).
- `AuthorizationPending` (exit `14`): two-phase Device OAuth awaiting user browser approval; resume with `auth login --device --wait`.

## Operation Discovery (`schema` & `api`)

```bash
neatlogs schema list
neatlogs schema search traces
neatlogs schema show get_api_v1_public_traces_traceId
```

`schema` commands run offline against the release-embedded OpenAPI contract; add `--live --catalog-version 2` (or `3`/`4`) to verify deployment enablement on the target host. Prefer curated CLI commands; use `neatlogs api <operationId>` only when no curated subcommand exists. For list endpoints, use `--cursor <nextCursor>` or bounded `--all --max-items <1-1000>`; never collect unbounded pages without a ceiling.
