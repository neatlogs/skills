---
name: setup-discover
description: Discover phase of NeatLogs setup. Finds the application and production workflow to trace and maps its path. Invoked by the setup skill; not run directly.
user-invocable: false
allowed-tools: ["Bash", "Read", "Glob", "Grep", "AskUserQuestion", "Skill"]
metadata:
  status: draft
---

# NeatLogs setup: Discover

Follow the rules in the [setup skill](../setup/SKILL.md). This phase is read-only.

1. **Scan the workspace.** In a session opened by the NeatLogs CLI, run `"$NEATLOGS_SETUP_CLI_NODE" "$NEATLOGS_SETUP_CLI_ENTRY" setup-discover --path "$workspace"`, adding `--selected` when the application directory is already known. It returns workspace, service, manifest and dependency signals. In a standalone session, read the same sources directly. Treat each signal as a lead and confirm it against the app's imports, runtime, existing telemetry, entry points and callers.
2. **Choose the application.** Reuse an application named in the invocation. If one application calls a model, use it. If several do, ask **Which application should NeatLogs trace?** with one option per application: its path, language and framework, recommended first.
3. **Choose the workflow.** Find independently triggered workflows from their real entry points: routes, commands, jobs, queue handlers, agent loops. Treat shared helpers and dispatchers as part of the path they serve. If one dispatcher branches into separate capabilities, each branch is its own workflow. Ask **Which workflow should NeatLogs trace?** Each option gives the user-facing operation, its entry file and function, what is already traced, and what the new trace would capture. Rank by value and put your recommendation first. Include an option to name another entry point.
4. **Map the path and write the expected trace.** Use the [instrumentation helpers](../setup/references/instrumentation.md#find-the-exact-edit-sites) to locate the entry point and check existing capture. Follow it through preparation, orchestration, model calls, retrieval, tools, evaluation and guardrails, decisions and side effects such as sends, writes and handoffs, including reachable branches, streams, retries and request or queue boundaries. Before any edit, [choose the trace structure](../setup/references/trace-structure.md), write the expected trace as a tree from the workflow root down, and show it in your progress message. When the CLI provides `NEATLOGS_SETUP_KEY_DIR`, also save it there as `expected-trace.md`. For each entry record:
   - its readable name, span kind and parent
   - its meaningful input and output, including the workflow's input and the result the user actually receives
   - which integration already captures it, or that it needs a span
   - for the root: the workflow label, the end-user ID and the conversation or session ID, and where each comes from in the code

   Place the root at the first point where the turn's conversation ID is known, because the SDK reads the session when the root starts. Also record a real way to exercise the path and whether it is multi-turn, and how production builds and starts the app: its Dockerfile, build output such as `dist/`, and host.

**Next:** open the [Route phase](../setup-route/SKILL.md) and continue with the selected application, workflow and expectation.
