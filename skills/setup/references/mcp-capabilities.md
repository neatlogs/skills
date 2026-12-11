# Required MCP capabilities

This is the plugin's capability contract. Labels below are semantic requirements, not existing tool names or permission grants. The user MCP endpoint discovers canonical actions through `search_actions` and `describe_action`, then prepares and executes supported reads/writes. Negotiate the deployed catalog; a source definition alone does not prove availability. Do not invent calls or assume legacy project-MCP schemas exist on `/mcp/user`.

The replacement CLI and MCP should use the same backend operations. Installed old-CLI commands are not automatically the replacement package's contract. Load only the relevant language/ingest skill; do not install or reconfigure the existing CLI solely to satisfy this replacement draft.

## Setup needs

| Capability | Minimum result | Current support / remaining work |
| --- | --- | --- |
| Execution and target context | Authenticated actor, permitted organizations/projects, selected project/environment and region; no secret values | Existing identity/project actions; use their current authorization and selection rules. Browser login/signup is handled by the CLI/host rather than an LLM tool. |
| Ingestion credential | The key required by the selected transport and configured locally | The encrypted local helper writes the project's key for SDK setup and delivers managed ingest keys for direct HTTP through the existing credential action. |

Application discovery, source inspection, naming, local edits and execution are coding-agent capabilities, not additional MCP tools. Source SDK/reference content comes from the installed matching skills and maintained documentation.

## Choose the ingestion credential

| Transport | Accepted key and configuration |
| --- | --- |
| NeatLogs SDK | Set `NEATLOGS_API_KEY` to the selected project's generated project key. |
| Existing OpenTelemetry | Preserve the application's OTLP exporter or Collector. Send the project key or managed project ingest key as `x-api-key` for OTLP/gRPC or OTLP/HTTP. |
| Direct HTTP API | Use a managed project ingest key (`nli_…`) in `x-api-key` or `Authorization: Bearer` for `POST /v1/trace`. If the app already uses a personal write key (`nlw_…`), preserve it and send the project name in the root `project` field. |

Reuse the required key if it is already configured for this destination. For SDK setup, the project key handoff applies to both existing projects and projects created during signup. For direct HTTP, follow the ingest key handoff below. Keep ingestion credentials in server-side configuration.

## Configure the selected project key

When `npx neatlogs-cli` opened setup, the CLI already holds the selected project's key: use `setup-key write` as the Route phase describes. Use the handoff below for copy-prompt or standalone sessions, or when the helper reports `PROJECT_KEY_NOT_HELD`. Use this handoff when the selected route uses the project's existing key (`NEATLOGS_API_KEY`) and the app lacks a compatible credential. Identify the local environment file the app already loads. The CLI helper supports untracked, Git-ignored `.env` files and preserves existing entries. If a new local file is needed, add its exact path to the repository's local Git excludes before writing a secret.

1. In a session launched by `npx neatlogs-cli`, run `"$NEATLOGS_SETUP_CLI_NODE" "$NEATLOGS_SETUP_CLI_ENTRY" setup-key request --project <project-uuid> --destination <absolute-path>`. In a copy-prompt or standalone session use `npx neatlogs-cli setup-key request --standalone <absolute-app-directory> --project <project-uuid> --destination <absolute-path>`. If it reports `already_configured`, confirm the existing configuration belongs to the selected project before proceeding.
2. Describe and execute `post_api_v1_public_project_key_handoff` through the authorized user MCP catalog using the runner reported by the descriptor. Set `x-project-id` to the selected project. Pass `recipientPublicKey` and `nonce` from the local request in the body. The action requires `access:write` and permission to manage keys for that project.
3. Pipe only the returned `data` object (`projectId`, `nonce`, `ciphertext`) as JSON on stdin to `"$NEATLOGS_SETUP_CLI_NODE" "$NEATLOGS_SETUP_CLI_ENTRY" setup-key apply --project <project-uuid>`. In a standalone session use `npx neatlogs-cli setup-key apply --project <project-uuid> --session <session-returned-by-request>`. Report the helper's confirmation and destination. The helper decrypts and writes the key locally.

If the deployed action, permission or supported local environment is missing, report the specific blocker. Preserve the user's configuration and keep key values out of chat and tool output.

## Configure the direct HTTP ingest key

The coding agent owns this flow after project selection. Reuse the application's compatible ingest credential and secret loader when already configured for the selected project. Otherwise select the local server-side environment file the app loads. Use a Git-ignored file inside the app. If setup must create an untracked local file, add its exact path to the repository's local Git excludes before writing a secret. Preserve tracked files and existing credentials.

For a copy-prompt or standalone session, use `npx neatlogs-cli setup-key` with the same request and apply arguments below. Add `--standalone <absolute-app-directory>` to the first request and carry its returned `session` via `--session` on apply or a repeat request. Keep `--ingest` on each call.

