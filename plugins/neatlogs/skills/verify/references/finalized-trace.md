# How NeatLogs turns received spans into the finalized trace

Use this to sort each difference between what the app sent and what NeatLogs shows into one of three buckets:

- **Expected:** processing does this by design. Nothing to fix.
- **Gap:** the instrumentation didn't send what the trace needs. Fix the capture point once the code on that path confirms it.
- **Processing issue:** correct data was received and then lost or changed. Report it with the evidence. Leave the app's code alone.

A difference alone does not say which of the last two it is. Until separate evidence from the same run does, report it as undetermined and change nothing.

## 1. How received attributes map onto a span

**Kind**
- Comes from `neatlogs.span.kind`, then `openinference.span.kind`. An unrecognised value or no kind becomes CHAIN.
- A child span that is an outgoing HTTP call (OTel kind CLIENT with `http.method` or `http.request.method`, or with `http.url` or `url.full`) becomes HTTP.
- Vector database operations become RETRIEVER (reads) or VECTOR_STORE (writes).
- On OTLP, when no kind is set, `gen_ai.operation.name` decides it:
  - chat and completions → LLM
  - embeddings → EMBEDDING
  - rerank → RERANKER
  - execute_tool → TOOL
  - agent operations → AGENT
  - workflow → WORKFLOW
  - retrieval → RETRIEVER
  - memory operations → MEMORY

  Failing that, a model attribute makes the span LLM.
- With Vercel AI SDK telemetry, `ai.generateText`, `ai.streamText` and their object variants are WORKFLOW. Their `doGenerate` and `doStream` children are LLM.

**Model, provider and tokens**
- Model and provider come from `neatlogs.llm.model_name` and `neatlogs.llm.provider`. On OTLP they come from `gen_ai.response.model` or `gen_ai.request.model`, and `gen_ai.provider.name` or `gen_ai.system`. With Vercel telemetry, from `ai.response.model` or `ai.model.id`.
- Tokens come from `neatlogs.llm.token_count.*`, or the matching `gen_ai.usage.*` or `ai.usage.*` fields.
- The total shown is prompt + completion. The total the app reports is not used.
- A token count that isn't a whole, non-negative number of sane size can make NeatLogs reject every span delivered in the same batch. Spans missing for that reason are a gap.

**Input and output**
- Input is the first value present among `neatlogs.input.value`, `neatlogs.<kind>.input`, `neatlogs.llm.input`, `neatlogs.chain.input` and `input.value`.
- Output follows the same order on the output side. `neatlogs.trace.output` comes first.
- An LLM span with no input is rebuilt from its input messages.

**Name, status and metadata**
- A missing span name is replaced from the kind: the model for an LLM, the method and path for an HTTP chain, the workflow name for a WORKFLOW.
- Status is ERROR when the span says so or carries `error.type` or `error.message`.
- Free-form metadata appears only when sent as a JSON object in `neatlogs.metadata`. Other unknown attributes are kept with the raw span but not shown.

**Direct HTTP (`POST /v1/trace`)**
- The server creates the trace, span and parent IDs. The trace `name` becomes the workflow name.
- When `kind` is missing, it is inferred in this order: `tool_name` → TOOL, `passed` or `score` → GUARDRAIL, `model` or `tokens` → LLM, `query` or `documents` → RETRIEVER, the root → WORKFLOW, a node with children → CHAIN, a leaf → TOOL.
- If the root resolves to a kind that can't be a root, it is wrapped in a WORKFLOW named after the trace. Session and end-user fields move to that wrapper.
- Only allowlisted `neatlogs.*` keys in `attributes` are kept. Others are dropped without an error.

**OTLP over gRPC vs over HTTP (`/v1/traces`)**
- Over gRPC, a root with empty I/O borrows its first direct child's input and last direct child's output, and the workflow name falls back to `service.name`.
- Over HTTP, the root keeps empty I/O and the workflow is `default` unless the app names it.
- Both outcomes are expected for that transport.

## 2. What stays, what goes, and where children move

