---
name: neatlogs-multi-workflow
description: Language-agnostic guidance for instrumenting a single process that runs multiple independent workflows or features with NeatLogs so each appears as a distinct, filterable workflow in the dashboard.
metadata:
  author: neatlogs
  language: any
---

# NeatLogs — Multiple Workflows in One Codebase

Apply with `neatlogs-py`, `neatlogs-ts`, or `neatlogs-go` when one service runs multiple independent features so each appears as a distinct, filterable workflow.

Complete [`references/phase-0-repo-scan.md`](references/phase-0-repo-scan.md) (`file:line` entry points, exclude `/health` and non-AI CRUD) and size workflows (`2–25`/project) per [`references/naming-6-level-contract.md`](references/naming-6-level-contract.md). Use `https://eu.ingest.neatlogs.com` for EU projects; omit `endpoint` overrides for other managed projects. Docs: https://docs.neatlogs.com/sdk/multiple-workflows

## Core rule

**`init()` is process-wide and single-shot.** Workflow comes from SDK `neatlogs.workflow_name`, set by `init()` or the active `Client`; a span `neatlogs.workflow.name` attribute does **not** override it.

1. **Separate boot path → separate `init()`.** Independent processes or mounted sub-apps call `init(workflow_name=...)`.
2. **One process, many features → one `Client` per feature.** Keep one `init()` fallback, create one `Client` per feature at startup, and activate it at entry before opening the root. Unactivated features roll up under `init()`.

## Dimensions

| Dimension | Purpose | Set by | Rules |
| --- | --- | --- | --- |
| **Workflow** | Low-cardinality **group** | `workflow_name` on `init()` or active `Client` (`neatlogs.workflow_name`; span `neatlogs.workflow.name` cannot override it) | `2–25` stable labels/project (`"Support Copilot"`) |
| **Session title** | Optional conversation label | Root `neatlogs.session.name` + immutable `neatlogs.session.id` (`parentSessionId` / `ParentSessionID` where supported) | PII-safe, `<= 255` scalars; **never** raw user prompts |
| **Trace title** | Distinct title per **turn/run** | Root `span.name` | e.g. `"Billing inquiry #4821 · Turn 2"` — **never** echo `workflow_name` or bare `"turn"` |

> **Renaming the root or setting span `neatlogs.workflow.name` never overrides an active SDK `init()` workflow** — only activating a feature `Client` changes it.

## Pattern per language

Create each `Client` once at startup when `NEATLOGS_API_KEY` is set (tracing stays optional). Omit `endpoint` on `Client` for non-EU managed projects unless an EU, `NEATLOGS_ENDPOINT`, or self-hosted override is needed (matching `neatlogs-py`). In Python, `neatlogs.wrap(...)` and `neatlogs.langchain_handler()` resolve the active `Client` dynamically at **call time** inside `with client.activate():`. At shutdown, call each `client.shutdown()` before global `neatlogs.flush()` and `neatlogs.shutdown()` (settle multiple clients independently via `try/finally` or `Promise.allSettled`).

### Python

```python
import contextlib, os, neatlogs

neatlogs.init(api_key=os.getenv("NEATLOGS_API_KEY"), workflow_name="AI Service")
kw = {"endpoint": os.environ["NEATLOGS_ENDPOINT"]} if os.getenv("NEATLOGS_ENDPOINT") else {}
copilot = (
    neatlogs.Client(api_key=os.environ["NEATLOGS_API_KEY"], workflow_name="Support Copilot", **kw)
    if os.getenv("NEATLOGS_API_KEY") else None
)

@app.post("/copilot/chat")
async def copilot_chat(req):
    title = req.safe_topic[:255]  # safe metadata, never raw prompt
    with copilot.activate() if copilot else contextlib.nullcontext():
        with neatlogs.identify(session_id=req.session_id, end_user_id=req.user_id):
            with neatlogs.trace(f"{title} · Turn {req.turn}", kind="WORKFLOW") as root:
                root.set_attribute("neatlogs.session.name", title)
                return await run_copilot(req)
# shutdown: if copilot: copilot.shutdown(); neatlogs.flush(); neatlogs.shutdown()
```

### TypeScript

```typescript
import { Client, trace, flush, shutdown } from 'neatlogs';

const copilot = process.env.NEATLOGS_API_KEY
  ? new Client({
      apiKey: process.env.NEATLOGS_API_KEY,
      ...(process.env.NEATLOGS_ENDPOINT ? { endpoint: process.env.NEATLOGS_ENDPOINT } : {}),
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
// shutdown: try { await Promise.allSettled([copilot?.shutdown()]); await flush(); } finally { await shutdown(); }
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
