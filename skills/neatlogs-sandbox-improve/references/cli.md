# `neatlogs` CLI for the sandbox loop

Contents: Conventions · Sandbox commands · Other commands used · JSON you read · Phases · Errors and fixes

Do not run `--help`: the commands below are complete. `/tmp/nl` is the wrapper from SKILL.md (`neatlogs --credential-source profile --json` with the experiment, project and host exported).

## Conventions

- `--json` output is `{"data": …}` on stdout, except `sandbox context`, `sandbox cases expect` and `candidate submit --wait`, which print their object directly (`.experimentId`, `.datasetVersionId`, `.candidate.canWin`). Errors go to stderr as `{"code","detail","errors":[{"path","message"}]}` with a non-zero exit.
- `--experiment <uuid>` defaults to `NEATLOGS_SANDBOX_EXPERIMENT_ID`.
- Writes generate an idempotency key automatically. Pass `--idempotency-key <uuid>` only to retry the same request safely. `datasets create` and `datasets publish-edits` (fallback) also need `"idempotencyKey"` (a lowercase UUID, `uuidgen | tr A-Z a-z`) inside the JSON body.
- `--wait` (contract submit, baseline, candidate submit, status, finalize) polls every 5 s and keeps the session alive; it stops after `--timeout-seconds` (default 1800, max 3000) with `SANDBOX_WAIT_TIMEOUT`. Nothing is cancelled: run it again. While waiting it prints progress to stderr, e.g. `[sandbox wait] phase=candidates round=1 candidates queued=0 running=1 scored=0 failed=0 refused=0` (also `contract=…`, `jobs running=… queued=…` when known); stdout stays the JSON.
- Scopes: `evaluation:write` for sandbox and dataset writes, `configuration:write` for detections, `observability:read` for traces.

## Sandbox commands

| Command | Does |
|---|---|
| `sandbox attach [--agent claude-code\|codex]` | Links this session; the page shows it as connected. |
| `sandbox context --workflow <name> [--traces <0-50, default 30>] [--from <RFC3339\|YYYY-MM-DD>]` | One JSON to plan from (shape below). Replaces `show` + reading editable files + `traces list` + per-trace `raw-spans` + `detections list`. Always pass `--workflow` (`show` has no workflow field, so without it the command fails with `INVALID_ARGUMENTS`). |
| `sandbox show` | Goal, `successCriteria`, `environment` (repository, branch, commit, editableFiles), `limits`, `round`, `phase`, `contract`. Use for a quick phase check; `context` includes it as `.show`. |
| `sandbox cases expect --dataset <uuid> --version-id <uuid> --body-stdin [--idempotency-key <uuid>]` | Sets every expected value in one call, as `status: verified, source: human` with `verifiedBy` naming the coding agent (`source: ai` is refused: it needs Neatlogs' own suggester's provenance), publishing a new version. Prints `{datasetId, datasetVersionId, changed}`; that `datasetVersionId` goes in the contract. Unknown case ids: `DATASET_CASES_NOT_IN_VERSION`, nothing published. |
| `sandbox contract validate --body-stdin < contract.json` | Free dry run of every check: `{ok, checks[]}`. |
| `sandbox contract submit --body-stdin --start-baseline --wait < contract.json` | Checks (and calibrates judges). With `--start-baseline` Neatlogs starts the baseline the moment it accepts, and `--wait` returns once A is measured (prints `show`, phase `candidates`). Refused: prints the contract with its checks and exits `SANDBOX_CONTRACT_REFUSED`. Without `--start-baseline`, `--wait` stops at `accepted`. Run it in the background and write the fix meanwhile. |
| `sandbox baseline --wait` | Only if the contract was submitted without `--start-baseline`: freezes the contract, seals held-out, measures A. After `--start-baseline` it returns `CONTRACT_FROZEN`, which is fine. |
| `sandbox candidate submit --note "<1–2000 chars>" [--run-now] [--wait] [--timeout-seconds <n>]` | Sends changed editable files from the working tree (git diff against the pinned commit). `--run-now` starts the round now instead of the 30 s gather window (only for a single follow-up; to run up to 4 candidates in parallel sandboxes, omit it, submit each within 30 s, then `sandbox status --wait`). `--wait` prints `{phase, round, candidate}` once that candidate is scored; refused or failed exits `SANDBOX_CANDIDATE_REFUSED` / `SANDBOX_CANDIDATE_FAILED`. Without `--wait` returns the candidate (`id`, `round`, `slot`, `state`). |
| `sandbox status [--wait]` | Round, baseline, every candidate's results, verdict. `--wait` returns when no candidate of `.data.round` is queued or running (use after batching candidates without `--run-now`). |
| `sandbox finalize --candidate <uuid> --wait` | The original agent already ran on held-out at freeze, so this is faster than before. It first reruns the candidate's flipped working cases if its round never confirmed them, then runs held-out and decides. Returns `status` with `verdict`; exits `SANDBOX_FINALIZE_REFUSED` if Neatlogs releases the finalize. |
| `sandbox pr open` | Pull request with the evidence section (`goal_met` and a repository only). |
| `sandbox report` | The evidence pack with its digest (after finalize). |

