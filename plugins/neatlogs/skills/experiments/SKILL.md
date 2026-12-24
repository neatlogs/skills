---
name: experiments
description: Prove that a change to an AI app is better before shipping it, with NeatLogs experiments. Use when the user wants to compare two prompts, models or versions, check that a fix works and breaks nothing else, run a regression test or CI gate on an AI app, or have NeatLogs test a fix in a sandbox and open a pull request. Also for what experiments exist, who started them and whether they helped, and for where to run one or adding a runner.
---

# NeatLogs experiments

An experiment runs the current app (A) and a changed one (B) on the same cases, with the same checks. On this machine, the user's app produces the answers and NeatLogs grades them. Follow [product actions](../setup/references/product-actions.md).

## Answer questions about them

`experiments list` shows every experiment as the website does: status, who started it, rounds, result and date. For "did it improve?", open the experiment and compare its last finished run with the baseline. Say how many cases it is based on and which ones newly fail. No result yet means not proven, not failed.

## Before you run anything

1. **Agree on the goal** in one sentence, such as "refund answers cite the policy". Ask when it is missing. Never invent a target number.
2. **Pick the cases.** Use a [dataset](../datasets/SKILL.md) with both failing and working runs. Keep its version fixed for A and B.
3. **Pick the checks.** Use an [evaluation form and evaluators](../evaluations/SKILL.md) that measure the goal. With none yet, [make a first check](../evaluations/SKILL.md#get-a-first-check-working). Test each evaluator on a known good and a known bad answer first.
4. **Say what it will cost:** cases × trials × 2 runs of the app, plus judging. Get a yes. Also ask before the run writes to shared data, messages people or uses real accounts.

## Run it on this machine

1. Create the experiment, then a round with one idea to test.
2. Wrap the app's real entry point in `run_eval` (Python) or `runEval` (TypeScript) from the NeatLogs SDK. It registers the run, calls the app once per case and trial, sends the outputs and waits for grading. It reads `NEATLOGS_TOKEN` and `NEATLOGS_PROJECT_ID` from the environment. When the token is missing, ask the user to set one. Never ask them to paste it into the chat.
3. Run A before you edit the code, then make the change and run B with the same cases, trials and checks.
4. Compare B with A. Read the cases that newly fail, not only the average.

More detail on source capture, retries and saving rounds is in [local testing](../neatlogs-local-testing/SKILL.md). Take the method from there and the commands from this page.

## Or in a sandbox

Use one when the app cannot run here, or when the user wants NeatLogs to write and test the fix.

1. **Check `experiments ready`.** Fix what is missing, one item at a time, then check again:
   - GitHub: give `connectUrl`. The user installs the NeatLogs GitHub App for the organization, on the repositories to test. A connected personal GitHub account is not enough.
   - No environment: give `newEnvironmentUrl`. The user picks the repository and branch and enters secrets there, never in the chat.
   - `canRun` or `canAddRunner` is false: say which project role is needed and who can give it.
2. **Settle where it runs.** An environment's `runsIn` decides. Suggest the Neatlogs sandbox unless something speaks against it, such as code or data that must stay with the user.
3. **Start it** with the goal and a budget. It can spend up to that budget, so show both and get a yes. NeatLogs then proposes a goal check and a test: show each and pass on the user's answer with `experiments decide`.

To write the fix yourself, read its goal, the files you may change and its limits. Check the test contract, submit it, measure the original app, then submit candidates. `finalize` works only once, so pick the candidate first. The pull request needs its own yes.

### The user's own runner

Only for code or data that must stay with the user. A GitHub repository builds in the Neatlogs sandbox or on an E2B runner, not on a Docker runner or the user's own provider key. An E2B runner is a small program on a machine that stays on, and the app runs in the user's E2B account. Check current prices on E2B's site and link them.

- **On this machine, or another one signed in to NeatLogs:** `experiments add-runner --name <name>`, after a yes. It says what is missing, or adds and starts the runner, which runs until stopped.
- **A new account or a paid server:** the user signs up, sets the password and pays. Create a server only after they agree to its cost, and offer to remove it when the experiment is done.
- The user picks it when creating the environment: "Runs in", then "Your cloud". Check `ready` again.

## Decide

- **Better:** it meets the goal, and no working case broke.
- **Trade-off:** it improves the goal but costs more, is slower or breaks something. Show both sides and let the user choose.
- **Not proven:** too few cases, unfinished grading or failed runs. Say so. A failed grader is not a failing answer.

Say how many cases are behind every result. A few cases show that a fix works on them, not how often it works.

## Actions

| Need | Action | CLI |
|---|---|---|
| List all | `get_api_v1_public_experiments` | `experiments list` |
| Read one your app ran | `get_api_v1_public_local_experiments_experimentId` | `experiments get` |
| Read a sandbox one | `get_api_v1_public_sandbox_experiments_experimentId`, and its `_status` and `_report` | `experiments get --sandbox goal`, `status` or `report` |
| Create, add a round, save setup or decision | `post_api_v1_public_local_experiments`, and its `_experimentId_rounds` and `_experimentId_checkpoints` | `experiments create`, `round`, `checkpoint` |
| Follow or end a run | `get_api_v1_public_runs_runId`, `post_api_v1_public_runs_runId_complete`, `post_api_v1_public_runs_runId_cancel` | `experiments run-status`, `run-end` |
| Compare, grade again, pass or fail for CI | `get_api_v1_public_runs_runId_comparison`, `post_api_v1_public_runs_runId_regrade`, `post_api_v1_public_runs_runId_gate` | `experiments compare`, `regrade`, `gate` |
| Can it run, and where | `get_api_v1_public_sandbox_environments` | `experiments ready` |
| Add a runner | CLI only | `experiments add-runner` |
| Start, or pause, resume and stop | `post_api_v1_public_sandbox_environments_environmentId_experiments`, `post_api_v1_public_sandbox_experiments_experimentId_control` | `experiments start`, `control` |
| Answer its goal check or test | `post_api_v1_public_sandbox_experiments_experimentId_goal_check`, `post_api_v1_public_sandbox_experiments_experimentId_test_decision` | `experiments decide` |
| Work on it yourself | `post_api_v1_public_sandbox_experiments_experimentId_` with `contract_validate`, `contract`, `baseline`, `candidates`, `finalize` | `experiments contract`, `baseline`, `submit`, `finalize` |
| Code of each attempt, pull request, delete | `get_api_v1_public_sandbox_experiments_experimentId_rounds_round_changes`, `post_api_v1_public_sandbox_experiments_experimentId_pull_request`, `delete_api_v1_public_sandbox_experiments_experimentId` | `experiments changes`, `pr`, `delete` |

## Next

After the fix ships, check that the [incident](../incidents/SKILL.md) or [detection](../detections/SKILL.md) that started this goes quiet.
