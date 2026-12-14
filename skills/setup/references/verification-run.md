# Identify the real application run

Use the entry point, emitted root span name, and representative inputs selected during setup. Exercise one turn at a time. Use the SDK's generated trace IDs and the app's native session ID. Complete each turn's capture before exercising the next. App or exporter output can identify a run even when the NeatLogs browser is unavailable.

The examples use the CLI paths inherited by a coding agent launched from the NeatLogs CLI. In a copy-prompt or standalone session, replace `"$NEATLOGS_SETUP_CLI_NODE" "$NEATLOGS_SETUP_CLI_ENTRY"` with `neatlogs-local`, the command a source install of the CLI provides. The coding agent runs these local commands.

## App already running

Keep the current instance. If its existing SDK span log is available, take a checkpoint **before** triggering the workflow.

```sh
"$NEATLOGS_SETUP_CLI_NODE" "$NEATLOGS_SETUP_CLI_ENTRY" setup-verify watch --span-log "$span_log"
```

Exercise the actual route, command, or browser action. The user can perform the action if the agent cannot. When the turn completes, run the following using the returned checkpoint and the actual emitted root span name.

```sh
"$NEATLOGS_SETUP_CLI_NODE" "$NEATLOGS_SETUP_CLI_ENTRY" setup-verify collect --span-log "$span_log" --checkpoint "$checkpoint" --root "$emitted_root"
```

A `found` result returns the trace ID and the next checkpoint. Retry `pending` with the same checkpoint within the run budget. If matching roots overlap with other traffic, use an existing request-correlated application or exporter record instead. An `ambiguous` result means the capture does not identify the turn. An existing request-specific telemetry record or emitted trace link can supply the exact ID without the local helper. If none is available, report the missing evidence before proposing a change to the run.

## Coding agent starts the app

Use the app's normal start command, directory, credential, region and environment. Prepare capture from the setup session.

```sh
"$NEATLOGS_SETUP_CLI_NODE" "$NEATLOGS_SETUP_CLI_ENTRY" setup-verify prepare
"$NEATLOGS_SETUP_CLI_NODE" "$NEATLOGS_SETUP_CLI_ENTRY" setup-verify launch --marker "$verification_marker" -- your-actual-start-command
```

Prepare returns `spanLog`, `checkpoint`, `verificationMarker`, and `from`. Launch enables the supported local span log in a private temporary directory and adds the marker to that process's OpenTelemetry resource attributes. Load the required app environment as usual. Keep key values out of command arguments and tool output. For a long-running server, use the coding agent's background process facility, wait for readiness, then exercise the actual workflow. Stop only the process you started.

Use `collect` as above when the SDK produces a local log. If it does not, use the existing `get_api_v1_public_traces` action in the selected project, with `verificationMarker` and the returned `from`. When the deployed catalog supports the filter, record the marked IDs before the exercise, paginate the bounded matches, and take the new IDs after the turn. Check candidates against the expected workflow and root. A process marker can label startup, background and multiple turn traces. Accept a turn only when the observed execution and candidate evidence identify it uniquely. For direct HTTP, use the runtime's trace ID or use marker lookup only when the sent payload actually includes that attribute.

## Confirm the result

Send each captured ID to `get_api_v1_public_traces_traceId_inspect_setup` and wait for finalization. For a multi-turn check, require two distinct trace IDs with the same recorded native session ID. Confirm both appear in `get_api_v1_public_sessions_sessionId`, following its pages as needed. Report each exact trace link and any missing evidence.
