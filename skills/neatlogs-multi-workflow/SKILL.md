---
name: neatlogs-multi-workflow
description: >
  Language-agnostic guidance for instrumenting a codebase that runs MULTIPLE independent
  workflows/features in one process (e.g. a copilot + a summarizer + a background job) with
  neatlogs, so each shows up as a distinct, filterable workflow in the dashboard. Use this in
  addition to the language skill (neatlogs-py / neatlogs-ts / neatlogs-go) when a single
  service or app has more than one independent feature or agent flow.
metadata:
  author: neatlogs
  language: any
---

# NeatLogs — Multiple Workflows in One Codebase

Most real services do more than one thing: a chat copilot, a summarizer, a report generator, a background evaluation job. Each is an **independent workflow** — its own inputs, its own shape, its own success criteria — and you want them to appear in the NeatLogs dashboard as *separate*, filterable workflows, not one blob.

This skill is **language-agnostic**. Apply it alongside the language skill (`neatlogs-py`, `neatlogs-ts`, `neatlogs-go`) — those cover `init()` and span APIs; this covers how to split one codebase into N workflows.

For EU projects, set the SDK init endpoint to `https://eu.ingest.neatlogs.com`. For other managed projects, omit the endpoint/base URL option and `NEATLOGS_ENDPOINT`.

Canonical docs: https://docs.neatlogs.com/sdk/multiple-workflows

## Completion gate

Before running a build, test, restart, or workflow, show every command and
obtain explicit user approval. Run the approved project checks, restart the
process that loads the changed boundaries, and exercise each changed workflow
entry point with safe representative input.

Through the target project's normal product trace view or supported public read
path, verify the exact finalized trace for each run. Every workflow must have
one meaningful root, its intended top-level workflow label and hierarchy, and
no duplicate operation spans. Do not use a legacy marker-discovery protocol or
infer success from installation, local logs, exporter flush, or HTTP
acceptance. Keep credentials out of commands, output, files, and agent context.
If any exact trace cannot be inspected, report that workflow's blocker and
leave it incomplete.

---

## Core rule

**`init()` is process-wide and single-shot.** Its `workflow_name` is ONE label for the whole process; calling `init()` again with a different name is a no-op. So you do **not** create multiple workflows by calling `init()` multiple times in one process.

NeatLogs takes a trace's Workflow from the SDK's `neatlogs.workflow_name`, which `init()` and every NeatLogs client set on all of their spans. A span attribute cannot override it. To get N workflows from one process, **give each workflow its own NeatLogs client with its own `workflow_name`, and run that workflow's entry point inside the client's activation**: the request handler, the job function or the queue-consumer callback where that feature's work starts.

---

## The two levels

A large service uses both:

1. **Separate process / boot path → separate `init()`.** Two things that boot independently (an HTTP server + a standalone worker; a main app + a mounted sub-app) each call `init()` with their own `workflow_name`. This works *because* they are separate boot paths.
2. **One process, many features → one client per feature.** The common case. Keep the process's `init()` (it carries integrations and anything not assigned to a feature), create one client per feature at startup, and activate it where that feature's work starts. This skill focuses here.

---

## Name vs. workflow — two different dashboard dimensions

| Dimension | What it is | Set by |
|---|---|---|
| **Root span name** | The **title** of an individual trace | The `name` passed when opening the root |
| **Workflow** | The **group** a trace belongs to (dashboard Workflow column / filter / analytics) | `workflow_name` of `init()` or of the client active when the spans were created |

> ⚠️ **Naming the root span is NOT enough to make a distinct workflow, and neither is a `neatlogs.workflow.name` span attribute.** Both leave the trace under the process's `init()` workflow. Only the active client's `workflow_name` changes it. Convention: use the same human-readable string for the client's `workflow_name` and the root's name so the trace title and Workflow column agree.

---

## The pattern per language

Create each client once at startup with the same API key and endpoint as `init()`, and pass the endpoint explicitly: a client does not read `NEATLOGS_ENDPOINT` in every SDK version. Tracing must stay optional: create the client only when the key is configured, and otherwise run the feature unchanged. Flush and shut each client down with the process.

### Python

```python
import contextlib
import os
import neatlogs

neatlogs.init(api_key=os.getenv("NEATLOGS_API_KEY"), workflow_name="my-service")  # process-wide default

copilot_client = (
    neatlogs.Client(
        api_key=os.environ["NEATLOGS_API_KEY"],
        endpoint=os.environ.get("NEATLOGS_ENDPOINT", "https://ingest.neatlogs.com"),
        workflow_name="Copilot chat",
    )
    if os.getenv("NEATLOGS_API_KEY")
    else None
)

@app.post("/copilot/chat")
async def copilot_chat(req):
    with copilot_client.activate() if copilot_client else contextlib.nullcontext():
        with neatlogs.trace("Copilot chat", kind="WORKFLOW"):
            return await run_copilot(req)

# at shutdown
if copilot_client:
    copilot_client.shutdown()
```

### TypeScript

```typescript
import { Client, trace } from 'neatlogs';

const copilotClient = process.env.NEATLOGS_API_KEY
  ? new Client({
      apiKey: process.env.NEATLOGS_API_KEY,
      endpoint: process.env.NEATLOGS_ENDPOINT ?? 'https://ingest.neatlogs.com',
      workflowName: 'Copilot chat',
    })
  : undefined;

const runTurn = () => trace({ name: 'Copilot chat', kind: 'WORKFLOW' }, async () => runCopilot(req));
const result = await (copilotClient ? copilotClient.activate(runTurn) : runTurn());

// at shutdown
await copilotClient?.shutdown();
```

### Go

```go
copilot, err := neatlogs.NewClient(ctx, neatlogs.Config{
    APIKey:       os.Getenv("NEATLOGS_API_KEY"),
    Endpoint:     os.Getenv("NEATLOGS_ENDPOINT"),
    WorkflowName: "Copilot chat",
})
if err != nil {
    copilot = nil // tracing stays optional
}
defer func() {
    if copilot != nil {
        _ = copilot.Shutdown(context.Background())
    }
}()

// per request
if copilot != nil {
    ctx = copilot.Context(ctx)
}
ctx, root, end := neatlogs.Trace(ctx, "Copilot chat")
defer end()
_ = root
```

---

## Choosing workflow boundaries

Treat each as its own workflow:

- **Distinct product features** — copilot, summarizer, autocomplete, report generator.
- **Distinct trigger types for the same logic** — synchronous API path vs. background/queue path, if you want them analyzed separately.
- **Distinct jobs in a worker** — each scheduled or event-driven job function.

Keep it **one workflow per feature area**, not per request and not per file. Use a stable, human-readable label. Environment/version → [tags](https://docs.neatlogs.com/sdk/tags); per-user/per-conversation → [sessions](https://docs.neatlogs.com/sdk/sessions) / [end-user identity](https://docs.neatlogs.com/sdk/end-user-identity) — none of these belong in the workflow name.

---

## Reference implementation

A typical one-process service keeps:

- **One `init(workflow_name="<service>")`** as the coarse fallback for anything not assigned to a feature.
- **One client per feature**, created at startup with that feature's `workflow_name`, and activated in the feature's handler or job before its root opens.
- **A separately-booted sub-app with its own `init(workflow_name=...)`** — level 1 (separate boot path → separate workflow).

Features that run outside any client's activation roll up under the `init()` workflow, which is how you can tell a missing activation from a naming problem.

