# Archetypes 3 & 4: Tool-Calling ReAct & HITL Approval (`neatlogs-cli@0.3.0`)

Operational verification guide for **Archetype 3 (Tool-Calling ReAct Agent)** and **Archetype 4 (Human-in-the-Loop Approval Agent)**.

## 1. Expected Span Hierarchy

### Archetype 3 — Tool-Calling ReAct Agent
```text
WORKFLOW  "Order refund #9012 · Turn 1"        (session_id=conv_3a1f, workflow="Support Agent")
  └── AGENT  "refund_agent"
        ├── LLM   "claude-sonnet-4"            (assistant response contains tool_calls[id=call_1])
        ├── TOOL  "lookup_order"               (separate linked TOOL span with matching call_1)
        ├── LLM   "claude-sonnet-4"            (assistant response contains tool_calls[id=call_2])
        ├── TOOL  "issue_refund"               (separate linked TOOL span with matching call_2)
        └── LLM   "claude-sonnet-4"            (final grounded assistant reply)
```

### Archetype 4 — Human-in-the-Loop (HITL) Approval Agent
Long pauses for human sign-off split into **two correlated traces in one session** rather than holding one span open for hours:
```text
Trace 1 (proposal):  WORKFLOW "Wire transfer #410 · Proposal"  -> AGENT -> LLM -> TOOL "request_approval"
Trace 2 (resume):    WORKFLOW "Wire transfer #410 · Execution" -> AGENT -> TOOL "execute_wire" -> LLM "confirm_receipt"
```
Both traces carry the same immutable `neatlogs.session.id` and `neatlogs.workflow.name`, with approval outcome recorded as safe metadata (never raw secrets or credentials).

## 2. 6-Level Semantic Naming & Tool-Call Policy

- **Separate linked `TOOL` spans:** assistant tool requests live inside the `LLM` span's assistant message; actual tool execution is a **separate `TOOL` span** sharing the exact `call.id` and parented under the `AGENT`/`WORKFLOW`. Never merge tool execution into the `LLM` span by name/timing.
- **Unlinked tool executions:** standalone tools without a preceding LLM request remain valid unlinked `TOOL` spans.
- **HITL phase clarity:** distinguish proposal vs. approval-resume traces via root `span.name` (`"<Safe Title> · Proposal"` vs. `"<Safe Title> · Execution"`), keeping `workflow_name` constant and `session_id` identical.
- **Privacy:** redact sensitive tool parameters (tokens, card numbers, PII) before span capture; keep `neatlogs.session.name` (`<= 255` scalars) derived from safe ticket/case metadata.

## 3. `neatlogs-cli@0.3.0` Inspection Commands

```bash
BASE=(neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT")

# 1. Verify full ReAct waterfall, invoked_tools list, and loop anomalies
"${BASE[@]}" traces context '<trace-id>' --wait --json

# 2. Filter only TOOL spans or ERROR spans across a complex loop (paginate fully)
"${BASE[@]}" traces spans list '<trace-id>' --type TOOL --limit 50 --json
"${BASE[@]}" traces spans list '<trace-id>' --status ERROR --limit 50 --json

# 3. Verify HITL multi-trace continuity under one sessionId
"${BASE[@]}" sessions get '<session-id>' --limit 20 --json

# 4. Measure per-tool failure rates, retries, and token waste fleet-wide
"${BASE[@]}" analytics tools --from '<rfc3339-start>' --to '<rfc3339-end>' \
  --workflow 'Support Agent' --json
"${BASE[@]}" analytics waste --from '<rfc3339-start>' --to '<rfc3339-end>' \
  --workflow 'Support Agent' --json
```

## 4. Failure Signatures & Remediation Signals

| Symptom in `0.3.0` output | Root cause | Fix |
| --- | --- | --- |
| `invoked_tools` empty while `llmCallsCount > 1` | Tool execution not wrapped as `TOOL` span or emitted as raw `HTTP` | Add `TOOL` span (or framework handler) preserving `tool.call.id` |
| Repeated identical `TOOL` calls in `traces context` (`anomalies` or high `analytics waste`) | Unbounded ReAct retry loop without max-iteration / circuit breaker | Add step limit, error-aware tool response, and detection rule |
| HITL trace shows `duration_ms` of hours/days or `finalization_status: "dlq"` | Root span held open across async human approval pause | End proposal trace on pause; start linked resume trace under same `session_id` |
| `TOOL` span status `OK` despite tool returning an error payload | Exception swallowed without setting span error status | Record error status/message on the `TOOL` span on non-zero/error outcome |
| `traces spans list` shows `hasMore: true` | Partial page read on deep tool loop | Follow `--cursor` or pass `--all --max-items 500` before claiming full tree check |
