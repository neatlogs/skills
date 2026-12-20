# `neatlogs.init()`, Environment Variables & PII Redaction (`neatlogs-py`)

## `neatlogs.init()` Reference

| Parameter | Type | Default | Description |
|---|---|---|---|
| `api_key` | `str` | `None` | API key (or set `NEATLOGS_API_KEY` env var). If neither is set, spans are created locally but **silently not exported** — no error is raised |
| `workflow_name` | `str` | `None` | Low-cardinality workflow label for this application (`2–25` per project) |
| `instrumentations` | `list[str]` | `None` | Libraries to auto-instrument (e.g. `["openai", "langchain"]`) |
| `tags` | `list[str]` | `None` | Tags for filtering in dashboard |
| `user_id` | `str` | `None` | The **operator** running the SDK (developer / service account) — NOT your app's end-user. For end-user/session identity see [`sessions-and-propagation.md`](sessions-and-propagation.md) |
| `debug` | `bool` | `False` | Enable verbose logging to stderr |
| `pii_enabled` | `Optional[bool]` | `None` | Override the team-level server-side PII redaction setting. `True` = enable, `False` = disable, `None` (default) = use the team setting in the NeatLogs dashboard |
| `pii_entities` | `Optional[list[str]]` | `None` | Which Presidio entities to redact, e.g. `["PERSON", "EMAIL_ADDRESS"]`. Persisted to the project. `None` = keep the project's saved selection |
| `pii_span_types` | `Optional[list[str]]` | `None` | Override which span types have PII redaction applied. `None` = use team dashboard config |
| `capture_logs` | `bool` | `False` | Capture `neatlogs.log()`, stdlib `logging.*()`, and `print()` (via `capture_stdout=True` on `@span`) as LOG spans |
| `mask` | `callable` | `None` | Client-side mask function `(span_dict) -> span_dict` — see [Data Masking and PII](#data-masking-and-pii) |
| `isolate` | `Optional[bool]` | `None` | Route ALL neatlogs spans through a private tracer provider. `None` = auto-detect (isolates when a co-tenant LLM-observability tool like OpenLLMetry / Langfuse owns the global provider); `True`/`False` force the decision |
| `tracer_provider` | `Optional[Any]` | `None` | A private `TracerProvider` you created but did NOT install as the OTel global — neatlogs emits every span into it and never claims the global meter/logger. For full isolation from a co-tenant OTel pipeline. Implies isolation |

---

## Environment Variables

| Variable | Description |
|---|---|
| `NEATLOGS_API_KEY` | API key (alternative to `api_key` param) |

---

## Data Masking and PII

NeatLogs supports both client-side and server-side PII redaction.

### Client-Side Masking

Provide a `mask` callback to `init()` to redact sensitive data before spans leave the process. You can also pass `mask=fn` per-span via `@span(mask=fn)` or `trace(..., mask=fn)`.

The mask function receives a span dict and should return the (possibly mutated) span dict:

```python
def redact_pii(span):
    attrs = span.get("attributes", {})
    for key in list(attrs):
        if "email" in key or "password" in key:
            attrs[key] = "[REDACTED]"
    return span

neatlogs.init(mask=redact_pii)
```

The example above is illustrative — real redaction logic should target the specific attribute names your application writes (common ones: `input.value`, `output.value`, `llm.input_messages.*.message.content`).

### Server-Side PII Redaction

Enable automatic server-side redaction via `init()`. `pii_entities` / `pii_span_types` are persisted to the project, so the dashboard reflects whatever you pass here:

```python
neatlogs.init(
    pii_enabled=True,
    pii_entities=["PERSON", "EMAIL_ADDRESS", "PHONE_NUMBER"],  # None = keep saved selection
    pii_span_types=["LLM", "TOOL"],                            # None = keep saved selection
)
```
