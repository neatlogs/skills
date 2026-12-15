---
name: verify
description: Verify a real application run in NeatLogs after finalization, checking readable operation names, hierarchy, I/O, identity, usage and pricing, and distinguishing instrumentation, SDK and processing gaps. Use for /neatlogs:verify or missing/incorrect traces; not for grading application answer quality.
metadata:
  status: draft
---

# NeatLogs verify

Verify what the selected application actually did and what NeatLogs displays. Use the setup expectation when available; otherwise inspect the relevant entry point and callers first. Do not infer a fixed WORKFLOW → AGENT → LLM tree or require every supported span kind.

This skill and `setup` ship together in the NeatLogs plugin. Read shared [trace semantics](../setup/references/trace-semantics.md) and [MCP capabilities](../setup/references/mcp-capabilities.md). Capability labels in that reference are requirements, not callable tool names.

## 1. Exercise and identify the exact run

Use the selected MCP connection and project from setup. If verification starts on its own, resolve the project with the same [project selection rules](../setup/references/project-selection.md) before reading traces.

Read the active SDK/runtime, destination and run configuration. Follow [real-run capture](../setup/references/verification-run.md) for an already-running app or an app started with the required environment. Use the actual entry point and available telemetry. Ask the user to exercise the workflow when the agent cannot.

If multi-turn behavior is in scope, capture and verify two turns in one native session and check another conversation remains separate. Distinguish new interactions, regeneration and fixtures. Report the specific evidence still missing when the run cannot be identified.

## 2. Wait for finalized evidence

Inspect that exact trace's explicit processing state. Follow supported retry guidance within the run budget; failed processing is not simply a pending flush. Read all required pages at one processing revision and hydrate affected payloads. Redacted, truncated, expired or unavailable data must not become an empty result or a pass.

Use the same checks in Section 3 with either evidence path. Completion requires finalized evidence from the exact application run.

**Browser available and authorized.** Open the selected project in NeatLogs and find the exact trace in **Traces**. Check its **Workflow**, **Input**, **Output** and cost cells before opening the row. Then open the trace, expand the tree, and inspect the relevant span drawers for I/O, typed scores, identity, usage, and costs. For a multi-turn workflow, open its session and locate both exact trace IDs. Use MCP for raw-span or processing evidence when the UI leaves the cause unclear.

**MCP.** Use the finalized tree and span previews for the detail view. Use `traceList.input` and `traceList.output` for the list row when the action exposes them, including their truncation flags. Compare the row and drawer separately. Report display data verified through MCP and identify any required fields the deployed catalog omits.

Run NeatLogs reads one at a time and wait for each to finish before starting the next: a workspace can run only a limited number of shared actions at once, and a parallel read can be refused with a long retry wait. For MCP, discover `get_api_v1_public_traces_traceId_inspect_setup` with `search_actions` or `describe_action` in the selected project. Follow the advertised input schema to prepare it, then call `run_read_action`. If the command-line session already has authorized product access, `neatlogs traces inspect <trace-id> --project <project-id>` reads the same projection.

- Start with the exact trace ID. Retry a processing response within the run budget. A finalization failure needs pipeline evidence.
- Use the returned `traceUrl` in the report. Compare `metadata.appVersion`, `metadata.environment` and `metadata.source` to the run configuration when applicable.
- Continue with the returned `nextCursor` and `revision`. Restart the inspection if the revision changes and deduplicate only by span ID. Complete the topology before checking coverage.
- For an affected span, send `spanId` and the same `revision` to read its UI preview and span metadata.
- For full input or output, call `get_api_v1_public_traces_traceId_spans_spanId_payload` with `fields` and `revision` set to the inspected finalized revision. A `409` with `TRACE_REVISION_CHANGED` means the trace re-finalized between reads: restart inspection from the first page and read again. A field that is unavailable or truncated leaves the required full content missing; under a pinned read, `available: false` means the stored full content cannot be verified for that revision, so report full-payload evidence as unavailable. If the deployed payload action does not accept `revision`, report full-payload evidence as unavailable for that revision rather than combining reads.
- Use `identity.endUserId`, `identity.sdkSessionId`, and the snapshot's effective `sessionId` to check identity. Read application-owned metadata from the relevant root or span with the same revision.
- Read `pricing.spans` for billable operations. Use `costUsd` when `status` is `priced`, and read `failureReason` when it is `unpriced`. `missing_usage` and `missing_price` identify outstanding checks. Continue with `pricingAfterSpanId` set to `pricing.nextAfterSpanId` and the same `revision` until the cursor is null. Use `visibleInTrace` to find which spans have a drawer to inspect. Include hidden billable amounts when checking the trace total.

