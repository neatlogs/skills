# Archetypes 7 & 8: CLI Coding Harness & Cloud Sandbox / SWE (`neatlogs-cli@0.3.0`)

Operational verification guide for **Archetype 7 (CLI Coding Harness — Claude Code, Codex CLI, OpenCode)** and **Archetype 8 (Cloud Code Sandbox / Autonomous SWE Agent)**.

## 1. Expected Span Hierarchy

### Archetype 7 — CLI Coding Harness
Each main-thread user turn produces **one trace** grouped under one immutable harness `session_id`:
```text
WORKFLOW  "neatlogs-app (feat/auth) · 9f2a · Turn 3"  (workflow="Claude Code" | "Codex CLI" | "OpenCode")
  ├── LLM    "claude-opus-4-6"                        (tokens, cache_read, cache_write, reasoning summary)
  ├── TOOL   "Read" / "Edit" / "Bash" / "apply_patch" (redacted inputs/outputs, exit status)
  ├── AGENT  "subagent_research"                      (nested inside parent turn—never a sibling turn)
  │     ├── LLM   "claude-sonnet-4-6"
  │     └── TOOL  "Grep"
  └── LLM    "claude-opus-4-6"                        (final turn response)
```

### Archetype 8 — Cloud Code Sandbox / Autonomous SWE Agent
```text
WORKFLOW  "Fix issue #482 · Attempt 1"                (session_id=job_482, workflow="Cloud SWE Agent")
  ├── CHAIN  "workspace_bootstrap" -> TOOL "sandbox_clone"
  ├── AGENT  "swe_planner"         -> LLM  "plan_patch"
  ├── AGENT  "swe_implementer"     -> LLM / TOOL "edit_file" / TOOL "run_tests"
  └── CHAIN  "verification_gate"   -> TOOL "pytest_suite" -> LLM "summarize_diff"
```

## 2. 6-Level Semantic Naming & Privacy Rules

- **Workflow (`neatlogs.workflow_name`):** `"Claude Code"`, `"Codex CLI"`, `"OpenCode"`, or `"Cloud SWE Agent"`.
- **Privacy-safe `neatlogs.session.name` (`<= 255` scalars):** derive from explicit user custom title or `<repo> (<branch>) · <shortId>` (or ticket/job slug for SWE agents)—**never** raw user prompts, shell history, file secrets, or encrypted reasoning blobs. Stamp on the root `WORKFLOW` span only.
- **Per-turn root `span.name`:** `"<Session Title> · Turn <N>"` (or `"<Job Title> · Attempt <N>"`), never bare `"turn"` or raw prompt text.
- **Subagent nesting:** harness subagent hooks reuse the parent `session_id` and nest as `AGENT` spans inside the parent turn's trace, never creating spurious top-level conversation turns.
- **Secret redaction:** never capture `.env` values, auth headers, SSH keys, or raw credential files inside `Bash`/`Read` tool spans.

## 3. `neatlogs-cli@0.3.0` Inspection Commands

```bash
BASE=(neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT")

# 1. Confirm harness sessions group under stable workflowName
"${BASE[@]}" sessions list --workflow 'Codex CLI' --limit 10 --json

# 2. Confirm exact turn count (no stray sibling turns from subagents) and safe traceName
"${BASE[@]}" sessions get '<session-id>' --limit 30 --json

# 3. Inspect a turn's full tool/subagent waterfall & token/cache usage
"${BASE[@]}" traces context '<trace-id>' --wait --json
"${BASE[@]}" traces spans list '<trace-id>' --limit 50 --json

# 4. Inspect tool reliability & cost across SWE sandbox runs
"${BASE[@]}" analytics tools --from '<rfc3339-start>' --to '<rfc3339-end>' \
  --workflow 'Cloud SWE Agent' --json
"${BASE[@]}" analytics cost --from '<rfc3339-start>' --to '<rfc3339-end>' \
  --workflow 'Cloud SWE Agent' --json
```

## 4. Failure Signatures & Remediation Signals

| Symptom in `0.3.0` output | Root cause | Fix |
| --- | --- | --- |
| `sessions get` shows raw prompt text in `traceName` | Published harness (`@neatlogs/claude-code <= 0.1.9`, `@neatlogs/codex <= 0.1.1`) still prefixes turn roots from prompts, or custom code interpolated prompt text | Upgrade once `>= 0.1.10` / `>= 0.1.2` (`neatlogs >= 1.1.32` for OpenCode) publish; until then, keep secrets out of opening prompts and enable Neatlogs PII redaction |
| `traceCount` exceeds main-thread user turns | Subagent hook events emitted sibling top-level traces | Nest subagent events as `AGENT` spans inside the parent turn trace |
| Short-lived `opencode run` or sandbox job missing final spans | Process exited before OTLP export flushed | Await dispose/shutdown flush hook before exiting |
| `Bash` / `Read` tool output exposes `.env` or bearer token | Missing secret scrubbing on tool I/O | Enable secret-key redaction filter and test with synthetic secret fixtures |
| Sandbox crash leaves no root trace or fabricated `OK` status | Unhandled exception bypassed root finalization | Ensure `finally`/defer closes root with `ERROR` status and flushes exporter |
