# Archetypes 1 & 2: Conversational Chat & Hybrid RAG (`neatlogs-cli@0.3.0`)

Operational verification guide for **Archetype 1 (Multi-Turn Conversational Chat)** and **Archetype 2 (Hybrid RAG / Knowledge Retrieval)**.

## 1. Expected Span Hierarchy

### Archetype 1 — Multi-Turn Conversational Chat
```text
WORKFLOW  "Billing inquiry #4821 · Turn 2"     (session_id=conv_8f2a, workflow="Support Copilot")
  ├── GUARDRAIL  "input_safety_check"          (optional)
  └── LLM        "gpt-4o"                      (single capture owner; full message history + usage)
```
For simple wrapper-only chat without custom orchestration, a parentless `LLM` span is a valid root when bound via `identify(session_id=..., end_user_id=...)`.

### Archetype 2 — Hybrid RAG / Knowledge Retrieval
```text
WORKFLOW  "Policy lookup · Turn 1"             (session_id=conv_91b0, workflow="Knowledge Assistant")
  ├── LLM           "rewrite_query"            (optional query expansion)
  ├── EMBEDDING     "text-embedding-3-small"   (dense vector embedding)
  ├── RETRIEVER     "hybrid_search"            (neatlogs.retriever.documents.N.{content,id,score,metadata})
  ├── RERANKER      "cohere_rerank"            (optional cross-encoder rerank)
  └── LLM           "grounded_answer"          (prompt includes top-K context; single capture owner)
```

## 2. 6-Level Semantic Naming Rules

- **Workflow (`neatlogs.workflow.name`):** stable product feature (`"Support Copilot"`, `"Knowledge Assistant"`), `2–25` per project. Never put conversation IDs, corpus names per query, or HTTP routes here.
- **Session (`neatlogs.session.id` + `neatlogs.session.name`):** one immutable opaque `session_id` reused on every turn; optional root-only `neatlogs.session.name` (`<= 255` Unicode scalars) from safe ticket/workspace metadata—**never** raw user prompts.
- **Trace Title (root `span.name`):** distinct per turn (e.g., `"Billing inquiry #4821 · Turn 2"`), never `"turn"`, `"chat"`, `"chat_turn"`, or verbatim `workflowName`.
- **Retrieval namespace:** emit canonical `neatlogs.retriever.*` (or OTel `gen_ai.retrieval.*`), never legacy `neatlogs.retrieval.*`.

## 3. `neatlogs-cli@0.3.0` Inspection Commands

```bash
BASE=(neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT")

# 1. Confirm multi-turn grouping & low-cardinality workflowName
"${BASE[@]}" sessions list --workflow 'Knowledge Assistant' --limit 10 --json

# 2. Check all turns share one sessionId and distinct per-turn traceName
"${BASE[@]}" sessions get '<session-id>' --limit 20 --json

# 3. Inspect finalized waterfall, anomalies, span counts, latency & cost
"${BASE[@]}" traces context '<trace-id>' --wait --json

# 4. Paginate all spans to verify RETRIEVER -> RERANKER -> LLM parent edges
"${BASE[@]}" traces spans list '<trace-id>' --limit 50 --json

# 5. Track retrieval & answer latency / error rate over time
"${BASE[@]}" analytics time --from '<rfc3339-start>' --to '<rfc3339-end>' \
  --workflow 'Knowledge Assistant' --json
```

*(For unattended CI/agent runs, replace `--profile ... --credential-source profile` with `--credential-source token` using `NEATLOGS_TOKEN`.)*

## 4. Failure Signatures & Remediation Signals

| Symptom in `0.3.0` output | Root cause | Fix |
| --- | --- | --- |
| `sessions list` shows `traceCount: 1` for a 4-turn chat | New `session_id` generated per turn or omitted | Pass the same immutable `session_id` across every turn |
| `sessions get` shows identical `traceName` (`"turn"`, `"chat"`, or equal to `workflowName`) | Fixed or missing root title | Format distinct per-turn root `span.name` (`"<Safe Title> · Turn <N>"`) |
| Two sibling `LLM` spans with near-identical timestamps for one model call | Duplicate capture owners (wrapper + manual `LLM` span) | Keep one capture owner per LLM call; remove manual `LLM` wrapper |
| Missing `RETRIEVER` span or empty retrieved context | Vector search left uninstrumented or using `HTTP` span / legacy `neatlogs.retrieval.*` | Emit `RETRIEVER` span with `neatlogs.retriever.documents.N.*` |
| Streaming SSE chat shows zero output text or child spans nested under `LLM` | Stream span closed before accumulation or closed in `finally` after final yield | Accumulate chunks, set `neatlogs.llm.output` + tokens, close span before final yield |
| `finalization_status: "pending"` (exit `6`) or `"dlq"` | Async finalization still running or dead-lettered | Retry `--wait` boundedly for `pending`; investigate payload/contract error for `dlq` |