## Other commands used

| Command | Notes |
|---|---|
| `traces list --workflow <name> --from <RFC3339\|YYYY-MM-DD> [--to <RFC3339>] [--status <s>] --limit 50 --all --max-items 200` | Only when `context`'s 50 traces are not enough. `--from 2026-11-15` means that day 00:00Z; `--to` needs a full timestamp. Window at most 30 days. `--limit` max 50. |
| `traces raw-spans <trace-id> --limit 50` | Every span of one trace; only for a `context` trace with `truncated: true` or a non-root span you need. Run many in parallel. |
| `traces payload <trace-id> <span-id> --fields input,output` | Full payload; only for spans whose preview was truncated. |
| `datasets from-traces --body-stdin` | `{"name","traceIds":[…]}` (max 500). Asynchronous: returns `{captureId, datasetId, state}`; there is no synchronous variant. |
| `datasets captures get <captureId>` | `.data.job.state` (`queued`/`running`/`completed`/`failed`…), `.data.job.datasetVersionId`, `failedCount`. |
| `datasets create --body-stdin` | Hand-written cases. Returns `{datasetId, versionId}`. |
| `datasets cases <datasetId> --version-id <v> --limit 100` | All cases in one call: `caseId`, `displayName`, `inputPreview`, `source.traceId` (map trace → case). |
| `datasets publish-edits <datasetId> --body-stdin` | Fallback only (needs `revisionId`s); use `sandbox cases expect`. Also removes cases (`removedCaseIds`). Returns `{datasetId, versionId}`. |
| `datasets get <datasetId>` | `.data.dataset.latestVersionId`. |
| `groups list` | Detection group ids (needed to create a detection). |
| `detections list --status active --search <text>` | Only if `context` `.errors[]` has a `detections` section; otherwise use `.detections[]`. |
| `detections create --body-stdin` | regex, conditional, classifier, pii (body in test-setup.md). |
| `detections preview --request-stdin` | Optional; may be disabled (`NOT_FOUND_OR_OPERATION_DISABLED`). |
| `schema show <operationId>` | Offline request schema, only after an `INVALID_ARGUMENTS` whose named fields you cannot fix. |

## JSON you read

- `context` (no `data` envelope): `{experimentId, workflow, show, credential:{kind,source,host,profile?,requested}, editableFiles:[{path,content|null,truncated,bytes}], traces:[{traceId,startedAt,status,input,output,truncated,error?}], detections:[{id,slug,displayName,type,lifecycleStatus,activeAlertCount}], errors:[{section,error}]}`. `show` is the `sandbox show` object. `input`/`output` are the root span's previews cut to 4096 chars; `truncated: true` means fetch the full value with `traces payload <trace-id> <span-id> --fields input,output` (span id from `raw-spans`). Editable files are capped at 64 KiB (`truncated`); `content: null` means the file is missing. A section that failed is empty and named in `errors[]`.
- `show`: `.data.phase`, `.data.round`, `.data.successCriteria`, `.data.environment.{repository,commit,editableFiles}`, `.data.limits.{budgetUsd,spentUsd,deadlineAt,maxRounds,candidatesPerRound}`, `.data.contract.{state,checks[],calibration[],caseCount,fromTraces,heldOut}`.
- `contract.state`: `checking`, `refused`, `accepted`, `frozen`. Each check is `{id, ok, detail}`; ids: `dataset`, `case_count`, `cases_from_traces`, `controls`, `duplicates`, `leak`, `graders`, `calibration_labels`, `calibration`, `detections`, `changed_since_accept`, `submissions`.
- `status`: `.data.{phase, round, candidatesPerRound, submittedThisRound, baseline:{passed,total}, candidates[], verdict}`. Each candidate: `id, round, slot, note, state (queued|running|scored|failed|refused), refusal, paths, cases[{caseId,name,a,b,change,reruns,error}], fixes, breaks, repoChecks{ok,failed[]}, guard, costPerCaseUsd, p90LatencyMs, canWin`.
- `candidate submit --wait` (no `data` envelope): `{phase, round, candidate}` with `candidate` in the same shape as a `status` candidate.
- `verdict`: `outcome (goal_met|not_confirmed), candidateId, heldOut, heldOutBreaks, fresh{total,aPassed,bPassed}, detections[], costPerCaseUsd{a,b}, p90LatencyMs{a,b}, reasons[]`.

## Phases

`waiting_for_agent → investigating → contract_submitted → contract_accepted → baseline → candidates → finalizing → goal_met | not_confirmed | stopped`.

## Errors and fixes

