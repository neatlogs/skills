# Supported Instrumentations (`neatlogs-ts`)

**There is no `instrumentations: [...]` path in the TypeScript SDK.** Each library gets an explicit helper you attach to the object yourself. This is the ONLY supported mechanism.

| Library | Helper | Import from |
|---|---|---|
| `openai` | `wrapOpenAI(client)` | `neatlogs` or `neatlogs/openai` |
| `@anthropic-ai/sdk` | `wrapAnthropic(client)` | `neatlogs` or `neatlogs/anthropic` |
| Azure OpenAI | `wrapAzureOpenAI(client)` | `neatlogs/azure-openai` |
| `@aws-sdk/client-bedrock-runtime` | `wrapBedrock(client)` | `neatlogs/bedrock` |
| `@google/genai` (Gemini / AI Studio, `provider=google`) | `wrapGoogleGenAI(client)`, `wrapGoogleGenAIChat(chat)` | `neatlogs/google-genai` |
| `@google/genai` in Vertex mode (`provider=vertex_ai`) | `wrapVertexAI(client)`, `wrapVertexAIChat(chat)` | `neatlogs/vertex-ai` |
| OpenRouter | `wrapOpenRouterAgent(client)`, `wrapCallModel(fn)` | `neatlogs/openrouter-agent` |
| Vercel AI SDK (`ai`) | `wrapAISDK(ai)` | `neatlogs/ai` |
| Mastra | `wrapMastra(entity)`, `wrapMastraRerank(fn)` | `neatlogs/mastra` |
| `@anthropic-ai/claude-agent-sdk` | `wrapClaudeAgentSDK(sdk)` | `neatlogs/claude-agent-sdk` |
| `@langchain/core` (covers LangGraph) | `langchainHandler()` → `config.callbacks` | `neatlogs` or `neatlogs/langchain` |
| OpenAI Agents SDK | `openaiAgentsProcessor()` → `addTraceProcessor()` | `neatlogs` |
| Strands / Pi agents | `strandsHooks(agent)` / `piAgentHooks(agent)` | `neatlogs` |
| OpenCode | `NeatlogsOpencodePlugin` | `neatlogs/opencode` |

The direct provider wrappers (`wrapOpenAI`, `wrapAnthropic`, `wrapAzureOpenAI`, `wrapBedrock`, `wrapGoogleGenAI`, `wrapVertexAI`, `wrapOpenRouterAgent`) keep a parentless `LLM` as the trace root. A standalone non-root provider or manual operation receives one automatic `WORKFLOW` parent. Framework helpers root themselves.

## Why the `instrumentations` key was removed

Global OpenInference/OTel-contrib instrumentors create and activate spans on process-global context, which a private Neatlogs provider cannot isolate in either direction. The TypeScript SDK therefore has no public `instrumentations` option or runtime registry. A compatibility guard rejects the removed property before initialization and points to explicit per-instance helpers:

```text
The "openai" auto-instrumentation uses the global OpenTelemetry context and cannot
guarantee isolation from other tracing SDKs (Datadog, etc.).

Use wrapOpenAI() from 'neatlogs/openai' for isolated tracing. Neatlogs does not
support shared global-context instrumentation.
```

No provider/framework key is accepted, including formerly advertised no-op keys. Python retains a limited fallback `instrumentations=[...]` path for uncovered providers; do not port that list into TypeScript.

> **HTTP auto-instrumentation** (fetch/undici) is always enabled by `init()` for trace context propagation — nothing to configure.
