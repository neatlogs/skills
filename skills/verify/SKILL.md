---
name: verify
description: Verify a real application run in NeatLogs after finalization, checking readable operation names, hierarchy, I/O, identity, usage and pricing, and distinguishing instrumentation, SDK and processing gaps. Use for /neatlogs:verify or missing/incorrect traces; not for grading application answer quality.
metadata:
  status: draft
---

# NeatLogs verify

Check what the selected application actually did against what NeatLogs shows. Use setup's expected trace when there is one; otherwise read the entry point and its callers first. Do not assume a fixed tree or require every span kind.

Read shared [trace semantics](../setup/references/trace-semantics.md) and [the verification actions](../setup/references/mcp-capabilities.md#verification-needs).

## 1. Exercise and identify the exact run

Use the connection and project from setup. If verification starts on its own, follow the [project selection rules](../setup/references/project-selection.md) first.

Follow [real-run capture](../setup/references/verification-run.md) with the app's real entry point. Ask the user to exercise the workflow when you cannot. For a multi-turn app, capture two turns in one native session and check that another conversation stays separate. If the run cannot be identified, report which evidence is missing.

## 2. Read the finalized trace

- Wait until the trace is finalized, within the run budget. A failed finalization is a processing failure, not a pending one.
- Read one action at a time. A workspace runs few shared actions at once, and a parallel read can be refused with a long wait.
- Read every page at one `revision`, then check coverage. If the revision changes, or a read returns `TRACE_REVISION_CHANGED`, start again from the first page.
- Read the full input or output of a span you need to judge. `available: false` or a truncated value means that evidence is missing. It is never an empty result or a pass.
- Check the trace list row and the workflow drawer separately. When a browser is available and signed in, open the trace there too.

## 3. Compare

Use [how NeatLogs turns received spans into the finalized trace](references/finalized-trace.md) to sort each difference into expected processing, an instrumentation gap, or a processing issue.

- **Names:** the workflow label and root title identify the feature. Each visible operation maps to real code. No helper workflows or duplicated operations.
- **Structure:** one root, coherent parents, and every operation the run exercised. Check each entry of the expected trace, including evaluation, decision and side-effect steps, and report each one missing. A requested tool call is not an executed one.
- **Content:** the real workflow input and outcome, prompts, responses, tool and retrieval data. Scores are typed values, including zero. An empty retrieval can correctly skip a model call.
- **Identity:** user, session and metadata match the app's own records. Turns have distinct trace IDs in one session. A one-time run's session ID is its trace ID.
- **Usage and cost:** real model, embedding and reranking calls have a model and usage, and their saved cost reaches the span and the total. Tell apart a real zero, missing usage and an unpriced model. Include hidden billable spans in the total.
- **Execution:** status, timing and errors match the run. Report completed, attempted and blocked paths as they happened.

## 4. Attribute, repair and rerun

For each mismatch, record expected and observed behavior, the span and field, and the smallest next action. Mark the cause as confirmed, suspected or undetermined.

For an affected span, request `diagnostics: "true"` with its `spanId` and the same `revision`, and compare `normalized`, `finalized` and `changedFields`. Data missing on receipt points to capture, the SDK or delivery. Data received correctly and lost later points to processing. Without evidence for both sides, leave the cause undetermined.

- **Instrumentation gap:** change only the responsible capture point, and keep the application's behavior and capture opt-outs.
- **SDK or NeatLogs issue:** report it with the evidence and leave the user's code alone.

Repeat with a fresh run after a repair. Stop when blocked, over budget, or out of new evidence.

## 5. Report

Give the checks that passed, the ones missing or failed with their evidence, the scenarios covered, the trace links and the next action. Say tracing is verified only when every check required for the scenario passed. Never describe a path that did not run as verified.

When `NEATLOGS_SETUP_KEY_DIR` is set, record the result once before your final answer: `"$NEATLOGS_SETUP_CLI_NODE" "$NEATLOGS_SETUP_CLI_ENTRY" setup-verify report --passed <names...> --missing <names...>`. Use these names: `correlation`, `finalization`, `names`, `hierarchy`, `kinds`, `input_output`, `identity`, `usage`, `pricing`, `timing`, `errors`, `coverage`, `processing`, `authorization`. Send only names, never trace content. Before ending a turn to wait for the user, run the same command with `setup-verify waiting`.
