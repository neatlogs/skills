---
name: neatlogs-sandbox-improve
description: Improve a user's AI agent toward a goal with Neatlogs Sandbox testing as the referee. Use when the user pastes a Neatlogs sandbox prompt or asks to fix, harden, speed up or cut the cost of their agent "with evidence", "in Neatlogs sandboxes", or "with held-out proof". You read the agent's code and production traces, author the test setup (cases, field graders, optionally a binary judge, a detection), change the code, and submit candidates through the `neatlogs sandbox` CLI; Neatlogs freezes the tests, runs every version in isolated sandboxes, decides on held-out cases and opens the pull request with the evidence. Do not use for plain local A/B comparisons (use neatlogs-local-testing) or for code changes with no Neatlogs experiment.
---

# Neatlogs sandbox improve

You are the brain; Neatlogs is the referee. You find the failure, write the tests and change the code. Neatlogs freezes your tests, holds back cases you never see, runs every version in an isolated sandbox and decides. Everything you submit becomes evidence a skeptical reviewer reads before merging.

## Fast path (a typical run is these ten commands)

Never run `--help` or read the OpenAPI file: commands and bodies are in [references/cli.md](references/cli.md) and [references/test-setup.md](references/test-setup.md). Every `--wait` prints `[sandbox wait] phase=… round=…` progress lines to stderr; stdout stays the JSON.

1. Create the wrapper and sign in (section 1), then `/tmp/nl sandbox attach` (`CLI_TOO_OLD`: run the update command it prints, then attach again).
2. `/tmp/nl sandbox context --workflow <name> --traces 50 > ctx.json`: one JSON with `.show` (goal, `successCriteria`, `environment`, `limits`, `phase`), `.editableFiles[].content`, `.traces[]` (root `input`/`output`, `status`), `.detections[]`, `.errors[]`. It replaces `show`, reading files, `traces list`, per-trace `raw-spans` and `detections list`. Always pass `--workflow` (name: see section 2).
3. Read `ctx.json`; write ~3 failure categories plus controls from the real traces first, inventing cases only to fill gaps (too few traces, too few failing cases, goal areas no trace covers; zero traces is allowed). Every expected value comes from the source of truth (policy, spec, user), never from the agent's output, and is exact (numbers, dates, booleans, fields) wherever derivable. Stop at ~3 categories; 20–40 cases is enough.
4. Dataset: `datasets from-traces` → `datasets captures get <captureId>` until `completed` (gives `datasetVersionId`) → one `datasets cases` call to map `source.traceId` → `caseId`.
5. `/tmp/nl sandbox cases expect --dataset <id> --version-id <v> --body-stdin < expected.json`: every expected value, verified, in one call. Use its new `.datasetVersionId` in the contract.
6. Detection: reuse one from `ctx.json` `.detections[]` (`lifecycleStatus` active) or create a regex/conditional one.
7. `sandbox contract validate` until `ok: true`, then **in the background** `/tmp/nl sandbox contract submit --body-stdin --start-baseline --wait < contract.json`. Neatlogs starts the baseline on acceptance; it returns once A is measured, or exits `SANDBOX_CONTRACT_REFUSED` naming failed checks.
8. **While 7 waits, write the fix** (one hypothesis per category; [references/fixing.md](references/fixing.md)). Run only the targeted tests for files you changed; Neatlogs runs repo checks (`repoChecks`).
9. Submit several distinct candidates per round (up to `limits.candidatesPerRound`, max 4): for each, edit the tree and `/tmp/nl sandbox candidate submit --note "<hypothesis>"` (no `--run-now`; all within 30 s), then `/tmp/nl sandbox status --wait` for each `{fixes, breaks, cases, canWin, …}`. Iterate until a candidate has `canWin: true`.
10. `/tmp/nl sandbox finalize --candidate <id> --wait`, then `/tmp/nl sandbox pr open` (repository; `PR_NEEDS_OWNER`: the owner opens it from the experiment page, tell them) or `/tmp/nl sandbox report` (local folder). Final report: [references/report.md](references/report.md).

Parallel, never serial: independent commands go in parallel tool calls or background jobs (`xargs -P 8`). Fall back to `traces raw-spans` / `traces payload --fields input,output` only for a trace whose `truncated` is true.

## 1. Connect

Shell state may not survive between tool calls, so create one wrapper and use it for every command (values from the prompt):

