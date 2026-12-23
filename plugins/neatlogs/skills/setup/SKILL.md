---
name: setup
description: Set up or repair NeatLogs tracing for a selected application workflow, using the matching existing SDK or ingest skill and verifying its real finalized trace. Use for /neatlogs:setup, when the user wants tracing or observability for an AI app, or when they ask what its traces, spans or sessions should look like. Not for changing application behavior or evaluating answer quality.
metadata:
  status: draft
---

# NeatLogs setup

This skill routes to one phase at a time. The user's coding agent discovers and instruments the selected production workflow, then verifies a real run with `/neatlogs:verify`.

## Rules for every phase

- **Ask through the choice tool.** Every decision the user makes goes through Claude Code's `AskUserQuestion` or Codex's `request_user_input` when available. Put the recommended option first and label it "(Recommended)". Offer 2–5 concrete options, one decision per question, each with a one-line reason grounded in the code. Use free text only for answers only the user knows, such as an entry point you could not find. Without a choice tool, show the same numbered options and wait for an explicit pick.
- **Do the work yourself.** Complete every step with the CLI helpers and your own tools. Never ask the user to create, fetch or copy a key.
- **Decide what the code and these skills settle.** Ask only for: which application or workflow to trace when several qualify; permission before anything that writes outside a local database, sends messages or spends on real accounts; and values only the user knows. Choose the capture technique, root placement, session and end-user IDs and workflow labels yourself from the code and these skills, and state the choice in one line. When the SDK cannot capture something, report the SDK gap and keep the supported integration; never offer application-code workarounds as options.
- **Make every question informed.** Each option states its effect in NeatLogs and describes only what the SDK supports. Check the facts a choice depends on, such as which database or account a run will touch, before asking.
- **Reuse what is settled.** Reuse the application, workflow, project and authorization named in the invocation. Do not repeat a finished phase unless source or configuration changed.
- **Be brief.** Report findings and decisions in a sentence or two. Never print key values.

Read [trace semantics](references/trace-semantics.md) before editing and [MCP capabilities](references/mcp-capabilities.md) before cloud actions.

## Route by mode

Read the first word of the arguments:

| Mode | Run |
|---|---|
| (none) or a workflow name | Discover → Route → Instrument → Verify |
| A question about what a trace should look like | Answer it with [the trace structure](references/trace-structure.md) only. Change nothing |
| `inspect` | Verify only |
| `update-sdk` | Update the declared NeatLogs SDK below, then stop |

To run a phase, open its file and follow it, keeping the arguments. In Claude Code you can also invoke it with the Skill tool.

1. [Discover](../setup-discover/SKILL.md): find the application and workflow, and map the path.
2. [Route](../setup-route/SKILL.md): choose SDK, OpenTelemetry or direct HTTP, then configure the project key.
3. [Instrument](../setup-instrument/SKILL.md): apply the smallest complete change and check it.
4. [Verify](../verify/SKILL.md): run the real workflow and check the finalized trace.

After Verify passes, ask once: **Add a short note so coding agents keep this tracing working?** On a yes, add this to the project's existing `CLAUDE.md` or `AGENTS.md`, or create the one this coding agent reads:

```markdown
## Tracing
This app sends traces to NeatLogs. When a change touches model calls, agents, tools, retrieval, streaming, entry points or sessions, use the `neatlogs:maintain` skill before finishing. For questions about real runs, failures or answer quality, use the `neatlogs:traces`, `neatlogs:incidents` and `neatlogs:evaluations` skills.
```

Then give the link to the verified trace and suggest one next step: [a first quality check](../evaluations/SKILL.md#get-a-first-check-working) on real answers. Start it only on a yes.

## Update the SDK

Inspect the selected package, update only its NeatLogs dependency and lockfile with the app's package manager and constraints, review the diff, then report the resulting version or blocker. Also report when its deployment needs `NEATLOGS_RELEASE` to [record the commit that runs](references/instrumentation.md#record-the-commit-that-runs).
