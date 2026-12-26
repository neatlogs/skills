# `neatlogs.Init()` Config & Verification (`neatlogs-go`)

## `neatlogs.Init()` Config Reference

| Field | Type | Default | Description |
|---|---|---|---|
| `APIKey` | `string` | `NEATLOGS_API_KEY` env | Auth key. Empty (after env fallback) → export disabled, spans dropped |
| `Endpoint` | `string` | `NEATLOGS_ENDPOINT`, then `https://ingest.neatlogs.com` | OTLP/HTTP base URL; set to `https://eu.ingest.neatlogs.com` for EU projects |
| `WorkflowName` | `string` | caller source path, then `neatlogs-app` | Low-cardinality workflow label for this service (`2–25` per project) |
| `Tags` | `[]string` | `nil` | Attached to every span as a resource attribute |
| `Debug` | `bool` | `false` | Verbose diagnostics on stderr |
| `DisableExport` | `bool` | `false` | Drop all spans instead of sending (useful in tests) |

> `Init` has **no** session or end-user field. Those are per-request — bind them with `neatlogs.Identify(ctx, neatlogs.IdentifyOptions{...})` (see [`sessions-and-end-users.md`](sessions-and-end-users.md)).

`neatlogs.Version` is exported (`const`) and stamped on every trace as the `service.version` resource attribute plus the instrumentation-scope version.

## Verification Checklist

Run the repository's existing checks (`go test ./...` and `go build ./...`; run `go mod tidy` first when dependencies changed). Restart the real server, worker, or binary after changing startup instrumentation, then exercise the actual instrumented path.

Verify the persisted trace through [`cli-readability-gate.md`](cli-readability-gate.md) or the Neatlogs dashboard, not merely local debug output:

- **`WrapGenAI`**: confirm one canonical `llm` span per call nested under the expected `workflow`, with input/output messages and token usage.
- **Explicit helpers**: confirm each `StartLLMSpan` / `StartRetrieverSpan` records I/O (an empty retriever result is `"[]"`, not omitted). `StartRetrieverSpan` emits canonical `neatlogs.retriever.*` (never legacy `neatlogs.retrieval.*`).
- **Google ADK**: confirm one `workflow` root with expected `llm` and `tool` children, populated root and LLM I/O, and token usage when returned. For A2A, confirm the semantic `agent` span and zero transport-only `HTTP` spans.