```bash
cat > /tmp/nl <<'EOF'
#!/bin/sh
export NEATLOGS_SANDBOX_EXPERIMENT_ID=<experiment> NEATLOGS_PROJECT_ID=<project> NEATLOGS_HOST=<host>
unset NEATLOGS_LOCAL_EXPERIMENT_ID NEATLOGS_LOCAL_ROUND_ID
exec neatlogs --credential-source profile --json "$@"
EOF
chmod +x /tmp/nl
```

- `--credential-source profile` uses your device login; a shell `NEATLOGS_API_KEY` is an SDK ingest key and writes fail with `UNSUPPORTED_CREDENTIAL` without the flag. `ctx.json` `.credential` shows which credential was used (never the secret).
- `/tmp/nl auth status`. If not signed in or `INSUFFICIENT_SCOPE`: `neatlogs --host <host> auth login --device --scope context:read offline_access observability:read evaluation:read evaluation:write configuration:read configuration:write` and ask the user once to approve in the browser. Never print, paste or commit tokens.
- `sandbox attach` (add `--agent claude-code|codex` if it cannot tell). Resume from `ctx.json` `.show.phase`; never redo a recorded phase. `WRONG_PHASE`: re-read context.

## 2. Understand the agent (short)

Work in the checkout Neatlogs pinned (`.show.environment.commit`); a local-folder agent (`repository: null`) works in the snapshotted folder, which must be a git repository. If the tree has changes you did not make, ask first. Only `environment.editableFiles` may change; `ctx.json` already holds their contents (read the file only if `truncated`). Workflow name: the name the agent's code passes to the Neatlogs SDK; if unclear, one `/tmp/nl traces list --from <YYYY-MM-DD> --limit 50` and read `workflowName`.

## 3. Tests and contract

Method: [references/error-analysis.md](references/error-analysis.md), then [references/test-setup.md](references/test-setup.md). One dataset version holds every case (failing traces plus correctly handled controls; hand-written `datasets create` only to fill gaps the traces leave). Field graders first; each case is graded on the fields its expected value has. A judge only when an outcome cannot be written as fields. Copy `successCriteria` from `.show`. Validate is free; only 5 submissions per experiment.

## 4. Candidates

- Fix the root cause of a whole category with the smallest change; the hypothesis is the `--note`.
- `candidate submit` sends changed editable files from the working tree (max 15 files, 512 KB; no deletions; every candidate starts from the pinned commit). `--run-now` starts the round at once; omit it to batch up to 4 distinct candidates within 30 s, then `sandbox status --wait`; use it only for a single follow-up.
- Exit `SANDBOX_CANDIDATE_REFUSED` / `SANDBOX_CANDIDATE_FAILED`: read `refusal`, `repoChecks`, `cases[]`; change the approach.
- Stop when a candidate has `canWin: true`, a limit is hit, or 3 rounds bring no improvement.

## 5. Finalize, PR and report

- Neatlogs already ran the original agent on held-out at freeze, so finalize is faster; it still reruns a candidate's flipped cases first if its round never confirmed them. Keep 20% of the budget for it (`BUDGET_EXHAUSTED`). `SANDBOX_FINALIZE_REFUSED`: pick another `canWin` candidate or submit a new one.
- Report the verdict exactly; "Better, not proven" (`not_confirmed`) is a valid result, never a success. `goal_met` with a repository: `pr open`, unless it answers `PR_NEEDS_OWNER` (the owner approves pull requests themself: tell them to open it from the experiment page; never retry). A local folder (`NO_REPOSITORY`): the proof report is the result.
- With the user, use the plain words in [references/report.md](references/report.md) (hidden cases, practice cases, your agent today, idea, test, proof), not the JSON names.

## Rules that protect the evidence

- The referee decides; claim nothing Neatlogs has not reported. Do not read, request or guess held-out cases.
- Never put case text, expected values or case ids in editable files; never special-case inputs you saw (`CANDIDATE_REFUSED`).
- Do not weaken graders, narrow cases to easy ones, or edit success criteria.
- Retry transient failures at most twice with the same idempotency key.
- Stop and ask only for: sign-in approval, a missing scope, an exhausted budget with the goal unmet, or a goal so ambiguous it changes the tests. A disabled optional capability (code detections, detection preview) is not a blocker: use the alternative and note it under Limitations.

## Reference

- Commands, JSON shapes, errors: [references/cli.md](references/cli.md)
- Error analysis: [references/error-analysis.md](references/error-analysis.md)
- Dataset, graders, judge, detection, contract: [references/test-setup.md](references/test-setup.md)
- Fixing and reading results: [references/fixing.md](references/fixing.md)
- Final report: [references/report.md](references/report.md)