1. Run `"$NEATLOGS_SETUP_CLI_NODE" "$NEATLOGS_SETUP_CLI_ENTRY" setup-key request --ingest --project <project-uuid> --destination <absolute-path>`. If it returns `already_configured`, use the redacted `credentialHint` with the selected project's `get_api_v1_public_ingest_credentials` metadata when confirmation is needed. Match prefix, last four, and active status. Keep the existing entry if the project or key cannot be confirmed.
2. Describe `post_api_v1_public_ingest_credentials` for the selected project through catalog v4. Call `prepare_action` with `client_wrapped_secret_support: true` and `secret_recipient_public_key` set to the helper's `recipientPublicKey`. In `input.headers`, send `x-project-id` and the helper's `idempotencyKey` as `idempotency-key`. Set `input.body` to `{"name": "<helper's name>"}`. The server supplies the replay proof. Proceed only when preparation returns `invocationId` and `secretDelivery.wrappedReplayKey`.
3. Call `run_write_action` with that invocation ID. If the reply is lost or uncertain, recover it with `get_action_result` for the same ID. Keep the same local request and idempotency key across retries. If the invocation expires while the local request is still available, prepare with the same arguments and use the replacement invocation for result recovery. Avoid a fresh credential request while the outcome is unknown.
4. Pipe JSON with `projectId`, the local request's `nonce`, `wrappedReplayKey` from preparation, and `response` set to the JSON action reply's `value` into `"$NEATLOGS_SETUP_CLI_NODE" "$NEATLOGS_SETUP_CLI_ENTRY" setup-key apply --ingest --project <project-uuid>`. The helper decrypts and writes `NEATLOGS_INGEST_KEY` locally and returns confirmation. Wire the app's direct HTTP request to this variable and verify with a real run.

Use the plugin's NeatLogs MCP server, which runs through the CLI's sign-in. If it reports that the user is not signed in, ask them to run `npx neatlogs-cli` in a terminal, then retry. Report a deployed-catalog, permission or local configuration blocker only when the agent cannot resolve it. Never ask the user to create or copy a credential and never read the plaintext key into model context.

## Verification needs

Use `get_api_v1_public_traces_traceId_inspect_setup` as the verification action through the existing user-MCP catalog and `run_read_action`. Its current contract returns a bounded canonical finalized page, the recorded end-user and SDK-session IDs on the first page, and an optional selected-span preview or full input/output field at the same revision. Extend this action to return the remaining verification evidence below. The backend should reuse its existing trace, payload, pricing and diagnostic readers. These rows describe evidence within the verification flow.

Use the trace IDs from [real-run capture](verification-run.md). When the deployed catalog supports it, use the exact `verificationMarker` filter on `get_api_v1_public_traces` for an app launched with a temporary marker. A process marker scopes candidates to the launch. Each turn still needs its own trace ID.

The normal setup verification contract includes the finalized trace link, paginated hierarchy, identity, trace-list row and pricing evidence for the same revision. The current snapshot already returns the workflow label, tree, kinds, parentage, status, timings, rolled-up cost and native IDs. Existing span previews return recorded display metadata, including typed span fields and root end-user details where available. Use the existing session detail action to confirm that the exact trace IDs appear under the same native session.

Add a `traceList` object to `inspect-setup` with `input`, `output`, `inputTruncated` and `outputTruncated` from the same projection as the UI trace table. Use its catalog values and existing presentation fallback for blank fields. Check the list row and the workflow drawer's hydrated input and output separately. Keep the SDK version, application version and environment distinct.

Pricing verification uses the `pricing` page returned by `inspect-setup`. It identifies eligible spans, saved costs, recorded pricing outcomes and visibility in the finalized tree. Follow `pricing.nextAfterSpanId` using `pricingAfterSpanId` and the same finalized revision. Compare these stored results with the span display and `snapshot.totalTokensCost`.

For a mismatch, reuse `get_api_v1_public_traces_traceId_raw_spans` and the existing payload reads. The raw action shows the latest stored normalized spans. It does not pin them to a finalized revision or return omission decisions. Use any available revision and processing evidence before assigning an omission reason. If it cannot establish a cause, report the missing evidence.

| Evidence | Required result |
| --- | --- |
| Run and coverage | Project/trace/run identity, native user/session data, processing state/revision, relevant integration versions, diagnostic availability, pagination and field completeness. |
| Canonical UI view | Workflow/trace labels, list/summary I/O and metrics, complete topology, span kinds/names, supported code locations, canonical detail sections/metadata and hydrated selected payloads. Include user metadata, session custom fields and per-turn metadata where captured. |
| Usage and pricing display | Actual model/provider and observed usage, persisted pricing outcome and span cost, trace total and hidden billable contribution, and the values used by the UI. |
| Source comparison | For affected operations/fields, available capture/source identity, normalized versus finalized values, recorded mapping/omission/merge/reparent/I/O-selection reasons and whether changes satisfy the behavior contract. Indicate absent evidence explicitly. |
| Findings | Expected/observed result, span/field evidence, affected layer, attribution certainty, user-safe explanation, next action and opaque diagnostic ID. Private implementation stays server-side. |

Basic trace/span/payload reads, canonical UI readers and pricing results already exist in backend source. Report the coverage actually returned by the deployed catalog. Consider short-lived diagnostic capture for a real run only when an unresolved mismatch requires boundary evidence the backend does not already record. Preserve workflow names and native identities during that run.

Read all required pages at one processing revision. Keep missing, redacted, truncated, expired and unavailable evidence distinct; do not claim cause from a post-normalization raw view alone. Reuse already recorded canonical capture provenance/conflicts where available; record only missing boundary evidence rather than duplicating full payloads at every stage.

If inspection is unavailable, use authorized UI inspection or supported existing reads for the checks they actually establish. Report the remaining required checks as missing. A complete UI check can verify presentation without MCP; diagnosing a suspected pipeline/SDK cause still needs evidence for that attribution. No unavailable tool should be replaced by guessed data, private database access or an automatic customer-code workaround.
