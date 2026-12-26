# 6-Level Semantic Naming Contract

Apply this hierarchy across Python, TypeScript, Go, and direct ingest so traces, sessions, and workflows stay scannable, filterable, and privacy-safe.

## The 6 Levels

| Level | Field / Attribute | Rules & Cardinality | Good Example | Anti-Pattern |
| --- | --- | --- | --- | --- |
| **1. Project** | API key / project boundary | One project per app or tenant boundary | `acme-support-prod` | Mixing tenants under one key |
| **2. Workflow** | `init()` / per-feature `Client` (`workflow_name`, `workflowName`, `WorkflowName`) | **Low cardinality: `2–25` per project.** Stable label per feature | `"Support Copilot"`, `"Invoice Triage"` | Per-request IDs, user IDs, or 100+ routes |
| **3. Session** | `neatlogs.session.id` + `neatlogs.session.name` | **Immutable opaque ID** (survives renames) + **PII-safe title `<= 255` Unicode scalars** | ID: `conv_8f2a9c`, Name: `"Billing discrepancy #4821"` | Raw user prompt as title; mutable title as `session_id` |
| **4. Trace Title** | Root `span.name` | Distinct per-turn/per-run title (`"<Session Title> · Turn <N>"`) | `"Billing discrepancy #4821 · Turn 2"` | Echoing `workflow_name`, `"turn"`, `"chat"`, or `"run"` |
| **5. Agent / Chain** | `AGENT` / `CHAIN` (`neatlogs.agent.name`) | Named internal roles/stages; propagate W3C `traceparent` across services | `"triage_router"`, `"sql_analyst"` | Anonymous wrappers or nested `WORKFLOW` roots |
| **6. Leaf Spans** | `LLM`, `TOOL`, `RETRIEVER`, `RERANKER`, `EMBEDDING`, `VECTOR_STORE` | **Single capture owner** per operation; canonical `neatlogs.retriever.*` | `"search_invoices"`, `"gpt-4o"` | Double-captured LLM spans or `HTTP` AI spans |

## Privacy, Cardinality & Cross-Service Rules

- **SDK workflow attribution vs. direct ingest:** Set Workflow via `init()` or a per-feature `Client` (`neatlogs.Client`, `new Client`, `neatlogs.NewClient`), which sets `neatlogs.workflow_name`. Span `neatlogs.workflow.name` never overrides an active SDK `init()`/`Client` workflow (direct HTTP/OTLP ingest only).
- **Immutable ID vs mutable title:** Keep `neatlogs.session.id` opaque and stable across all turns so renaming a conversation never fragments its timeline.
- **Never default `neatlogs.session.name` to a raw user prompt.** Derive titles (`<= 255` scalars) from safe domain metadata (ticket subject, workspace/doc label, sanitized topic) or omit until a safe title exists.
- **Distinct per-turn Trace Titles:** Format root `span.name` per turn or run (for example `"<Session Title> · Turn <N>"`). Never echo `workflow_name` verbatim as root `span.name` and never use `"turn"`.
- **Cross-service W3C propagation & child session reset:** Across process boundaries (`A8`), propagate W3C `traceparent`/`tracestate` via Neatlogs' private helpers (`inject_trace_context`/`extract_trace_context` or language equivalent) and re-bind identity on the callee. Whenever a child flow switches to a **new** `session_id`, explicitly reset or set its own `neatlogs.session.name` so it never inherits the parent's title.

## Verified "Until Then" Root-Span Attribute Passthrough

Until dedicated `session_name` options ship in every SDK, bind documented identity fields via `identify` / `Identify` and set `neatlogs.session.name` directly on the root span (never invent undocumented SDK parameters):

**Python:**
```python
with neatlogs.identify(session_id=session_id, end_user_id=end_user_id):
    with neatlogs.trace(f"{safe_title} · Turn {turn}", kind="WORKFLOW") as root:
        root.set_attribute("neatlogs.session.name", safe_title[:255])
        run_turn()
```

**TypeScript:**
```typescript
await trace(
  {
    name: `${safeTitle} · Turn ${turn}`,
    kind: 'WORKFLOW',
    sessionId,
    endUserId,
    attributes: {
      'neatlogs.session.name': Array.from(safeTitle).slice(0, 255).join(''),
    },
  },
  async () => runTurn(),
);
```

**Go:**
```go
runes := []rune(safeTitle)
sessionName := string(runes[:min(len(runes), 255)])
turnCtx := neatlogs.Identify(ctx, neatlogs.IdentifyOptions{
    SessionID: sessionID,
    EndUserID: endUserID,
})
turnCtx, root, end := neatlogs.StartSpan(
    turnCtx,
    turnTitle,
    "workflow",
    attribute.String("neatlogs.session.name", sessionName),
)
defer end()
_ = root
```
