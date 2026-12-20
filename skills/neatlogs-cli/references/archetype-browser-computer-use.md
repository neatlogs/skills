# Archetype 11: Browser & Computer-Use Action Loop (`neatlogs-cli@0.3.0`)

Operational verification guide for **Archetype 11 (Browser Automation & Computer-Use Action Loop)**—agents that observe DOM/screenshots, decide UI actions (click, type, navigate, scroll), and iterate until goal completion or step limit.

## 1. Expected Span Hierarchy

Each user task or goal execution is one `WORKFLOW` trace; multi-task browser sessions share an immutable `session_id`:
```text
WORKFLOW  "Invoice portal export · Run 1"      (session_id=job_b92, workflow="Browser Operator")
  └── AGENT  "computer_use_loop"               (neatlogs.agent.name="computer_use_loop")
        ├── CHAIN  "step_1_observe_and_act"
        │     ├── TOOL  "capture_dom_snapshot" (page URL path only—no query secrets; viewport size)
        │     ├── LLM   "claude-sonnet-4"      (vision/DOM observation -> action tool_call)
        │     └── TOOL  "browser_click"        (selector/role target, action result, duration)
        ├── CHAIN  "step_2_observe_and_act"
        │     ├── TOOL  "capture_screenshot"   (bounded media ref; masked credential fields)
        │     ├── LLM   "claude-sonnet-4"
        │     └── TOOL  "browser_type"         (redacted secret/password fields!)
        └── GUARDRAIL "post_action_verify"     (confirms expected terminal page state)
```

## 2. 6-Level Semantic Naming & Browser Safety Rules

- **Workflow (`neatlogs.workflow.name`):** stable agent capability (`"Browser Operator"`, `"QA Runner"`), `2–25` per project—never per-URL or per-domain workflow names.
- **Session (`neatlogs.session.id` + `neatlogs.session.name`):** immutable task/browser-session ID; PII-safe root-only `neatlogs.session.name` (`<= 255` scalars, e.g. `"Invoice portal export"`—never raw credentials, auth cookies, or user prompts).
- **Trace Title (root `span.name`):** distinct per run/attempt (`"Invoice portal export · Run 1"`), never `"step"`, `"turn"`, or verbatim `workflow_name`.
- **Credential & screenshot hygiene:** mask password inputs, OTP codes, session cookies, and URL query tokens before recording `browser_type` / `capture_screenshot` span inputs or outputs.
- **Action-loop bounds:** wrap each observe-decide-act iteration in a named `CHAIN` (`step_1`, `step_2`, ...) or keep linked `LLM` -> `TOOL` pairs clean so stalls and retries stand out immediately.

## 3. `neatlogs-cli@0.3.0` Inspection Commands

```bash
BASE=(neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT")

# 1. Inspect the action-loop waterfall, invoked_tools, media items & anomalies
"${BASE[@]}" traces context '<trace-id>' --wait --json

# 2. Paginate ALL spans on long action loops (do not stop at the default page!)
"${BASE[@]}" traces spans list '<trace-id>' --all --max-items 500 --json

# 3. Isolate failing UI actions (timeouts, missing selectors, blocked navigations)
"${BASE[@]}" traces spans list '<trace-id>' --type TOOL --status ERROR --limit 50 --json

# 4. Measure action failure rates and retry waste across runs
"${BASE[@]}" analytics tools --from '<rfc3339-start>' --to '<rfc3339-end>' \
  --workflow 'Browser Operator' --json
"${BASE[@]}" analytics waste --from '<rfc3339-start>' --to '<rfc3339-end>' \
  --workflow 'Browser Operator' --json
```

## 4. Failure Signatures & Remediation Signals

| Symptom in `0.3.0` output | Root cause | Fix |
| --- | --- | --- |
| 15+ consecutive identical `browser_click` / `capture_screenshot` spans (`analytics waste` spike) | Stuck click loop on unclickable element or CAPTCHA/bot gate | Add loop detector / max-step cap and escalate cleanly on gated pages |
| `partial_span_page: true` in `traces context` | Long action loop exceeded default context span page | Fetch full tree via `traces spans list --all --max-items 500` before judging |
| `finalization_status: "dlq"` or huge latency between spans | Uncompressed full-page screenshots or massive raw DOM dumps embedded per step | Capture compact accessibility/DOM snapshots and bounded media references |
| `TOOL` spans show `status: OK` when page navigation failed or timed out | Browser driver returned error string without marking span error | Set span error status and concise error code on driver timeout/assertion failure |
| Sensitive form values visible in `browser_type` tool inputs | Missing field redaction for password/token inputs | Mask sensitive selectors/inputs before span attribute capture |
