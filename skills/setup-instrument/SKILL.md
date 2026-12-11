---
name: setup-instrument
description: Instrument phase of NeatLogs setup. Applies the smallest complete tracing change on the selected workflow and checks it before verification. Invoked by the setup skill; not run directly.
user-invocable: false
allowed-tools: ["Bash", "Read", "Glob", "Grep", "Edit", "Write", "AskUserQuestion", "Skill"]
metadata:
  status: draft
---

# NeatLogs setup: Instrument

Follow the rules in the [setup skill](../setup/SKILL.md) and [trace semantics](../setup/references/trace-semantics.md).

1. **Install what the route needs.** Follow [resolve integrations and dependencies](../setup/references/instrumentation.md#resolve-integrations-and-dependencies). Use the app's package manager and keep the manifest and lockfile consistent. Reuse an SDK already declared.
2. **Edit the real path.** Start at the production entry point mapped in Discover. Reuse existing initialization, clients, framework callbacks and exporter configuration. Add the route's wrapper, hook, processor or exporter at the real capture point. Keep one app-owned root when one is needed to group the workflow, and bind the native end-user and session there. Add spans only for meaningful operations nothing else captures, with names a reader can map to the code.
3. **Keep the change additive.** Preserve signatures, arguments, return values, exceptions and cancellation, call order, concurrency, retries, streaming and module layout. Do not add business lookups, guessed parents, suppression flags, generic wrappers or duplicate spans. If the SDK cannot capture a value correctly, report the SDK gap instead of working around it in customer code. If the change cannot stay additive, ask **This needs a code change beyond adding tracing. Apply it?** Show the exact plan first, with Apply recommended only when behavior stays identical, and Cancel.
4. **Check it.** Rerun the [source checks](../setup/references/instrumentation.md#apply-and-review-the-edits) on the changed files, review the focused diff, and run the app's normal build or type check. Fix only your own changes.

**Next:** open the [Verify skill](../verify/SKILL.md) with the project, workflow, expected trace, emitted root name, changed files, and the real start and exercise commands. Say whether the app is already running and which telemetry output is available. Setup is finished only when Verify reports every required check passed. Otherwise report what passed, what is missing and the next action. Restore temporary configuration and stop only processes this setup started.