If the catalog offers only the existing trace, span, and payload reads, use them to establish the exact trace and the facts they can prove. For any required revision-bound check still missing, use an authorized UI read or report it as missing.

## 3. Compare the exercised path

- **Names and boundaries:** workflow label and root title identify the actual feature. Visible operations correspond to real code through supported source metadata or meaningful names/parents; model-only LLM labels retain a recognizable enclosing operation. No accidental helper workflows, duplicated gates or meaningless labels.
- **Structure:** one appropriate root, coherent parents, and coverage of the operations the run exercised. When setup wrote an expected trace, check every entry it lists, including evaluation, decision and side-effect steps, and report each one missing. Use [how NeatLogs turns received spans into the finalized trace](references/finalized-trace.md) to sort each difference between raw and displayed spans into expected processing, an instrumentation gap, or a processing issue. Separate requested tool calls from actual executions.
- **Content:** check workflow input and outcome in both the trace-list row and the workflow drawer. Check actual prompts, responses, tool/retrieval data, scores and relevant metadata for applicable kinds. Verify numeric scores as typed values, including zero. An empty retrieval can legitimately skip a downstream model call. Load only the per-kind guidance needed for the exercised path.
- **Identity:** compare recorded user, session and metadata values with the app's native records. For multi-turn runs, check distinct trace IDs and membership in the intended native session. A one-time run uses the trace ID as its effective session ID. Check that SDK and application version labels describe the correct artifacts.
- **Usage and prices:** check the recorded model and usage for real LLM calls, embedding and reranking operations. A run with no billable operations can correctly show zero. For billable spans, verify that saved costs reach the span display and trace total. Distinguish an explicit zero amount, missing usage and an unpriced model. Pricing rules and calculation stay in the finalizer.
- **Execution:** captured status, timing and error ownership match the run, including legitimate overlap. For downstream delivery, check the result under the correct turn or exact source reference. Report completed, attempted and blocked paths based on what happened.

## 4. Attribute, repair and rerun

For each mismatch, record expected versus observed behavior, trace/span/field evidence, coverage, confirmed/suspected/undetermined cause and the smallest next action. Compare source/received evidence with normalized, finalized and UI data through supported diagnostics. The public raw-span read establishes normalized receiver evidence. Treat a difference as a suspected processing or projection issue until the evidence ties both observations to the same span and processing generation.

Request `diagnostics: "true"` with the affected `spanId` and finalized `revision` from the same `inspect-setup` action. Compare the `normalized` and `finalized` observations and `changedFields`. A null observation means that row was not returned for the bounded read. Use [the finalized-trace rules](references/finalized-trace.md) to interpret the difference. If `decisionEvidence` is unavailable, the output alone does not prove a finalizer decision or root cause.

Missing received data may be application capture, SDK serialization/callback handling, sampling or delivery. Correct received data lost later indicates a processing/read issue when the boundary evidence supports it. Use the applicable finalizer rule and evidence for the affected span to decide if a difference is expected. Leave the cause undetermined when the relevant inputs or revision are unavailable.

For an authorized application capture fix, inspect the concrete local function/configuration and callers, then change only the responsible capture point. Preserve application behavior and explicit capture controls. SDK and NeatLogs processing defects require their own repair; return a safe explanation and diagnostic ID, leaving correct user code untouched.

Repeat with a fresh run after a repair. Stop when blocked, over the authorized run budget, or the same cause cannot be corrected with new evidence; do not loop identical costly runs or expand the application rewrite.

Report the outcome the way the user can act on it: the checks that passed, the checks that are missing or failed with the evidence for each, the scenarios covered, the exact trace links, and the next action. Say tracing is verified only when every check required for the selected scenario passed with evidence; missing optional metadata does not block that. Never describe an unexercised branch as verified.

When `NEATLOGS_SETUP_KEY_DIR` is set (a session opened by the NeatLogs CLI), record the result once before your final answer: `"$NEATLOGS_SETUP_CLI_NODE" "$NEATLOGS_SETUP_CLI_ENTRY" setup-verify report --passed <names...> --missing <names...>`. Use these check names: `correlation`, `finalization`, `names`, `hierarchy`, `kinds`, `input_output`, `identity`, `usage`, `pricing`, `timing`, `errors`, `coverage`, `processing`, `authorization`. Send only names, never user data or trace content. The CLI keeps the session open until this result is recorded or its timeout passes, then shows the result to the user. Before you end a turn to wait for the user, for example so they can use the app, run `"$NEATLOGS_SETUP_CLI_NODE" "$NEATLOGS_SETUP_CLI_ENTRY" setup-verify waiting`.
