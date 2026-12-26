# Sessions, End-Users & Cross-Process Propagation (`neatlogs-py`)

## Sessions & End-Users

Attaching session + end-user identity lets you analyze usage / cost / errors per customer and segment, view multi-turn conversation timelines, and replay a customer's conversation.

Model: **one turn = one trace**; a **session** groups the turns of one conversation (same immutable `session_id` on every turn); the **end-user** is per session (same `end_user_id` on every turn). Identity is stamped on the **trace root only** — child spans ignore these params; the backend rolls it up. There is NO session or end-user param on `init()`.

Set identity in one of three ways, using distinct per-turn trace titles (see [`naming-6-level-contract.md`](naming-6-level-contract.md)):

```python
# 1. On a trace root + optional PII-safe session title (<= 255 chars; never raw prompts)
with neatlogs.trace(
    "Billing inquiry #4821 · Turn 1",
    kind="WORKFLOW",
    session_id="conv_123",
    end_user_id="u_456",
    end_user_metadata={"plan": "pro"},
) as root:
    root.set_attribute("neatlogs.session.name", "Billing inquiry #4821")
    ...

# 2. On a @span root (WORKFLOW / AGENT / CHAIN)
@neatlogs.span(
    kind="WORKFLOW",
    name="Billing inquiry #4821 · Turn 2",
    session_id="conv_123",
    end_user_id="u_456",
    end_user_metadata={"plan": "pro"},
)
def handle_turn(...):
    ...

# 3. Wrapper-only code (you only call neatlogs.wrap(...) and have no root of your own).
# The wrapped call's trace root inherits the identify() context (framework roots do too):
with neatlogs.identify(
    session_id="conv_123",
    end_user_id="u_456",
    end_user_metadata={"plan": "pro"},
):
    client.chat.completions.create(...)
```

Until a dedicated `session_name` parameter ships in `neatlogs.identify()`, attach PII-safe session titles directly via `root.set_attribute("neatlogs.session.name", safe_title[:255])` on the root span. Never default `neatlogs.session.name` to a raw user prompt.

---

## Cross-Process Propagation

To keep **one logical trace** when a request crosses a service boundary (Python → Python/Go/TypeScript, gateway → worker), carry the active span as W3C `traceparent`/`tracestate` headers: the **caller injects**, the **callee extracts**. Both helpers use NeatLogs' **private** propagator — they never read or replace the global OTel propagator, so propagation stays isolated from any co-tenant tracer (Datadog / Langfuse / OpenLLMetry).

- **`neatlogs.inject_trace_context(carrier) -> bool`** — caller side, right before an outbound request. `carrier` is any mutable header mapping (a `dict`, a `requests` `CaseInsensitiveDict`, …). Returns `True` when a NeatLogs span was active and headers were written; `False` when nothing is active (carrier untouched). An upstream `traceparent` already present is preserved, not overwritten.
- **`neatlogs.extract_trace_context(carrier, *, session_id=None, end_user_id=None, end_user_metadata=None)`** — callee side, a **context manager**. Inside it the next `trace()` / `@span` / `wrap()` root nests under the remote span and shares its `trace_id`. No valid `traceparent` → no-op passthrough (identity still binds).

```python
import neatlogs, requests

# Caller — inject before sending.
with neatlogs.trace("Billing inquiry #4821 · Turn 1", kind="WORKFLOW"):
    headers = {"content-type": "application/json"}
    if neatlogs.inject_trace_context(headers):
        requests.post(url, headers=headers, json=payload)

# Callee (e.g. a FastAPI/Flask handler) — extract to continue the trace.
@app.post("/tool")
def handle(req):
    with neatlogs.extract_trace_context(
        req.headers,
        session_id=req.session_id,   # identity does NOT ride the wire — re-bind it here
        end_user_id=req.user_id,
    ):
        with neatlogs.trace("invoice_lookup", kind="TOOL") as span:  # joins the caller's trace as a child
            # If the callee starts a new session_id distinct from the caller's,
            # set a fresh PII-safe neatlogs.session.name (or omit it) so it never inherits the parent's title.
            ...
```

> Use these helpers, **NOT** a bare `opentelemetry.propagate.inject(headers)` — the bare call reads the global propagator, which under NeatLogs' private-provider isolation does not see the active span and writes an empty carrier. Identity does not travel on `traceparent`; re-bind it on the callee from trusted request metadata. Peers in Go and TypeScript (`InjectTraceContext` / `ExtractTraceContext`, `injectTraceContext` / `extractTraceContext`) speak the same W3C wire format.
