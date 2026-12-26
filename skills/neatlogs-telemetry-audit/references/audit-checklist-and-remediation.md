# Telemetry Audit Checklist & Remediation Playbook

Use this checklist to score every static (`doc_verified`) and live (`live_verified`) telemetry invariant with zero guesswork.

## 1. Eight High-Signal Defect Signatures

| # | Defect | Static source signal (`file:line`) | Live `neatlogs-cli@0.4.0` signal | Remediation |
| --- | --- | --- | --- | --- |
| 1 | **Raw prompt in session or trace title** | `user_message` / `req.prompt` interpolated into `neatlogs.session.name` or root `span.name` | `sessions list`/`get` shows user questions or PII in `sessionName` or `traceName` | Derive title (`<= 255` scalars) from safe ticket/doc/repo metadata or omit `neatlogs.session.name` until safe metadata exists |
| 2 | **`root == workflow` or `"turn"`/`"chat"` collapse** | Root `trace(WORKFLOW_NAME)` or fixed `trace("turn")` / `trace("chat_turn")` inside a loop | `sessions get` shows every turn has identical `traceName` or matches `workflowName` | Format root `span.name` per turn/run (`"<Safe Title> · Turn <N>"`); keep `init()` / per-feature `Client` `workflow_name` as the stable feature bucket (span `neatlogs.workflow.name` is direct HTTP/OTLP ingest only) |
| 3 | **Missing or rotating `session_id`** | `uuid4()` per turn or no `identify(session_id=...)` | `sessions list` shows `traceCount: 1` for multi-turn chats | Bind one immutable opaque `session_id` per conversation/job across every turn |
| 4 | **Child-session title inheritance (`A8`)** | Callee starts a new `session_id` without resetting `neatlogs.session.name` | `sessions get` shows cross-service child session repeating parent `sessionName` (or static emission audit) | Explicitly set child's safe `neatlogs.session.name` or clear it whenever `session_id` changes |
| 5 | **Workflow cardinality explosion / noise** | Blanket HTTP middleware opens `WORKFLOW`, or request/user IDs set in `workflow_name` | `analytics facets --field workflowName` returns `> 25` names or `/health` traces | Restrict roots to confirmed AI entry points; enforce `2–25` stable workflow names per project |
| 6 | **Duplicate or `HTTP` AI spans** | Both `wrap(client)` / framework handler AND manual `trace(kind="LLM")` on same call | `traces context` / `traces diagnostics` shows twin `LLM` spans or `HTTP` spans instead of `LLM`/`RETRIEVER` | Assign one capture owner per operation; remove manual `LLM` wrapper when an SDK integration owns it |
| 7 | **Orphan spans / broken `A8` links** | Missing W3C `traceparent` injection across RPC/queue or async context drop | `traces raw-spans` shows multiple parentless roots or remote calls split into separate `traceId`s | Propagate `traceparent`/`tracestate` via Neatlogs helpers; keep streaming spans open until stream completion |
| 8 | **Missing model/tokens or PII/secret leaks** | Raw-HTTP `LLM` span omits `model_name`/`token_count.*`, or tool span logs raw headers/`.env` | `traces spans list` shows null model/tokens on manual spans; `traces payload` exposes secrets | Set canonical `neatlogs.llm.*` attributes on manual spans; add secret/PII redaction before span capture |

## 2. Step-by-Step Audit Execution

### Phase A — Static Source Checks
1. **Enumerate AI entry points** and map each to its workflow bucket (`2–25` total). Verify `/health`, `/healthz`, `/ready`, `/metrics`, static assets, and CRUD routes are excluded.
2. **Inspect every `init()`, `identify()`, `trace()`, `@span`, and `StartSpan` call** for:
   - immutable `session_id` vs. mutable PII-safe `neatlogs.session.name` (`<= 255` Unicode scalars, root-only),
   - distinct per-turn/per-run root `span.name`,
   - single capture owner per LLM, tool, retriever, reranker, and embedding call,
   - canonical `neatlogs.retriever.*` namespace (zero legacy `neatlogs.retrieval.*`),
   - clean `flush()` / `shutdown()` hook on process exit or `SIGTERM`.
3. **Inspect streaming & async boundaries** for accumulator output capture, early close before final yield (preventing wrong child nesting), and W3C `traceparent` propagation across services.

### Phase B — Live `0.4.0` Readback Checks
Run with explicit `--host`, `--project`, and `--credential-source profile|token`:
```bash
neatlogs --host "$NEATLOGS_CLI_HOST" ping
BASE=(neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT")

"${BASE[@]}" analytics facets --from '<start>' --to '<end>' --field workflowName --limit 50 --json
"${BASE[@]}" sessions list --limit 20 --json
"${BASE[@]}" sessions get '<session-id>' --limit 20 --json
"${BASE[@]}" traces context '<trace-id>' --wait --json
"${BASE[@]}" traces diagnostics '<trace-id>' --json
"${BASE[@]}" traces spans list '<trace-id>' --all --max-items 500 --json
```
- If `traces context` exits `6` (`TRACE_PROCESSING`), retry boundedly; if still pending, report `blocked`.
- If `finalization_status` is `"dlq"`, flag immediately as P0 ingestion/contract failure.
- If `partial_span_page` is `true`, paginate with `traces spans list --all --max-items <N>` before asserting span counts or zero duplicates.
- To verify emitted root topology (not repaired by finalization), run separately authorized `traces raw-spans <trace-id>`; if unauthorized, record emitted topology as `not run` / unverified.

## 3. Audit Report Format

Deliver one concise table with columns: `Check`, `Layer (static/live)`, `Status (passed/failed/blocked/not run)`, `Evidence (file:line or trace_id/session_id)`, and `Smallest Safe Fix`. Never claim live verification passed if CLI readback was blocked or truncated.
