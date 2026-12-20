---
name: neatlogs-multi-workflow
description: Language-agnostic guidance for instrumenting a single process that runs multiple independent workflows or features with NeatLogs so each appears as a distinct, filterable workflow in the dashboard.
metadata:
  author: neatlogs
  language: any
---

# NeatLogs — Multiple Workflows in One Codebase

Most real services run multiple independent features (copilot, summarizer, report generator, background job). Apply this language-agnostic skill alongside `neatlogs-py`, `neatlogs-ts`, or `neatlogs-go` so each feature appears as a separate, filterable workflow.

Complete [`references/phase-0-repo-scan.md`](references/phase-0-repo-scan.md) first to list all AI entry points (`file:line`), exclude `/health` and non-AI CRUD routes, and design your low-cardinality workflow set (`2–25` per project) per [`references/naming-6-level-contract.md`](references/naming-6-level-contract.md). For EU projects set the SDK init endpoint to `https://eu.ingest.neatlogs.com`; omit endpoint options for other managed projects. Canonical docs: https://docs.neatlogs.com/sdk/multiple-workflows

## Core rule

**`init()` is process-wide and single-shot.** Its `workflow_name` is ONE default label for the whole process; calling `init()` again is a no-op.

- **Separate process / boot path → separate `init()`.** An HTTP server and a standalone worker each call `init()` with their own default `workflow_name`.
- **One process, many features → one `init()`, a named `WORKFLOW` root per feature.** Open a `WORKFLOW` root at each feature's entry point and override `neatlogs.workflow.name` on that root.

## Workflow bucket vs. Trace title (distinct dimensions)

| Dimension | Purpose | Set by | Rules |
| --- | --- | --- | --- |
| **Workflow** | Low-cardinality **group** (dashboard Workflow column / filter) | Process default from `init()`, overridden per-root via `neatlogs.workflow.name` | `2–25` stable labels per project (`"Support Copilot"`, `"Report Generation"`) |
| **Session title** | Optional human-readable conversation label | Root attribute `neatlogs.session.name` (paired with immutable `neatlogs.session.id`) | PII-safe, `<= 255` scalars; **never** default to raw user prompts |
| **Trace title** | Distinct title of **one turn or run** | Root `span.name` passed when opening the root | e.g. `"Billing inquiry #4821 · Turn 2"` — **never** echo `neatlogs.workflow.name` verbatim and **never** use bare `"turn"` |

> **Never equate root `span.name` with `neatlogs.workflow.name`.** The span name distinguishes individual turns/runs; `neatlogs.workflow.name` groups them under one stable feature bucket. If a feature only renames the root without setting `neatlogs.workflow.name`, it stays under the single `init()` default workflow.

## Pattern per language

Open the root at the first line of the feature's work, set a distinct per-turn/per-run trace title as `span.name`, override `neatlogs.workflow.name` to the feature bucket, and optionally pass PII-safe `neatlogs.session.name` (`<= 255` scalars):

### Python

```python
import neatlogs

neatlogs.init(api_key=..., workflow_name="AI Service")  # process-wide fallback

@app.post("/copilot/chat")
async def copilot_chat(req):
    safe_title = req.safe_topic[:255]  # safe metadata, never raw prompt
    with neatlogs.identify(session_id=req.session_id, end_user_id=req.user_id):
        with neatlogs.trace(f"{safe_title} · Turn {req.turn}", kind="WORKFLOW") as root:
            root.set_attribute("neatlogs.workflow.name", "Support Copilot")
            root.set_attribute("neatlogs.session.name", safe_title)
            return await run_copilot(req)
```

### TypeScript

```typescript
import { trace } from 'neatlogs';

const safeTitle = Array.from(req.safeTopic).slice(0, 255).join('');
await trace(
  {
    name: `${safeTitle} · Turn ${req.turn}`,
    kind: 'WORKFLOW',
    sessionId: req.sessionId,
    endUserId: req.userId,
    attributes: {
      'neatlogs.workflow.name': 'Support Copilot',
      'neatlogs.session.name': safeTitle,
    },
  },
  async () => runCopilot(req),
);
```

### Go

```go
import "go.opentelemetry.io/otel/attribute"

runes := []rune(req.SafeTopic) // safe metadata, never raw prompt
safeTitle := string(runes[:min(len(runes), 255)])
turnCtx := neatlogs.Identify(ctx, neatlogs.IdentifyOptions{
    SessionID: req.SessionID,
    EndUserID: req.UserID,
})
turnCtx, root, end := neatlogs.StartSpan(
    turnCtx,
    fmt.Sprintf("%s · Turn %d", safeTitle, req.Turn),
    "workflow",
    attribute.String("neatlogs.workflow.name", "Support Copilot"),
    attribute.String("neatlogs.session.name", safeTitle),
)
defer end()
_ = root
```

## Choosing workflow boundaries

Create one workflow bucket (`2–25`/project) for each distinct product feature, trigger type (synchronous API vs. background queue), or worker job. Never put request IDs, user IDs, file paths, or environment names in `neatlogs.workflow.name` — use tags for environment/version and `identify()` for sessions/end-users.

## Completion gate

1. Show every build, test, restart, and workflow command and obtain explicit user approval before running it.
2. Restart the process that loads the changed boundaries and exercise each changed workflow entry point with safe representative input.
3. Verify every workflow through [`references/cli-readability-gate.md`](references/cli-readability-gate.md) (`neatlogs-cli` `0.3.0` with `--credential-source profile` or `NEATLOGS_TOKEN` — never send `nli_*` ingest keys to CLI reads) or the dashboard: distinct workflow buckets, distinct per-turn trace titles, single meaningful root, and zero duplicate spans.
4. Do not infer success from installation, local logs, exporter flush, or HTTP acceptance. If any workflow cannot be inspected, report its blocker and leave verification incomplete.

Keep credentials in the process environment only (never in commands, files, or output), run only approved idempotent checks without legacy marker-discovery, and provide rollback/manual recovery steps instead of claiming completion on failure.
