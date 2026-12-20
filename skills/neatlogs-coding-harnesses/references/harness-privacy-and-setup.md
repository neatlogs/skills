# Coding Harness Privacy, Setup & Verification Reference

Detailed setup, privacy boundaries, and troubleshooting for `@neatlogs/claude-code`, `@neatlogs/codex`, and the OpenCode plugin (`neatlogs/opencode`).

## 1. Credential Storage Without Command Arguments

Never put project ingest keys in CLI arguments or committed files. Configure `~/.config/neatlogs/config.json` with user-only permissions (`chmod 600`), or export `NEATLOGS_API_KEY` from your local secret manager:

```bash
mkdir -p ~/.config/neatlogs && chmod 700 ~/.config/neatlogs
# Write ~/.config/neatlogs/config.json (mode 0600) with {"api_key": "<project-ingest-key>"}
# Optional EU endpoint: add "endpoint": "https://eu.ingest.neatlogs.com"
chmod 600 ~/.config/neatlogs/config.json
```

Both `@neatlogs/claude-code` and `@neatlogs/codex` load `NEATLOGS_API_KEY` (env) first and fall back to `~/.config/neatlogs/config.json` (`api_key`, `endpoint`, `user_id`, `debug`). OpenCode reads `NEATLOGS_API_KEY` and `NEATLOGS_ENDPOINT` from the environment.

## 2. Per-Harness Setup & Uninstall

### Claude Code (`@neatlogs/claude-code`)
```bash
npm install -g @neatlogs/claude-code
neatlogs-claude-code --version
neatlogs-claude-code setup --global    # or --project for <repo>/.claude/settings.json
# Restart Claude Code so lifecycle hooks activate
```
- Registers Claude Code lifecycle hooks (`SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `PostToolUseFailure`, `SubagentStart`, `SubagentStop`, `TaskCreated`, `TaskCompleted`, `PermissionDenied`, `Stop`, `StopFailure`, `SessionEnd`, `PostCompact`, `InstructionsLoaded`).
- Uninstall cleanly: `neatlogs-claude-code uninstall --global` (removes hooks; keeps `~/.config/neatlogs/config.json` intact).

### Codex CLI (`@neatlogs/codex`)
```bash
npm install -g @neatlogs/codex@latest
neatlogs-codex --version
neatlogs-codex setup --global          # or --project for <repo>/.codex/hooks.json
neatlogs-codex status --global
neatlogs-codex doctor --global
```
- Start `codex`, open `/hooks`, and review and trust the NeatLogs hook definitions.
- Note: if `~/.codex/config.toml` already contains inline `[hooks]` entries alongside `hooks.json`, `neatlogs-codex doctor` flags the conflict—migrate inline hooks to `hooks.json` rather than mixing both layers.
- Uninstall cleanly: `neatlogs-codex uninstall --global`.

### OpenCode Plugin (`neatlogs/opencode`)
Install `neatlogs` (`>= 1.1.11`) so OpenCode can resolve the `neatlogs/opencode` subpath, then add `.opencode/plugin/neatlogs.ts` (project) or `~/.config/opencode/plugin/neatlogs.ts` (global):
```typescript
export { NeatlogsOpencodePlugin as default } from 'neatlogs/opencode';
```
Alternatively register `"plugin": ["neatlogs/opencode"]` in `opencode.json` (always use the `neatlogs/opencode` subpath, never the bare package root). The plugin awaits span export per turn (`chat.message` -> `session.idle`) and flushes on dispose so short-lived `opencode run` invocations do not drop traces.

## 3. Privacy & Naming Audit Checklist

Verify every harness trace against these non-negotiable rules:

1. **Zero raw prompt text in titles:** set `neatlogs.session.name` (`<= 255` Unicode scalars, **root `WORKFLOW` span only**) from an explicit user custom title or `<repo> (<branch>) · <shortId>`. Format each turn's root `span.name` as `"<Session Title> · Turn <N>"`. If an older harness release defaults turn titles to truncated prompt text, upgrade or configure privacy-safe naming before enabling on sensitive repositories.
2. **Exact workflow labels:** `"Claude Code"`, `"Codex CLI"`, `"OpenCode"`.
3. **Subagent scoping:** subagent tool/LLM activity must nest inside an `AGENT` span under the main-thread turn trace—verify via `sessions get <session-id> --json` that `traceCount` matches main-thread user prompts only.
4. **Never export sensitive local internals:** keep encrypted reasoning content, raw transcript file paths, writable-root lists, `.env` values, bearer tokens, and account/rate-limit credentials out of captured spans.
5. **Stdout safety:** hook binaries must never write diagnostics to `stdout` (which breaks harness hook protocols).

## 4. Troubleshooting

- **Hooks not firing:** restart the coding agent after `setup`; in Codex, trust definitions in `/hooks` and check `neatlogs-codex doctor --global`.
- **Short-lived run missing traces:** confirm `NEATLOGS_API_KEY` and `NEATLOGS_ENDPOINT` (EU vs US) are visible to the harness process and that the dispose/stop hook completes before exit.
- **CLI readback blocked:** if only `NEATLOGS_API_KEY` is configured, mark `neatlogs-cli@0.3.0` verification **blocked (waiting on human OAuth login or `NEATLOGS_TOKEN`)** and ask the owner to verify in the dashboard.
