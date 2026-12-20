---
name: neatlogs-coding-harnesses
description: Use when setting up, verifying, or auditing NeatLogs observability for AI coding harnesses — @neatlogs/claude-code, @neatlogs/codex, and the OpenCode plugin (neatlogs/opencode). Enforces privacy-safe naming (zero raw prompt titles), root-only neatlogs.session.name, safe env/config credentials, and neatlogs-cli@0.3.0 readback.
---

# NeatLogs Coding Harnesses (`Claude Code`, `Codex CLI`, `OpenCode`)

Use this skill to trace **coding-agent sessions themselves** (`@neatlogs/claude-code`, `@neatlogs/codex`, and the `neatlogs/opencode` plugin)—distinct from `neatlogs-py`/`neatlogs-ts`/`neatlogs-go`, which instrument the application being built.

## 1. Harness Matrix & Credential Safety

All three harnesses export OTLP traces to NeatLogs ingest (`https://ingest.neatlogs.com` default; `https://eu.ingest.neatlogs.com` for EU projects via `NEATLOGS_ENDPOINT`).

- **Never pass project ingest keys in CLI flag arguments, shell history, chat, or committed files.**
- Provide `NEATLOGS_API_KEY` via the process environment or save it once in user-only `~/.config/neatlogs/config.json` (`chmod 600`), then run hook setup without key arguments.
- Separate coding-agent traces into a dedicated NeatLogs project (or distinct workflow) so developer tool sessions do not mix with production app metrics.

| Harness | Package / Export | Setup & Health Commands | Hook / Plugin Config Path |
| --- | --- | --- | --- |
| **Claude Code** | `@neatlogs/claude-code` | `npm install -g @neatlogs/claude-code` · `neatlogs-claude-code setup --global` (or `--project`) · `neatlogs-claude-code --version` | `~/.claude/settings.json` (or `<repo>/.claude/settings.json`) |
| **Codex CLI** | `@neatlogs/codex` | `npm install -g @neatlogs/codex@latest` · `neatlogs-codex setup --global` (or `--project`) · `neatlogs-codex status --global` · `neatlogs-codex doctor --global` | `~/.codex/hooks.json` (or `<repo>/.codex/hooks.json`); review & trust in `/hooks` |
| **OpenCode** | `neatlogs` (`neatlogs/opencode`) | Re-export `NeatlogsOpencodePlugin as default` in `.opencode/plugin/neatlogs.ts` (or `~/.config/opencode/plugin/neatlogs.ts`), or add `"plugin": ["neatlogs/opencode"]` to `opencode.json` | `.opencode/plugin/neatlogs.ts` or `opencode.json` |

## 2. Strict Privacy-Safe Naming Contract

Every coding-harness integration must follow the 6-level semantic naming hierarchy without leaking user prompts or repo secrets into session or trace titles:

| Field | Required Rule | Allowed Value / Pattern | Forbidden |
| --- | --- | --- | --- |
| **`neatlogs.workflow_name`** | Stable harness bucket | `"Claude Code"`, `"Codex CLI"`, `"OpenCode"` | Repo paths, usernames, or dynamic task IDs |
| **`neatlogs.session.id`** | Immutable opaque harness session ID | Harness native session UUID across every turn | Mutable title or per-turn random ID |
| **`neatlogs.session.name`** | **Root `WORKFLOW` span only**, `<= 255` Unicode scalars | Explicit user custom title, or `<repo> (<branch>) · <shortId>` | **Zero raw user prompt text**, file contents, or secrets |
| **Turn root `span.name`** | Distinct per-turn trace title | `"<Session Title> · Turn <N>"` | Raw prompt truncation, bare `"turn"`, or verbatim `workflow_name` |
| **Subagent spans** | Nested inside parent turn trace | `AGENT` span (with child `LLM` / `TOOL` spans) under parent `WORKFLOW` | Creating sibling top-level conversation turns for subagent hooks |

## 3. Setup & Live Readback Verification (`neatlogs-cli@0.3.0`)

1. Configure `NEATLOGS_API_KEY` (and `NEATLOGS_ENDPOINT=https://eu.ingest.neatlogs.com` for EU) in shell env or `~/.config/neatlogs/config.json` (`chmod 600`).
2. Install the package, run setup (`--global` or `--project`), restart the coding agent (and trust `/hooks` in Codex), and execute a safe 2-turn synthetic prompt + one read-only tool call.
3. Verify the resulting session and turns via standalone **`neatlogs-cli@0.3.0`** using OAuth (`--credential-source profile`) or `NEATLOGS_TOKEN` (`--credential-source token`)—**never** `NEATLOGS_API_KEY`:

```bash
BASE=(neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT")

"${BASE[@]}" sessions list --workflow 'Codex CLI' --limit 10 --json
"${BASE[@]}" sessions get '<session-id>' --limit 20 --json
"${BASE[@]}" traces context '<trace-id>' --wait --json
```

Confirm: exact turn count (`traceCount` = main-thread user turns only, no stray subagent turns), safe non-prompt `traceName` (`"<Session Title> · Turn <N>"`), nested `LLM`/`TOOL`/`AGENT` spans, and zero leaked secrets.

Load [the harness privacy, setup & troubleshooting guide](references/harness-privacy-and-setup.md) for per-harness setup snippets, redaction boundaries, and uninstall steps.
