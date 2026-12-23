# Choose the NeatLogs project

Use the plugin's NeatLogs MCP server. It runs through the NeatLogs CLI's own sign-in, so the agent never signs in itself, and it connects to the user's region. If a call reports that the user is not signed in, ask them to run `npx neatlogs-cli` in a terminal, then retry. Never ask the user for a token or key.

Call `get_execution_identity` before the first cloud action. Separate permission errors, pending workspace approval and connection failures from a missing sign-in.

Use `describe_action`, `prepare_action`, and the advertised read runner. Negotiate the catalog as specified by the server.

1. When setup already has a confirmed project ID, read `get_api_v1_public_project` with that ID as `x-project-id`. Confirm access and that it is active. Keep this project ID for instrumentation and verification. If access fails, explain the failure before resolving a replacement; never silently switch projects.
2. Otherwise read `get_api_v1_public_projects` with `includeArchived: "false"`, and follow `data.page.nextCursor` until complete. Use `get_api_v1_public_organizations` to label choices when projects span organizations or names repeat. Filter out archived entries and use access and existing app configuration to tell the user if a choice requires additional permission for credential provisioning.
3. If one eligible project is available, select it and continue. If there are multiple, ask **Which NeatLogs project should this workflow send traces to?** Use Claude Code's `AskUserQuestion` or Codex's choice tool when available. Include the project name and enough workspace or ID context to distinguish each option. If the choice tool is unavailable or has a small option limit, present numbered choices or page through the available options in the conversation. Wait for an explicit selection. A default flag, application name match, or first page is insufficient to select among several projects.
4. If no project is available, guide the user to the existing NeatLogs signup or project creation UI only for the choice or access step that needs them. Refresh the list when they return and use the same selection rules. Once chosen, pass the exact project UUID and the confirmed regional configuration to the credential handoff, instrumentation and verification. Take the ingest region from the confirmed platform or existing project deployment configuration, never from a project's name or timezone.

Wait for a confirmed destination before issuing a credential or editing the application.
