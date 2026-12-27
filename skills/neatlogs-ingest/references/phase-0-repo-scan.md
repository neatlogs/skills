# Phase 0 — Read-Only Repository Scan

Complete this read-only scan **before** installing packages, editing code, or adding wrappers. Do not mutate files, lockfiles, or `.env` during Phase 0.

## 1. Entry-Point & AI Call-Site Census (`file:line`)

Record every relevant site with its exact `file:line`:

| Category | Sites to list (`file:line`) |
| --- | --- |
| **Triggers** | HTTP/API routes, GraphQL resolvers, SSE/WebSocket handlers, queue consumers, cron/worker jobs, CLI entry points |
| **LLM calls** | Provider clients (`OpenAI`, `Anthropic`, `genai`, `Bedrock`, `LiteLLM`, Vercel AI SDK, raw HTTP `fetch`/`httpx`) |
| **Frameworks** | LangChain/LangGraph, CrewAI, Google ADK, OpenAI Agents, Pydantic AI, Agno, Mastra, DSPy, Strands, Pi |
| **Tools / RAG** | Tool functions, MCP clients/servers, retrievers, rerankers, vector stores, embeddings |
| **Lifecycle** | Startup/shutdown hooks (`init()`, `flush()`, `shutdown()`), `.env` loading, outbound HTTP/RPC/A2A calls |

## 2. Agent Archetypes (`A1–A8`)

Classify each AI feature by primary archetype:

- **`A1` Single-turn LLM:** Stateless prompt -> model call -> response (summarizer, classifier, extractor).
- **`A2` Multi-turn chat:** Conversational assistant reusing one immutable `session_id` across turns.
- **`A3` Tool-calling agent:** Single agent running iterative model + tool loops per turn.
- **`A4` Multi-agent graph:** Planner/supervisor delegating to named specialist sub-agents (`AGENT`/`CHAIN`).
- **`A5` RAG pipeline:** Query rewrite -> `RETRIEVER` / `VECTOR_STORE` -> optional `RERANKER` -> grounded `LLM`.
- **`A6` Background worker / batch:** Queue consumer or cron job with explicit root span and shutdown flush.
- **`A7` Streaming / SSE / WebSocket:** Incremental token/event stream keeping the root span open until stream end or cancel.
- **`A8` Cross-service distributed agent:** Request spans processes via HTTP/gRPC/A2A with private W3C `traceparent`/`tracestate`.

## 3. Single Capture Owner Rule

Assign **one capture owner** per operation so duplicate spans cannot occur:

1. A provider/framework wrapper, callback handler, hook, processor, or native OTel integration owns the `LLM`/`TOOL`/`RETRIEVER` spans it captures.
2. Manual orchestration spans (`WORKFLOW`, `AGENT`, `CHAIN`) wrap only your own entry points and business stages.
3. Manual leaf spans (`LLM`, `TOOL`, `RETRIEVER`, `RERANKER`) apply **only** when no supported capture owner covers that call (for example raw HTTP model calls).
4. Never emit `HTTP` spans as AI semantics or stack two capture owners on one call.

## 4. Explicit Exclusions

Exclude non-AI traffic so dashboards stay clean:

- Health/readiness/metrics endpoints (`/health`, `/healthz`, `/ready`, `/readyz`, `/livez`, `/metrics`)
- Static assets, CORS preflight (`OPTIONS`), auth refresh pings, and pure non-AI CRUD routes
- Never open `WORKFLOW` roots in blanket HTTP middleware; instrument confirmed AI entry points only.

## 5. Pre-Edit 6-Level Naming Blueprint

Write down your planned hierarchy using [the 6-level naming contract](naming-6-level-contract.md) before editing:

1. **Project:** target Neatlogs project and region (`US` default vs `EU`).
2. **Workflows (`2–25`/project):** exact low-cardinality `workflow_name` per feature bucket via `init()` or per-feature `Client` (span `neatlogs.workflow.name` applies to direct HTTP/OTLP ingest only and never overrides SDK `init()`/`Client`).
3. **Session ID & Title:** immutable `neatlogs.session.id` source and PII-safe `neatlogs.session.name` (`<= 255` scalars; never raw user prompts).
4. **Trace Title:** per-turn/per-run root `span.name` pattern (never verbatim `workflow_name` or `"turn"`).
5. **Agents & Leaves:** child span names, cross-service propagation sites, and single capture owner per leaf.

Proceed to `## Safety gate` only after this blueprint is complete. After instrumenting, verify readability with [the CLI readability gate](cli-readability-gate.md).
