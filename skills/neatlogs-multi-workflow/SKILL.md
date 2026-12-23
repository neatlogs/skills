---
name: neatlogs-multi-workflow
description: Language-agnostic guidance for instrumenting a single process that runs multiple independent workflows or features with NeatLogs so each appears as a distinct, filterable workflow in the dashboard.
metadata:
  author: neatlogs
  language: any
---

# NeatLogs — Multiple Workflows in One Codebase

Apply this skill alongside `neatlogs-py`, `neatlogs-ts`, or `neatlogs-go` when one service runs multiple independent features (copilot, summarizer, background job) so each appears as a distinct, filterable workflow.

Complete [`references/phase-0-repo-scan.md`](references/phase-0-repo-scan.md) first (`file:line` entry points, exclude `/health` and non-AI CRUD) and size your workflow set (`2–25`/project) per [`references/naming-6-level-contract.md`](references/naming-6-level-contract.md). Use `https://eu.ingest.neatlogs.com` for EU projects; omit `init()` endpoint overrides for other managed projects. Docs: https://docs.neatlogs.com/sdk/multiple-workflows

## Core rule

**`init()` is process-wide and single-shot.** NeatLogs derives Workflow from the SDK's `neatlogs.workflow_name`, set by `init()` or the active client on all its spans. A `neatlogs.workflow.name` span attribute does **not** override an active `init()`/client `neatlogs.workflow_name` (it applies only when no SDK `neatlogs.workflow_name` is present).

1. **Separate boot path → separate `init()`.** Independent processes or mounted sub-apps each call `init(workflow_name=...)`.
2. **One process, many features → one `Client` per feature.** Keep one `init()` fallback, create one NeatLogs client per feature at startup, and activate it at the feature's entry point (handler, job, queue callback) before opening its root. Unactivated features roll up under `init()`.

## Dimensions

| Dimension | Purpose | Set by | Rules |
| --- | --- | --- | --- |
| **Workflow** | Low-cardinality **group** | `workflow_name` on `init()` or active `Client` (`neatlogs.workflow_name`; span `neatlogs.workflow.name` cannot override it) | `2–25` stable labels/project (`"Support Copilot"`) |
| **Session title** | Optional conversation label | Root `neatlogs.session.name` + immutable `neatlogs.session.id` (`parentSessionId` / `ParentSessionID` where supported) | PII-safe, `<= 255` scalars; **never** raw user prompts |
| **Trace title** | Distinct title per **turn/run** | Root `span.name` | e.g. `"Billing inquiry #4821 · Turn 2"` — **never** echo `workflow_name` or bare `"turn"` |

> **Renaming the root or setting span `neatlogs.workflow.name` never overrides an active SDK `init()` workflow** — only activating a feature `Client` changes it.

## Pattern per language

Create each client once at startup only when `NEATLOGS_API_KEY` is set (tracing stays optional), pass `endpoint` explicitly (clients do not read `NEATLOGS_ENDPOINT` in every SDK version), activate at entry, bind identity + per-turn `WORKFLOW` root + PII-safe `neatlogs.session.name`, and shut down with the process.

### Python

```python
import contextlib, os, neatlogs

neatlogs.init(api_key=os.getenv("NEATLOGS_API_KEY"), workflow_name="AI Service")
copilot = (
    neatlogs.Client(
        api_key=os.environ["NEATLOGS_API_KEY"],
        endpoint=os.environ.get("NEATLOGS_ENDPOINT", "https://ingest.neatlogs.com"),
        workflow_name="Support Copilot",
    ) if os.getenv("NEATLOGS_API_KEY") else None
)

@app.post("/copilot/chat")
async def copilot_chat(req):
    title = req.safe_topic[:255]  # safe metadata, never raw prompt
    with copilot.activate() if copilot else contextlib.nullcontext():
        with neatlogs.identify(session_id=req.session_id, end_user_id=req.user_id):
            with neatlogs.trace(f"{title} · Turn {req.turn}", kind="WORKFLOW") as root:
                root.set_attribute("neatlogs.session.name", title)
                return await run_copilot(req)
# shutdown: if copilot: copilot.shutdown()
```

### TypeScript

```typescript
import { Client, trace } from 'neatlogs';

const copilot = process.env.NEATLOGS_API_KEY
  ? new Client({
      apiKey: process.env.NEATLOGS_API_KEY,
      endpoint: process.env.NEATLOGS_ENDPOINT ?? 'https://ingest.neatlogs.com',
      workflowName: 'Support Copilot',
    })
  : undefined;

const title = Array.from(req.safeTopic).slice(0, 255).join('');
const runTurn = () =>
  trace(
    {
      name: `${title} · Turn ${req.turn}`, kind: 'WORKFLOW',
      sessionId: req.sessionId, parentSessionId: req.parentSessionId, endUserId: req.userId,
      attributes: { 'neatlogs.session.name': title },
    },
    async () => runCopilot(req),
  );
const result = await (copilot ? copilot.activate(runTurn) : runTurn());
// shutdown: await copilot?.shutdown();
```

### Go

```go
copilot, err := neatlogs.NewClient(ctx, neatlogs.Config{
    APIKey: os.Getenv("NEATLOGS_API_KEY"), Endpoint: os.Getenv("NEATLOGS_ENDPOINT"), WorkflowName: "Support Copilot",
})
if err != nil { copilot = nil } // tracing stays optional
defer func() { if copilot != nil { _ = copilot.Shutdown(context.Background()) } }()
if copilot != nil { ctx = copilot.Context(ctx) }
runes := []rune(req.SafeTopic) // safe metadata, never raw prompt
title := string(runes[:min(len(runes), 255)])
turnCtx := neatlogs.Identify(ctx, neatlogs.IdentifyOptions{
    SessionID: req.SessionID, ParentSessionID: req.ParentSessionID, EndUserID: req.UserID,
})
turnCtx, root, end := neatlogs.StartSpan(
    turnCtx, fmt.Sprintf("%s · Turn %d", title, req.Turn), "workflow",
    attribute.String("neatlogs.session.name", title),
)
defer end(); _ = root
```

## Boundaries & Completion gate

Keep `2–25` workflow buckets/project (one per product feature, trigger, or worker job); never put request/user IDs, paths, or env names in workflow names (use tags and `identify()`).

1. Show every build, test, restart, and workflow command and get explicit user approval before running it.
2. Restart the process loading the changed clients and exercise each changed workflow entry point with safe representative input.
3. Verify every workflow via [`references/cli-readability-gate.md`](references/cli-readability-gate.md) (`neatlogs-cli` `0.4.0` with `--credential-source profile` or `NEATLOGS_TOKEN` — never `nli_*` keys) or the dashboard: distinct workflow buckets, distinct per-turn titles, single meaningful root, zero duplicate spans.
4. Never infer success from installation, logs, exporter flush, or HTTP 2xx; keep credentials in process env only, run only approved idempotent checks without legacy marker-discovery, and give rollback/manual recovery steps on failure.
