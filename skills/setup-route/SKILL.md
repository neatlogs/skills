---
name: setup-route
description: Route phase of NeatLogs setup. Chooses SDK, OpenTelemetry or direct HTTP for the selected workflow and configures the matching NeatLogs key. Invoked by the setup skill; not run directly.
user-invocable: false
allowed-tools: ["Bash", "Read", "Glob", "Grep", "AskUserQuestion", "Skill", "mcp__plugin_neatlogs_NeatLogs__get_execution_identity", "mcp__plugin_neatlogs_NeatLogs__search_actions", "mcp__plugin_neatlogs_NeatLogs__describe_action", "mcp__plugin_neatlogs_NeatLogs__prepare_action", "mcp__plugin_neatlogs_NeatLogs__run_read_action", "mcp__plugin_neatlogs_NeatLogs__run_write_action", "mcp__plugin_neatlogs_NeatLogs__get_action_result"]
metadata:
  status: draft
---

# NeatLogs setup: Route

Follow the rules in the [setup skill](../setup/SKILL.md).

## 1. Choose the route

Run the [instrumentation plan](../setup/references/instrumentation.md#resolve-integrations-and-dependencies) for the confirmed language and integrations, then read the existing skills it returns. Use `neatlogs-multi-workflow` when independent features share a process.

| What the path uses | Route |
|---|---|
| A supported framework | SDK with that framework's handler, wrapper, hook or processor |
| An LLM client with custom orchestration, no framework | SDK provider capture plus narrow spans around the custom boundaries |
| An existing OpenTelemetry pipeline or Collector | Keep it as the capture owner and export to NeatLogs over OTLP (`neatlogs-ingest`) |
| An unsupported framework | Check the core and provider SDK first; use direct HTTP when the SDK cannot capture the required operations |
| A language without a NeatLogs SDK and no OpenTelemetry | Direct HTTP: one complete nested trace per workflow run (`neatlogs-ingest`) |

Choose from capture confirmed on this path; a package in a manifest is only a lead. Check integration APIs against the app's versions. If only one route fits, state it and continue. If several fit and they differ in what gets captured or what code changes, ask **How should NeatLogs capture this workflow?** with the recommended route first and what each one captures.

## 2. Confirm the project

When setup was opened by `npx neatlogs-cli`, the invocation names the project the user already chose. Use it. Otherwise follow [project selection](../setup/references/project-selection.md). Confirm the region from the project's deployment configuration.

## 3. Configure the key

The SDK uses the **project key** in `NEATLOGS_API_KEY`. Direct HTTP uses an **ingest key** in `NEATLOGS_INGEST_KEY`. An existing OTLP exporter sends the project key as `x-api-key`. Reuse a key the app already has for this project. Write a new key into the server-side environment file the app already loads, Git-ignored and inside the app.

- **SDK or OTLP:** the CLI writes the project key. Opened by the CLI, run `"$NEATLOGS_SETUP_CLI_NODE" "$NEATLOGS_SETUP_CLI_ENTRY" setup-key write --project <project-uuid> --destination <absolute-env-file>`; in a standalone session run `npx neatlogs-cli setup-key write` with the same options from the application directory. It writes `NEATLOGS_API_KEY` and returns only a confirmation. See [configure the selected project key](../setup/references/mcp-capabilities.md#configure-the-selected-project-key). For OTLP, reference that variable from the exporter's existing header configuration.
- **Direct HTTP, opened by the CLI:** run `"$NEATLOGS_SETUP_CLI_NODE" "$NEATLOGS_SETUP_CLI_ENTRY" setup-key write --ingest --project <project-uuid> --destination <absolute-env-file>`. The CLI creates an ingest key with its own sign-in and writes `NEATLOGS_INGEST_KEY`. It reuses a valid key already in that file.
- **Direct HTTP without the CLI:** ask the user to run `npx neatlogs-cli` from the application directory; [the ingest key step](../setup/references/mcp-capabilities.md#configure-the-direct-http-ingest-key) needs the CLI.

Report which file changed and whether a running process needs a restart. If a key cannot be configured, report the exact blocker and stop before editing code.

**Next:** open the [Instrument phase](../setup-instrument/SKILL.md) with the selected route, project and expectation.
