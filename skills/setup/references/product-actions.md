# Product actions

Confirm the NeatLogs project, reuse the authorized NeatLogs connection in this session and scope every action to that project. Follow the [project selection guidance](project-selection.md) for connection selection. Use `search_actions` and `describe_action` to discover available MCP operations and schemas. Prepare the selected operation, then use the advertised read or write runner. Use the same invocation for result recovery.

Use the matching `neatlogs` command group when an authorized CLI session is available. Read the command's help before invoking it. For mutations, use the confirmed target and payload, keep the stable idempotency key when retrying, and report the exact result.

Return concise findings with resource IDs and links when available. Report any missing capability or access as missing, with the next action.
