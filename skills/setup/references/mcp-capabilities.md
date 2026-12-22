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

Take the trace IDs from [real-run capture](verification-run.md). Each turn has its own trace ID.

| To check | Action |
| --- | --- |
| Tree, kinds, status, timings, workflow, identity | `get_api_v1_public_traces_traceId_inspect_setup`. Page with its `revision`; the first page has the end-user and session IDs. |
| Saved costs and pricing | The same action's `pricing` page. Continue with `pricing.nextAfterSpanId` as `pricingAfterSpanId` at the same revision, and compare with the span display and `snapshot.totalTokensCost`. |
| Full input or output | `get_api_v1_public_traces_traceId_spans_spanId_payload` with `revision` set to the inspected one. |
| What the app sent | `get_api_v1_public_traces_traceId_raw_spans`. It shows the latest stored spans, not a pinned revision, and gives no reason for an omission. |
| Turns grouped in one session | `get_api_v1_public_sessions_sessionId`. |

Report only what these actions return. If they cannot establish a cause, say which evidence is missing.
