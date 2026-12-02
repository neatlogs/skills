# Fixing and iterating

## Overlap the baseline with the fix

Run `/tmp/nl sandbox contract submit --body-stdin --start-baseline --wait < contract.json` as a background job (or background tool call). Neatlogs starts the baseline the moment it accepts the contract; write the first fix while the contract is checked and A is measured. Submit the candidate as soon as that command returns (phase `candidates`). If it exits `SANDBOX_CONTRACT_REFUSED`, fix the contract first; your fix in the working tree is kept.

## One hypothesis per candidate

Before editing write: "Category X fails because Y; changing Z should fix it without affecting W." That sentence is the `--note`; a reviewer reads it in the pull request.

- Fix the earliest cause for a whole category, not the symptom (parse structured output instead of adding "YES" synonyms).
- Code fixes for deterministic failures; prompt fixes when the model has the information but misapplies the policy.
- Keep the entry point, inputs and output fields unchanged unless the goal says otherwise.
- If you catch yourself matching a phrase from a case, the fix is wrong.

## Local checks

Run only the tests that cover the files you changed. Do not run repo-wide lint, type checks or the full suite: Neatlogs runs the repository checks on every candidate and reports them in `repoChecks`.

## Rounds

- One at a time (only for a single follow-up): `/tmp/nl sandbox candidate submit --note "<hypothesis>" --run-now --wait`. `--run-now` starts the round immediately instead of the 30 s gather window; `--wait` returns that candidate's scored result `{phase, round, candidate}` (no `data` envelope) and prints `[sandbox wait] …` progress to stderr. Refused or failed exits non-zero: `SANDBOX_CANDIDATE_REFUSED` (detail is the refusal) or `SANDBOX_CANDIDATE_FAILED` (read `candidate.repoChecks`, `cases[].error`).
- Independent hypotheses in parallel (the usual case: submit several distinct candidates each round, up to 4): change the working tree, `candidate submit --note …` (no `--run-now`), change it again and submit the next within 30 s; they share a round and run in parallel sandboxes (up to `candidatesPerRound`). Then `/tmp/nl sandbox status --wait`, which returns when no candidate of the current `.data.round` is queued or running. A candidate submitted mid-round joins the next round: if yours shows `queued` with a higher `round`, wait again.
- Interacting hypotheses: submit one, read results, then build on it. Every candidate starts from the pinned commit, so keep earlier edits in the working tree to build on them.
- Long rounds: pass `--timeout-seconds` (max 3000); `SANDBOX_WAIT_TIMEOUT` cancels nothing, so `sandbox status --wait` picks it up again.

## Reading results (`candidate`, or each of `status` `.data.candidates[]`)

- `fixes`, `breaks`: counts against A. The per-case detail is `cases[].change`: `fixed`, `broke`, `kept_pass`, `kept_fail`, `not_run`, with `a`, `b`, `reruns`, `error`. Read every `broke` case; it is a regression even if the total improved.
- `repoChecks`: `{ok, failed[]}` from the repository's own checks.
- `guard`: hardcoding-check finding, or null. Any finding disqualifies the candidate.
- `costPerCaseUsd`, `p90LatencyMs`: measured by Neatlogs.
- `canWin`: false with any break, failed repo check or guard finding. Fix the cause and submit new contents; identical files are refused.
- `state: "refused"` with `refusal`: read it, change the approach.

## When to stop

- `canWin: true` and the working cases pass with stable reruns: finalize it.
- Budget, time or round limit reached: finalize the best `canWin` candidate, otherwise report honestly.
- Three rounds without improvement: stop and say what a new experiment should test.
