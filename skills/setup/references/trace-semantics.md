# Names, identity and meaningful trace content

Read this for setup and verification. Use the selected language/framework skill for API signatures and canonical attribute names; do not hand-build the SDK's normalized envelope.

## Names that lead back to code

Give each application-owned operation a stable name describing what it actually does. Prefer the existing domain/function vocabulary in a readable form: `Classify comment`, `Retrieve product context`, `Evaluate reply quality`, `Send Instagram reply`. These are examples, not names to copy into another application.

Keep a small in-context mapping from expected operation → actual function/module → capture owner. Preserve SDK-captured code file/function/line information; add source metadata only through a supported API. Never fabricate locations or claim an external service's internals are visible.

- Root title and workflow group must both identify the selected feature. Naming the root alone may not change the Workflow column; use the documented per-workflow mechanism and verify both.
- Name a decision `Check reply eligibility`, not `Generate reply`, when it only evaluates conditions. A decision need not contain an LLM.
- Keep the real tool identity/model in their semantic fields. Preserve meaningful framework node names. Prefer documented run-name/display options; do not change callable/tool API identities or add wrapper spans just to rename an automatic span.
- If the integration displays an LLM as its model name, its parent operation and captured code location must explain the code path. Missing source metadata is a diagnostic limitation, not permission to create duplicate LLM spans.
- Put user IDs, timestamps, query text, versions and retry attempts in supported metadata, not dynamically generated names. Repeated operations retain their stable names and distinct span identities.
- Assign kind from executed behavior. Supporting dispatch is not a new WORKFLOW because its class is called WorkflowExecutor; an LLM context filter is not automatically a dedicated RERANKER.

## Identity and session boundaries

| Application behavior | Identity to record |
| --- | --- |
| One-time request/job | One trace. Effective session ID equals that trace ID. Prefer the supported automatic fallback by omitting an explicit session ID; never create an unrelated conversation ID. |
| Multi-turn conversation | Native conversation/ticket/thread ID shared across turns; a distinct trace per full turn. Several LLM/tool calls within one turn remain descendants, not separate turns. |
| Existing end-user identity | Reuse the application's customer/user ID unchanged, including string representation of numeric IDs. Do not replace it with the operator, tenant, account, request or conversation ID. |
| No existing user ID | If end-user tracking is relevant, reuse an existing anonymous ID or a supported stable pseudonymous ID through the application's existing identity/storage mechanism. Preserve it across that user's runs and label its scope. Do not generate a new user per trace or add an authentication/database subsystem. If no suitable mechanism exists, state the limitation and resolve that choice. Background jobs need no invented human user. |

Bind identity per request/turn at the actual root or the SDK's identify/context facility. Never bind it process-globally. Use existing SDK context propagation at real service/queue boundaries; normal nested calls inherit context. Later actions require the exact originating generation reference and an explicit lifecycle/link policy, never a lookup of the latest recommendation.

Record a relevant snapshot of available metadata: user name/handle, platform, plan or organization where applicable; session channel/entry point, ticket/thread and other context that explains this interaction. Keep actor/admin identity separate from the customer. Use `end_user_metadata`/`endUserMetadata` for user data and supported session custom fields for session context. Put per-turn trigger/message IDs in trace metadata. Do not copy entire ORM/request/config objects or credentials, disable redaction, or override capture opt-outs to populate the UI. Only use fields supported by the chosen transport; unavailable session metadata is a capability gap, not a reason to invent SDK options.

## Content and coverage

The root describes the meaningful request and final application outcome, including no-action or error outcomes. Child LLM spans retain the actual prompts/responses. Metadata carries IDs/context; the workflow input should not become an internal graph-state dump. Select safe existing value projections without changing the values the application passes or returns.

Use applicable kinds from existing references: WORKFLOW, AGENT, CHAIN, TASK, LLM, TOOL, MCP_TOOL, RETRIEVER, VECTOR_STORE, RERANKER, EMBEDDING, GUARDRAIL, EVALUATOR, MEMORY, LOG, and ingested HTTP compatibility spans. Support does not mean adding every kind or unwanted capture. Follow the application's selected visibility/capture scope; do not assume the backend drops a kind automatically.

## Finalized tree

Compare normalized and finalized spans by ID for the exact trace. The finalizer can deduplicate repeated deliveries, filter non-actionable HTTP spans, suppress spans explicitly marked by their source, and omit unsupported leaf spans with empty I/O, no error, and no children. An HTTP span is actionable when it records an error status, a response code of 400 or higher, or an error type or message. Finalization can also attach surviving children to a retained parent when it omits an intermediate span.

Use the backend's decision for that span and revision when available. Otherwise, use the rules above only where the relevant fields and span relationships are known. Check coverage against the application's exercised path and the span's own evidence. A span kind alone cannot establish why it is absent. If the raw read cannot be tied to the finalized revision, report the observed difference and the missing evidence.
