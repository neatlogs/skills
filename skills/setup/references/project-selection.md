# Choose the NeatLogs project

Use the NeatLogs MCP server named in the setup invocation when provided. Otherwise, use the agent's authorized NeatLogs user MCP connection at `https://ingest.neatlogs.com/mcp/user`, including an existing connection under a custom name.

Call `get_execution_identity` on the existing connection before the first cloud action. When the host reports that authorization is required, use its native MCP sign-in and resume after authorization. If the server is missing, use the coding agent's supported remote MCP connection flow. Separate permission errors, pending workspace approval and connection failures from missing authorization.

Use `describe_action`, `prepare_action`, and the advertised read runner. Negotiate the catalog as specified by the server.

1. When setup already has a confirmed project ID, read `get_api_v1_public_project` with that ID as `x-project-id`. Confirm access and that it is active. Keep this project ID for instrumentation and verification. If access fails, explain the failure before resolving a replacement; never silently switch projects.
2. Otherwise read `get_api_v1_public_projects` with `includeArchived: "false"`, and follow `data.page.nextCursor` until complete. Use `get_api_v1_public_organizations` to label choices when projects span organizations or names repeat. Filter out archived entries and use access and existing app configuration to tell the user if a choice requires additional permission for credential provisioning.
3. If one eligible project is available, select it and continue. If there are multiple, ask **Which NeatLogs project should this workflow send traces to?** Use Claude Code's `AskUserQuestion` or Codex's choice tool when available. Include the project name and enough workspace or ID context to distinguish each option. If the choice tool is unavailable or has a small option limit, present numbered choices or page through the available options in the conversation. Wait for an explicit selection. A default flag, application name match, or first page is insufficient to select among several projects.
4. If no project is available, guide the user to the existing NeatLogs signup or project creation UI only for the choice or access step that needs them. Refresh the list when they return and use the same selection rules. Once chosen, pass the exact project UUID and the confirmed regional configuration to the credential handoff, instrumentation and verification. Take the ingest region from the confirmed platform or existing project deployment configuration, never from a project's name or timezone.

Wait for a confirmed destination before issuing a credential or editing the application.
