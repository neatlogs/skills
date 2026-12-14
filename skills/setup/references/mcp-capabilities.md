# Required MCP capabilities

This is the plugin's capability contract. Labels below are semantic requirements, not existing tool names or permission grants. The user MCP endpoint discovers canonical actions through `search_actions` and `describe_action`, then prepares and executes supported reads/writes. Negotiate the deployed catalog; a source definition alone does not prove availability. Do not invent calls or assume legacy project-MCP schemas exist on `/mcp/user`.

The replacement CLI and MCP should use the same backend operations. Installed old-CLI commands are not automatically the replacement package's contract. Load only the relevant language/ingest skill; do not install or reconfigure the existing CLI solely to satisfy this replacement draft.

## Setup needs

| Capability | Minimum result | Current support / remaining work |
| --- | --- | --- |
| Execution and target context | Authenticated actor, permitted organizations/projects, selected project/environment and region; no secret values | Existing identity/project actions; use their current authorization and selection rules. Browser login/signup is handled by the CLI/host rather than an LLM tool. |
| Ingestion credential | The key required by the selected transport and configured locally | The CLI writes the project key for SDK setup and managed ingest keys for direct HTTP. Both exports are client-wrapped and need the CLI's local custody; the agent only receives a confirmation. |

Application discovery, source inspection, naming, local edits and execution are coding-agent capabilities, not additional MCP tools. Source SDK/reference content comes from the installed matching skills and maintained documentation.

## Choose the ingestion credential

| Transport | Accepted key and configuration |
| --- | --- |
| NeatLogs SDK | Set `NEATLOGS_API_KEY` to the selected project's generated project key. |
| Existing OpenTelemetry | Preserve the application's OTLP exporter or Collector. Send the project key or managed project ingest key as `x-api-key` for OTLP/gRPC or OTLP/HTTP. |
| Direct HTTP API | Use a managed project ingest key (`nli_…`) in `x-api-key` or `Authorization: Bearer` for `POST /v1/trace`. If the app already uses a personal write key (`nlw_…`), preserve it and send the project name in the root `project` field. |

Reuse the required key if it is already configured for this destination. For SDK setup, the project key handoff applies to both existing projects and projects created during signup. For direct HTTP, follow the ingest key handoff below. Keep ingestion credentials in server-side configuration.

## Configure the selected project key

The CLI writes the project key; the agent never handles it. Use this when the selected route uses the project's existing key (`NEATLOGS_API_KEY`) and the app lacks a compatible credential. Identify the local environment file the app already loads. The CLI accepts an untracked, Git-ignored `.env` file inside the application and preserves existing entries. If a new local file is needed, add its exact path to the repository's local Git excludes first.

- **Opened by the NeatLogs CLI:** run `"$NEATLOGS_SETUP_CLI_NODE" "$NEATLOGS_SETUP_CLI_ENTRY" setup-key write --project <project-uuid> --destination <absolute-env-file>`. The CLI already holds the selected project's key.
- **Copy-prompt or standalone session:** from the application directory, run `neatlogs-local setup-key write --project <project-uuid> --destination <absolute-env-file>` (the command a source install of the CLI provides). The CLI signs in with its own session, takes a single-use, five-minute handoff authorization bound to that sign-in, the project and a fresh recipient key, then receives the key through its local custody channel. If it reports that the user is not signed in, ask them to run `neatlogs-local` in a terminal, then retry.

Both forms write `NEATLOGS_API_KEY` and return only a confirmation: status, file and variable name. `already_configured` means the file already has a value; confirm it belongs to the selected project. Never call the project key handoff actions yourself, never read the key into context and never ask the user to copy it. If the command reports a permission or configuration blocker, report it exactly.

## Configure the direct HTTP ingest key

Reuse the app's ingest key when it is already configured for the selected project. Otherwise, in a session opened by the NeatLogs CLI, run `"$NEATLOGS_SETUP_CLI_NODE" "$NEATLOGS_SETUP_CLI_ENTRY" setup-key write --ingest --project <project-uuid> --destination <absolute-env-file>`. The CLI creates the key with its own sign-in, receives it encrypted for itself, writes `NEATLOGS_INGEST_KEY` into the Git-ignored environment file and returns only a confirmation. Wire the app's direct HTTP request to that variable. In a copy-prompt session, run the same command with `neatlogs-local` from the application directory.

Use the plugin's NeatLogs MCP server, which runs through the CLI's sign-in. If it reports that the user is not signed in, ask them to run `neatlogs-local` in a terminal, then retry. Report a deployed-catalog, permission or local configuration blocker only when the agent cannot resolve it. Never ask the user to create or copy a credential and never read the plaintext key into model context.

## Verification needs

Use `get_api_v1_public_traces_traceId_inspect_setup` as the verification action through the existing user-MCP catalog and `run_read_action`. Its current contract returns a bounded canonical finalized page, the recorded end-user and SDK-session IDs on the first page, and an optional selected-span preview at the same revision. Full input or output comes from `get_api_v1_public_traces_traceId_spans_spanId_payload` with `revision` set to the inspected finalized revision, which keeps the archive checks and read quota of that action. Extend this action to return the remaining verification evidence below. The backend should reuse its existing trace, payload, pricing and diagnostic readers. These rows describe evidence within the verification flow.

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
