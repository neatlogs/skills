# Long-Running Servers & Multiple Projects (`neatlogs-py`)

## Long-Running Servers

For server applications, call `neatlogs.init()` **once at startup** and flush/shutdown **once at shutdown**. Spans batch automatically every `flush_interval` (default 5 s) — do not call `flush()` / `shutdown()` per request.

Decorate each AI endpoint handler with `@span(kind="WORKFLOW")` (or open a `WORKFLOW` root with a distinct per-turn trace title) so the whole request (its LLM calls, tools, and your own steps) groups under one root per request.

```python
import neatlogs
from fastapi import FastAPI
from contextlib import asynccontextmanager

neatlogs.init(
    api_key="...",  # Get from https://app.neatlogs.com/settings/api-keys (or set NEATLOGS_API_KEY env var)
    workflow_name="Support API",
    instrumentations=["openai"],
)

from openai import OpenAI  # Import AFTER init()

client = OpenAI()

@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    # Called once when the server shuts down — flush remaining spans
    import asyncio
    await asyncio.to_thread(neatlogs.flush)
    await asyncio.to_thread(neatlogs.shutdown)

app = FastAPI(lifespan=lifespan)

@app.get("/ask")
@neatlogs.span(kind="WORKFLOW", name="Support answer · Turn 1")
async def ask(q: str):
    response = client.chat.completions.create(
        model="gpt-4o",
        messages=[{"role": "user", "content": q}],
    )
    return {"answer": response.choices[0].message.content}
    # DO NOT call flush() here — would flush on every request (performance issue)
```

For non-FastAPI servers, hook `neatlogs.flush()` + `neatlogs.shutdown()` into the framework's shutdown event (or an `atexit` handler). See [`troubleshooting.md` §5](troubleshooting.md#5-flush--shutdown-gotcha) for the async gotcha.

---

## Multiple Projects (Secondary Clients)

**Python only, `neatlogs>=1.4.19`.** This is for a narrower, rarer need than [Long-Running Servers](#long-running-servers) above: some traces from this SAME process need to go to a genuinely DIFFERENT Neatlogs project — different API key, fully isolated pipeline — not just a different `workflow_name` label in the same project. The usual trigger is multi-tenant: each tenant has their own Neatlogs project.

Do NOT call `neatlogs.init()` a second time for this — it's a no-op. Use `neatlogs.Client(...)` instead:

```python
import os
import neatlogs

# The process-wide default — unchanged, still called once.
neatlogs.init(api_key=os.environ["NEATLOGS_API_KEY"], workflow_name="Support Service")

# A second, fully isolated project for this tenant — NOT another init().
tenant_client = neatlogs.Client(
    api_key=tenant_api_key,
    workflow_name="Tenant Copilot",
    capture_logs=True,   # only if you also want neatlogs.log() routed to this client
)

with tenant_client.activate():
    # Everything in here — wrap(), trace(), @span, log() — routes to
    # tenant_client's pipeline. contextvars-scoped, so concurrent requests
    # for DIFFERENT tenants never leak into each other's traces.
    client = neatlogs.wrap(OpenAI())
    with neatlogs.trace("Tenant inquiry · Turn 1", kind="WORKFLOW"):
        response = client.chat.completions.create(...)

# Outside the block, back to the default init() pipeline.
```

`tenant_client.wrap(target)` is a shortcut for `with tenant_client.activate(): neatlogs.wrap(target)` in one call. Each `Client` has its own `flush()`/`shutdown()`, independent of the default pipeline and of every other `Client` — flushing one never flushes another. `Client` has no singleton guard like `init()` does — a real multi-tenant app builds/caches ONE per tenant, keyed by tenant id, not a single hardcoded extra one.

Two gotchas: if the same logical run can be entered more than once in-process (e.g. a handler invoked directly for the same request), track the active `WORKFLOW` span (a `ContextVar` works) and reuse it instead of activating again — otherwise you get a `WORKFLOW`-inside-`WORKFLOW` staircase; only the outermost call should flush. And in a long-running process, call `flush()` explicitly at the end of each run — the `atexit` hook only fires at process exit, so relying on it alone delays visibility until shutdown.

**Being mounted/routed differently within one process is not itself a signal for anything — almost everything stays on one project.** Different features, different routes, even a sub-app mounted into the same process (`app.mount(...)` or equivalent) all just get their own `neatlogs.workflow.name`; a separately-booted worker process gets its own ordinary `init()` call with the SAME key, no conflict. `Client` is for a narrower, different situation: this code's telemetry genuinely belongs to a DIFFERENT project — either (a) different tenants/customers routed at runtime (explicit multi-tenant SaaS), or (b) this code reads/analyzes ANOTHER project's traces as its own input data, so its own traces landing there would corrupt what it's analyzing. Confirm with the user rather than guessing. If you find an EXISTING second `init()`-style call already trying to target different credentials inside one process, flag it explicitly — `init()` warns and returns on a second call. TypeScript and Go have no equivalent yet.
