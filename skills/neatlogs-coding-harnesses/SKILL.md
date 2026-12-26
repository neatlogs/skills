---
name: neatlogs-coding-harnesses
description: Use when setting up, verifying, or auditing NeatLogs observability for AI coding harnesses — @neatlogs/claude-code, @neatlogs/codex, and the OpenCode plugin (neatlogs/opencode). Enforces privacy-safe naming gated on neatlogs.session.name presence, safe env/config credentials, neatlogs agent guides, and neatlogs-cli@0.4.0 readback.
---

# NeatLogs Coding Harnesses (`Claude Code`, `Codex CLI`, `OpenCode`)

Use this skill to trace **coding-agent sessions themselves** (`@neatlogs/claude-code`, `@neatlogs/codex`, and the `neatlogs/opencode` plugin)—distinct from `neatlogs-py`/`neatlogs-ts`/`neatlogs-go`, which instrument the application being built.

## 1. Harness Matrix & Credential Safety

All three harnesses export OTLP traces to NeatLogs ingest (`https://ingest.neatlogs.com` default; `https://eu.ingest.neatlogs.com` for EU projects via `NEATLOGS_ENDPOINT`).

- **Never pass project ingest keys in CLI flag arguments, shell history, chat, or committed files.**
- Provide `NEATLOGS_API_KEY` via the process environment or save it once in user-only `~/.config/neatlogs/config.json` (`chmod 600`), then run hook setup without key arguments.
- Separate coding-agent traces into a dedicated NeatLogs project (or distinct workflow) so developer tool sessions do not mix with production app metrics.
- To install bundled NeatLogs CLI playbooks inside a workspace (separate from session-tracing hooks), use `neatlogs agent list`, `neatlogs agent guide [target]`, `neatlogs agent install <target>`, and `neatlogs agent check`.

| Harness | Package / Export | Setup & Health Commands | Hook / Plugin Config Path |
| --- | --- | --- | --- |
| **Claude Code** | `@neatlogs/claude-code` | `npm install -g @neatlogs/claude-code` · `neatlogs-claude-code setup --global` (or `--project`) · `neatlogs-claude-code --version` | `~/.claude/settings.json` (or `<repo>/.claude/settings.json`) |
| **Codex CLI** | `@neatlogs/codex` | `npm install -g @neatlogs/codex@latest` · `neatlogs-codex setup --global` (or `--project`) · `neatlogs-codex status --global` · `neatlogs-codex doctor --global` | `~/.codex/hooks.json` (or `<repo>/.codex/hooks.json`); review & trust in `/hooks` |
| **OpenCode** | `neatlogs` (`neatlogs/opencode`) | Re-export `NeatlogsOpencodePlugin as default` in `.opencode/plugin/neatlogs.ts` (or `~/.config/opencode/plugin/neatlogs.ts`), or add `"plugin": ["neatlogs/opencode"]` to `opencode.json` | `.opencode/plugin/neatlogs.ts` or `opencode.json` |

## 2. Semantic Naming Contract (Gated on `neatlogs.session.name` Presence)

Do **not** hard-gate audits on one patch version number alone (patch releases can shift independently across packages). Instead, gate expectations directly on whether the installed harness emits **`neatlogs.session.name`**:

- **Legacy releases without `neatlogs.session.name`:** earlier published baselines (`@neatlogs/claude-code`, `@neatlogs/codex`, and `neatlogs/opencode` builds before semantic naming enabled) use truncated prompt prefixes or `'opencode.turn'` (`'claude-code'` / prompt / `'opencode'` workflows) and omit `neatlogs.session.name`. Keep secrets/PII out of opening prompts, use a dedicated dev project, and enable NeatLogs PII redaction until upgraded.
- **6-level semantic contract (planned for / enabled in semantic-naming releases emitting `neatlogs.session.name`):**

| Field | Contract (when `neatlogs.session.name` is emitted) | Allowed Value / Pattern | Forbidden |
| --- | --- | --- | --- |
| **`neatlogs.workflow_name`** | Stable harness bucket | `"Claude Code"`, `"Codex CLI"`, `"OpenCode"` | Repo paths, usernames, dynamic IDs |
| **`neatlogs.session.id`** | Immutable opaque session ID | Native harness session UUID across turns | Mutable title or per-turn ID |
| **`neatlogs.session.name`** | **Root `WORKFLOW` only**, `<= 255` scalars | `/rename` / custom title, or `<repo> (<branch>) · <shortId>` | **Zero raw prompt text** or secrets |
| **Turn root `span.name`** | Distinct per-turn trace title | `"<Session Title> · Turn <N>"` | Prompt prefix, `"turn"`, or `workflow_name` |
| **Subagent spans** | Nested in parent turn trace | `AGENT` span (with `LLM`/`TOOL` children) under `WORKFLOW` | Sibling top-level conversation turns |

## 3. Version Check, Setup & Live Readback (`neatlogs-cli@0.4.0`)

1. Inspect installed versions and run unauthenticated host reachability (`neatlogs --host "$NEATLOGS_CLI_HOST" ping`):
   ```bash
   npm view @neatlogs/claude-code version && npm view @neatlogs/codex version && npm view neatlogs version
   neatlogs-claude-code --version 2>/dev/null; neatlogs-codex --version 2>/dev/null
   node -p "require('neatlogs/package.json').version" 2>/dev/null
   ```
2. Set `NEATLOGS_API_KEY` (and `NEATLOGS_ENDPOINT=https://eu.ingest.neatlogs.com` for EU) in env or `~/.config/neatlogs/config.json` (`chmod 600`).
3. Install, run setup (`--global` or `--project`), restart the harness (trust `/hooks` in Codex), and run a 2-turn synthetic test + one read-only tool call.
4. Verify via standalone **`neatlogs-cli@0.4.0`** with `--credential-source profile` or `token` (`NEATLOGS_TOKEN`)—**never** `NEATLOGS_API_KEY` (`0.4.0` fails fast locally with exit `3`):

```bash
neatlogs --host "$NEATLOGS_CLI_HOST" ping
BASE=(neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT")

"${BASE[@]}" sessions list --limit 10 --json
"${BASE[@]}" sessions get '<session-id>' --limit 20 --json
"${BASE[@]}" traces context '<trace-id>' --wait --json
```

Confirm exact `traceCount` (main-thread turns only), nested `LLM`/`TOOL`/`AGENT` spans, and zero secrets. When `neatlogs.session.name` (or `sessionName` in `0.4.0` `sessions list`/`get` JSON) is present, confirm `"Claude Code"` / `"Codex CLI"` / `"OpenCode"` and `"<Session Title> · Turn <N>"`; when absent on an older installed build, report legacy prompt-prefix / `'opencode.turn'` titles as a pre-semantic-naming release limitation.

Load [the harness privacy, setup & troubleshooting guide](references/harness-privacy-and-setup.md) for per-harness setup snippets, redaction boundaries, and uninstall steps.
