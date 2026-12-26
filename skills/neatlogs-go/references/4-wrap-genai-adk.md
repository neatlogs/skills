# Step 4: Capture LLM calls (Gemini, Google ADK & direct providers)

Pick the path(s) that match how the app calls models. The Go SDK uses a
**private provider**, so nothing is auto-captured — every model call is
instrumented explicitly.

## A. Gemini via `WrapGenAI`

Wrap a `*genai.Client` (from `google.golang.org/genai`) once with `nlgenai.WrapGenAI(client)`.
`WrapGenAI` returns `*nlgenai.GenAIModels`, so call `gc.GenerateContent(ctx, ...)` directly
(**never** `gc.Models.GenerateContent(...)` like raw `*genai.Client`) — every `GenerateContent`
becomes a traced LLM span with prompt/response text under an auto `workflow` root.
`WrapGenAI` lives in the `contrib/genai` module (alias it `nlgenai`):

```go
import (
    "github.com/neatlogs/neatlogs-go"
    nlgenai "github.com/neatlogs/neatlogs-go/contrib/genai"
    "google.golang.org/genai"
)

client, err := genai.NewClient(ctx, &genai.ClientConfig{
    APIKey:  os.Getenv("GOOGLE_API_KEY"),
    Backend: genai.BackendGeminiAPI,
})
if err != nil {
    log.Fatal(err)
}

gc := nlgenai.WrapGenAI(client) // wrap once

temp := float32(0.7)
resp, err := gc.GenerateContent(ctx, "gemini-2.5-flash",
    []*genai.Content{{
        Role:  genai.RoleUser,
        Parts: []*genai.Part{{Text: "Explain goroutines in one sentence."}},
    }},
    &genai.GenerateContentConfig{
        Temperature:       &temp,
        MaxOutputTokens:   2048,
        SystemInstruction: &genai.Content{Parts: []*genai.Part{{Text: "You are concise."}}},
    },
)
```

`WrapGenAI` is the capture owner for these calls. Do not add `Trace`,
`StartSpan(..., "llm")`, or `StartLLMSpan` around a call made through `gc`; doing
so creates a duplicate LLM span. Add a custom `workflow`, `chain`, or `agent`
parent only when the application function itself owns a real request, agent
loop, or multi-step pipeline; keep the wrapped model call as its single LLM
child.

`GenerateContent`, `GenerateContentStream`, `EmbedContent`, and `CountTokens` are
traced; any other method is reachable via `gc.Raw()`.

### Reasoning-model note (important)

`gemini-2.5-flash` is a **reasoning model** — its thinking tokens count against
`MaxOutputTokens`. Keep `MaxOutputTokens` **generous** (e.g. `2048`), not small
(`256`), or the model spends the budget on hidden reasoning and the visible
output gets truncated or comes back empty.

## B. Google ADK via `contrib/adk`

Google ADK resolves its native spans from the global OpenTelemetry provider,
which Neatlogs intentionally does not own. Use the explicit private-provider
integration instead: instrument the LLM-agent config, then drive each turn
through `nladk.Run`.

```go
import (
    nladk "github.com/neatlogs/neatlogs-go/contrib/adk"
    "google.golang.org/adk/agent"
    "google.golang.org/adk/agent/llmagent"
)

config := nladk.InstrumentConfig(llmagent.Config{
    Name:  "support_agent",
    Model: model,
    Tools: tools,
})
adkAgent, err := llmagent.New(config)
if err != nil {
    log.Fatal(err)
}

// Build the runner with adkAgent, then replace runner.Run with nladk.Run.
for event, err := range nladk.Run(
    ctx, runner, userID, sessionID, message, agent.RunConfig{},
) {
    // Handle the same ADK event stream as before.
}
```

`InstrumentConfig` wraps the model and installs tool callbacks while preserving
existing callbacks. `Run` creates the `workflow` root, applies session/end-user
identity, records root input/output, and carries the private Neatlogs context to
the model and tool spans. Use both. Do not surround the model with another
`StartLLMSpan`, and do not also call `WrapModel` when `InstrumentConfig` already
did so.

For A2A agents, use `nladk.A2AHTTPClient()` on the caller and
`nladk.A2AHandler(handler)` on the receiver for W3C context propagation. Add
`nladk.A2ABeforeRequest` and `nladk.A2AAfterRequest` to the ADK request
callbacks when client-side request/response I/O is required. These helpers
create semantic agent spans, not transport HTTP spans.

## C. Direct provider calls via `StartLLMSpan`

For OpenAI / Anthropic / any provider `WrapGenAI` doesn't cover, open an LLM span
you fill in. It auto-roots under a `workflow` span when there's no active parent.

```go
ctx, llm := neatlogs.StartLLMSpan(ctx, neatlogs.LLMCallOptions{
    Provider: "openai",              // neatlogs provider id
    Model:    "gpt-5.5",
    Messages: []neatlogs.LLMMessage{
        {Role: "system", Content: "You are concise."},
        {Role: "user", Content: "Explain goroutines in one sentence."},
    },
    // MaxTokens / Temperature / TopP / Streaming are optional.
})
defer llm.End()

// ... make the real provider call ...
// On failure: llm.SetError(err), then return.
llm.SetOutputMessage("assistant", out)
llm.SetUsage(promptTok, completionTok, totalTok)
llm.SetFinishReason("stop")
// llm.SetModel / llm.SetProvider allow a post-call override (alias / fallback).
```

Span name defaults to `"{provider}.chat"`; override with `LLMCallOptions.Name`.

## Verify

- Gemini: calls go through `gc` (the wrapped client), not the raw `client`, and
  `WrapGenAI` is imported from `contrib/genai` (aliased `nlgenai`).
- Gemini: there is no `Trace`, `StartSpan(..., "llm")`, or `StartLLMSpan`
  bracketing a call through `gc`; `WrapGenAI` produces the one canonical LLM
  span.
- Direct providers: every model call is bracketed by `StartLLMSpan` … `llm.End()`
  with output + usage set (or `SetError` on failure), but only when no supported
  wrapper owns that call.
- Google ADK: the `llmagent.Config` passes through `InstrumentConfig`, the turn
  runs through `nladk.Run`, and exactly one workflow root is emitted with the
  expected LLM/tool children plus root and model I/O. A2A calls add semantic
  agent spans. No global-provider dependency or HTTP span is introduced.