- **Always kept:** WORKFLOW, CHAIN, AGENT, TASK, LLM, TOOL, MCP_TOOL, RETRIEVER, EMBEDDING, VECTOR_STORE, RERANKER, MEMORY, GUARDRAIL, EVALUATOR, LOG. A missing span of one of these kinds is never expected processing.
- **Repeated deliveries** of the same span ID show once.
- **Removed on receipt:**
  - NeatLogs' own completion-signal spans
  - HTTP calls to NeatLogs' ingest endpoints and to PostHog
  - an LLM span wrapping an EMBEDDING or RERANKER child (the child moves up)
- **Hidden:**
  - HTTP spans with no error. An HTTP span stays when it has error status, a response code of 400 or higher, or an error type or message.
  - Spans of an unrecognised kind with no input, no output, no error and no children
- **`neatlogs.internal=true` does not hide a span.**
- **Children move up** to the nearest kept ancestor when their parent is hidden. A child under a wrapper named `X.task`, `X.tool` or `X.workflow` moves to the span named `X`. Leftover top-level spans are placed under one root.
- **Double instrumentation is not merged.** Two integrations capturing the same call show two spans and are priced twice. That is a gap: keep one capture owner.
- **Missing root:** if no root arrives a few minutes after the last span, NeatLogs adds a WORKFLOW root, named after the workflow or "Recovered trace", and replaces it if the real root arrives later. A recovered root is a gap in the app's lifecycle or export.

## 3. Root, workflow name and trace-level input/output

- **Root:** the top-level span that ranks first. Root kinds are WORKFLOW, CHAIN, AGENT, MCP_TOOL and LLM; ties go to the earliest start. A lone RETRIEVER or TOOL at the top usually leaves the trace without a proper root, which is a gap.
- **Workflow name:** the SDK's `neatlogs.workflow_name`, which `init()` or the active client sets on every span, wins; a span's `neatlogs.workflow.name` counts only when no `neatlogs.workflow_name` is present. `default` is ignored. Without one, it's the transport default: the trace name on `/v1/trace`, `service.name` on gRPC, `default` on OTLP HTTP.
- **Traces list Input and Output cells, and the root drawer:**
  - Each side is chosen separately. The root's own value wins.
  - When the root's value is empty, the first value among these wins: a direct WORKFLOW child, the earliest direct AGENT child, the earliest direct CHAIN child, or the single direct LLM child.
  - Output also comes from the *earliest* qualifying child.
  - If the list cell shows something different from what the root should carry, set the root's own input or output instead of relying on a child.
- **LLM drawer:**
  - Input shows the system instruction and the last user message, or the compiled prompt template when one is set.
  - Output shows the assistant text, or `Tool calls: …` when the response only calls tools.

## 4. Session and end user

- **Session:** `neatlogs.session.id` on the span, then on the resource. On OTLP, `gen_ai.conversation.id` also counts. A span-level OpenInference `session.id` is not read; only the resource-level one is.
- **No session sent:** the session ID equals the trace ID. That is correct for a one-time workflow. For a multi-turn app it is a gap.
- **End user:** `neatlogs.end_user.id` and `neatlogs.end_user.metadata`. The root's values win. The operator (`neatlogs.user.id`) is a separate field.

## 5. Cost

- Only LLM, EMBEDDING and RERANKER spans have a cost. A run with none of them correctly costs 0.
- The Vercel AI SDK wrapper spans (`ai.generateText`, `ai.streamText`, the object variants, `ai.embed`, `ai.embedMany`, `ai.rerank`) carry no cost of their own, so the call isn't counted twice.
- Use the pricing outcome `inspect-setup` returns:
  - **priced:** there is a cost.
  - **unpriced `missing_model`:** tokens but no model. Gap.
  - **unpriced `unknown_model`:** NeatLogs doesn't price that model yet. Report it; no app change.
  - **missing usage:** no tokens, so the cost shows 0. Gap.
- The trace total includes billable spans that aren't shown in the tree.
- Pricing rules live in NeatLogs. Don't recompute costs.

## 6. Processing state

- A trace is **pending** until NeatLogs sees it complete, then **finalized**. Completion comes when the SDK root span ends, with any OTLP batch containing a top-level span, or immediately for `/v1/trace`.
- A span arriving shortly after completion sends the trace back to pending and re-finalizes it. Read every page at one revision, and restart if the revision changes.
- A trace with only HTTP or LOG spans and no root is **dropped**: a gap.
- A trace that fails processing after retries is reported as a processing failure: report it with the trace ID.