| Code | Meaning | Fix |
|---|---|---|
| `UNSUPPORTED_CREDENTIAL` | The CLI used a credential this operation does not accept; the hint says `NEATLOGS_API_KEY` (an SDK ingest key) is set. | Add `--credential-source profile` (the wrapper does) or unset `NEATLOGS_API_KEY`/`NEATLOGS_TOKEN` for neatlogs commands. |
| `MISSING_PROJECT_ID` | No project selected. | Export `NEATLOGS_PROJECT_ID` (the prompt's Project) or pass `--project <uuid>`. |
| `INVALID_ARGUMENTS` | A flag or body failed validation; the message names each field (`datasetVersionId: missing`, `caseIds: expected array`, `categories.0.kind: expected one of …`). | Fix the named fields; only if still unclear, `neatlogs schema show <operationId>` once. |
| `NOT_FOUND_OR_OPERATION_DISABLED` | 404 on a gated operation; `operationGate` names the gate (`tier-c-compute` = optional compute features). | Not a blocker: use the alternative (non-code detection, skip preview) and note it under Limitations. Only stop if a sandbox command itself returns it. |
| `INSUFFICIENT_SCOPE` | Token lacks a scope. | Ask the user to approve a device login with the scopes in SKILL.md. |
| `USER_TOKEN_REQUIRED` | Signed in with a non-user credential. | `auth login --device` as the user. |
| `CLI_TOO_OLD` | `sandbox attach` refused an outdated CLI. | Run the update command in the message, then attach again. |
| `SANDBOX_NOT_ATTACHED` | No attached session. | `sandbox attach`. |
| `NOT_CODING_AGENT` | The experiment's brain is Neatlogs. | Stop; tell the user to create it with "your coding agent". |
| `WRONG_PHASE` | Command does not fit the phase. | `sandbox show`, continue from its phase. |
| `SANDBOX_CONTRACT_REFUSED` | `contract submit --wait` ended with `contract.state: "refused"`; the message names the failed checks. | Fix exactly what each failed check's `detail` says, run `contract validate` until `ok`, resubmit (5 submissions per experiment). |
| `CONTRACT_REFUSED` | Only the submission cap: 5 contract submissions per experiment were used. | Stop and report; a new experiment is needed. Validate before every submit to avoid this. |
| `DATASET_CASES_NOT_IN_VERSION` | `sandbox cases expect` named case ids that are not in that dataset version; nothing was published. | Re-list with `datasets cases <datasetId> --version-id <v>` and use those ids, or pass the version the cases belong to. |
| `SANDBOX_CANDIDATE_REFUSED` | `candidate submit --wait`: Neatlogs refused the candidate; the detail is its `refusal`. | Read the refusal; change the approach (never resubmit identical files or encode case data). |
| `SANDBOX_CANDIDATE_FAILED` | `candidate submit --wait`: the candidate's run failed (the printed candidate shows `repoChecks`, `cases[].error`). | Fix the cause (build, repo check, crash) and submit new contents. |
| `SANDBOX_FINALIZE_REFUSED` | Neatlogs released the finalize: the candidate got a refusal (e.g. its confirmation reruns break working cases). The status and refusal text are printed. | Finalize another `canWin` candidate, or submit a new one. |
| `CONTRACT_NOT_ACCEPTED` | Baseline or candidate before acceptance. | Get the contract accepted. |
| `CONTRACT_FROZEN` | Tests cannot change after the baseline; also what `sandbox baseline` returns after `--start-baseline` already started it. | After `--start-baseline`: ignore, continue. Trying to change tests: report it; propose a new experiment. |
| `CHANGE_OUTSIDE_EDITABLE` | A changed file is not editable. | Revert it. |
| `CHANGE_DOES_NOT_APPLY` | Change does not apply to the pinned commit. | Work on the pinned commit; edit, do not delete. |
| `CANDIDATE_REFUSED` | Same files already submitted, or case text / expected values in the change. | New hypothesis; never encode test data. |
| `ROUND_LIMIT` | Round full or no rounds left. | Wait for results; finalize if none left. |
| `BUDGET_EXHAUSTED` | Budget spent. | Finalize the best candidate or report. |
| `ALREADY_FINALIZED` | This proof attempt is already finalized. | Read the verdict; if the phase returns to candidates, improve again before the next proof on fresh hidden cases. |
| `NOT_FINALIZED` | Report or PR before finalize. | Finalize first. |
| `NO_REPOSITORY` | `pr open` on a local-folder agent. | Skip the PR; the evidence pack is the result. |
| `PR_NEEDS_OWNER` | `pr open` when the owner approves pull requests themself. | Don't retry: tell the owner the run is proven and to open the PR from the experiment page. |
| `SANDBOX_WAIT_TIMEOUT` | `--wait` ran out of time. | Run the same command again. |
| `SANDBOX_NO_CHANGES` | No editable file differs from the pinned commit. | Edit an editable file first. |
| `SANDBOX_PINNED_COMMIT_UNAVAILABLE` | The pinned commit is not in this git repository (or the folder is not a git repo). | `git fetch` it / run in the snapshotted folder. |
| `EXPERIMENT_DETECTION_REVIEW_REQUIRED` | `NEATLOGS_LOCAL_EXPERIMENT_ID` is set (a different flow). | Unset it (the wrapper does). |

Candidate refusals never name held-out cases. A 404 on every sandbox route means the sandbox feature is off for this deployment: tell the user.
