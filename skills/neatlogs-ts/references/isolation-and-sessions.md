# OTel Isolation, Trace Input/Output & Sessions (`neatlogs-ts`)

## OTel Isolation

Neatlogs runs on a **private `TracerProvider` and a private active-context store** — it never registers globally, and never adopts or shuts down a foreign global provider. A co-tenant tracer's active span (Datadog, Braintrust, another OTel SDK) can't become a Neatlogs parent, and vice-versa; `trace()`, auto-roots, `log()`, and `isRootSpan()` all resolve the active span from the private store.

- **`tracerProvider`** (init option): pass your own `BasicTracerProvider` — the SDK adds processors + flushes but never registers it globally or shuts down.
- **`registerShutdownHandlers`** (init option): `beforeExit`/`SIGTERM`/`SIGINT` flush + shutdown; defaults `true` when Neatlogs owns the provider (so scripts drain spans), `false` when you pass `tracerProvider`.
- **`injectTraceContext(carrier)`**: caller-side W3C propagation. Returns `false` if no valid Neatlogs span is active.
- **`extractTraceContext(carrier, fn)`**: callee-side continuation. Runs `fn` under the inbound remote parent in Neatlogs' private context and returns its sync value or Promise. Invalid/missing headers are a fail-open passthrough.

```typescript
import { extractTraceContext, injectTraceContext, trace } from 'neatlogs';
const headers: Record<string, string> = {};
if (injectTraceContext(headers)) await fetch(url, { headers });

await extractTraceContext(request.headers, () =>
  trace({ name: 'invoice_lookup', kind: 'TOOL' }, async () => { /* joins caller's trace */ }),
);
```

---

## Trace Input and Output

`setTraceInput(value)` and `setTraceOutput(value)` set what the trace shows as its INPUT and OUTPUT, on the ROOT span. Use them when the app's own arguments or result are not readable, such as a request object or a status object. Pass the user's message, not the whole payload.

They work inside `trace()`, inside `span()` functions, in LangGraph nodes traced by `langchainHandler()`, and in OpenAI Agents tools and guardrails traced by `openaiAgentsProcessor()`. Outside a running trace they do nothing and never throw, so call them before the run ends, not after it returns.

`setTraceInput`, and both of them inside LangGraph or OpenAI Agents callbacks, need an SDK version that exports `setTraceInput`. Check the installed package first; if it does not, wrap the run in `trace()` and use `setTraceOutput` there.

```typescript
import { trace, setTraceInput, setTraceOutput } from 'neatlogs';
await trace({ name: 'Onboarding plan · Turn 1', kind: 'WORKFLOW', sessionId }, async () => {
  setTraceInput(request.message); // the question, not the whole request
  const plan = await proposePlan(request);
  setTraceOutput(plan.title); // the plan, not the raw status object
});
```

---

## Sessions & End-Users

Track **your app's end-users** and group a conversation's turns so you can analyze usage/cost/errors per customer & segment, view multi-turn timelines, and do per-customer replay.

Model: **one turn = one trace**; a **session** groups the turns of a conversation (pass the same immutable `sessionId` on every turn). The end-user is per session. Identity is stamped on the **trace ROOT only** — the backend rolls it up; child spans ignore these fields. `init()` does **not** accept any session/end-user param.

Three ways to declare identity (per-request), using distinct per-turn trace titles and optional PII-safe `neatlogs.session.name` (`<= 255` scalars; never default to raw user prompts — see [`naming-6-level-contract.md`](naming-6-level-contract.md)):

```typescript
// 1. On a trace() root with optional PII-safe session title passthrough
await trace(
  {
    name: 'Billing inquiry #4821 · Turn 1',
    kind: 'WORKFLOW',
    sessionId: 'conv_123',
    parentSessionId: 'parent_456', // optional lineage
    endUserId: 'u_456',
    endUserMetadata: { plan: 'pro' },
    attributes: { 'neatlogs.session.name': 'Billing inquiry #4821' },
  },
  async () => { /* ... */ },
);

// 2. On a span() root
span(
  {
    kind: 'WORKFLOW',
    name: 'Billing inquiry #4821 · Turn 2',
    sessionId: 'conv_123',
    endUserId: 'u_456',
    endUserMetadata: { plan: 'pro' },
  },
  fn,
);

// 3. Wrapper-only code (no root of your own — you only call wrap*(...))
await identify(
  { sessionId: 'conv_123', parentSessionId: 'parent_456', endUserId: 'u_456', endUserMetadata: { plan: 'pro' } },
  async () => {
    await client.chat.completions.create(/* ... */); // the LLM root inherits the identity
  },
);
```

When a child flow starts a **new** `sessionId` distinct from its parent's, explicitly set a fresh PII-safe `neatlogs.session.name` (or omit it) so it never inherits the parent's title.

For retrieval spans, always emit the canonical `neatlogs.retriever.*` namespace. `neatlogs.retrieval.*` is an ingestion-only legacy alias.

> **Browser SDK** (`neatlogs/browser`) uses the same field names — `endUserId`, `endUserMetadata`, `sessionId` — as client-constructor defaults or per-call on `trace()` / `trackAI()`.
