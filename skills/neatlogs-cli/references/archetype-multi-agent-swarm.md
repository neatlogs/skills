# Archetypes 5 & 6: Supervisor Multi-Agent & Peer Swarm (`neatlogs-cli@0.3.0`)

Operational verification guide for **Archetype 5 (Supervisor / Router Multi-Agent)** and **Archetype 6 (Peer Swarm / Debate Graph)**.

## 1. Expected Span Hierarchy

### Archetype 5 — Supervisor / Router Multi-Agent
```text
WORKFLOW  "Q2 forecast review · Run 1"         (session_id=conv_51d0, workflow="Finance Research")
  ├── AGENT  "supervisor_router"               (neatlogs.agent.name="supervisor_router")
  │     └── LLM  "route_decision"
  ├── AGENT  "sql_analyst"                     (delegated specialist; same trace_id)
  │     ├── LLM  "generate_sql"
  │     └── TOOL "run_warehouse_query"
  ├── AGENT  "risk_reviewer"                   (parallel or sequential specialist)
  │     └── LLM  "audit_assumptions"
  └── AGENT  "synthesizer"
        └── LLM  "final_report"
```

### Archetype 6 — Peer Swarm / Debate Graph
```text
WORKFLOW  "Architecture debate #72 · Round 1"  (session_id=conv_62e1, workflow="Design Debate")
  ├── CHAIN  "round_1_proposals"
  │     ├── AGENT  "proposer_security"   -> LLM
  │     └── AGENT  "proposer_latency"    -> LLM
  ├── CHAIN  "round_2_critique"
  │     ├── AGENT  "critic_security"     -> LLM
  │     └── AGENT  "critic_latency"      -> LLM
  └── AGENT  "judge_consensus"           -> LLM
```
Across processes (HTTP, gRPC, A2A), propagate W3C `traceparent`/`tracestate` via Neatlogs' private propagation helpers so remote specialist spans stitch into the same `trace_id`.

## 2. 6-Level Semantic Naming & Cross-Boundary Rules

- **One `WORKFLOW` root per turn/run:** specialist agents are `AGENT` (or stage `CHAIN`) spans beneath the single `WORKFLOW` root—never nested `WORKFLOW` roots for every handoff.
- **Named specialist roles:** set stable role labels (`"supervisor_router"`, `"sql_analyst"`, `"critic_security"`) so waterfall views distinguish who did what.
- **Cross-service context & child session reset:** when a remote specialist joins the caller's trace, propagate W3C `traceparent` and re-bind identity on the callee. If a spawned background worker intentionally starts a **new** `session_id`, explicitly set or clear its `neatlogs.session.name` so it never inherits the parent's title.
- **Workflow bucket vs. agent names:** keep `neatlogs.workflow.name` at the product feature level (`2–25`/project), never one workflow per specialist agent.

## 3. `neatlogs-cli@0.3.0` Inspection Commands

```bash
BASE=(neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT")

# 1. Inspect multi-agent waterfall, total cost, and span anomalies
"${BASE[@]}" traces context '<trace-id>' --wait --json

# 2. Inspect AGENT hierarchy (paginate fully on large swarms)
"${BASE[@]}" traces spans list '<trace-id>' --type AGENT --limit 50 --json
"${BASE[@]}" traces spans list '<trace-id>' --all --max-items 500 --json

# 3. Verify emitted parent topology if orphan sub-agents are suspected (requires raw-spans authz)
"${BASE[@]}" traces raw-spans '<trace-id>' --limit 50 --json

# 4. Check workflow cardinality & multi-agent cost/waste
"${BASE[@]}" analytics facets --from '<rfc3339-start>' --to '<rfc3339-end>' \
  --field workflowName --json
"${BASE[@]}" analytics cost --from '<rfc3339-start>' --to '<rfc3339-end>' \
  --workflow 'Finance Research' --json
```

## 4. Failure Signatures & Remediation Signals

| Symptom in `0.3.0` output | Root cause | Fix |
| --- | --- | --- |
| Specialist calls appear as separate top-level traces in `traces list` | Missing W3C `traceparent` propagation or async context lost across threads/tasks | Propagate context across async tasks/RPC via Neatlogs context helpers |
| Flat list of `LLM` spans directly under `WORKFLOW` with no `AGENT` grouping | Anonymous sub-agent functions or framework handler attached too deep | Wrap each specialist role in an `AGENT` span (`neatlogs.agent.name`) |
| `traces raw-spans` shows multiple parentless roots folded together by finalizer | Sub-agent opened a fresh root trace instead of parenting to caller | Attach specialist under caller's active span context; keep one `WORKFLOW` root |
| Debate/swarm hits token ceiling with alternating agents | Missing round cap or termination condition | Add round limit (`CHAIN` per round), track `analytics waste`, add detection rule |
| Child workflow with new `sessionId` displays parent's topic | Inherited `neatlogs.session.name` across boundary | Reset or explicitly compute `neatlogs.session.name` whenever `session_id` changes |
