---
name: experiments
description: Prove that a change to an AI app is better before shipping it, with NeatLogs experiments. Use when the user wants to compare two prompts, models or versions, check that a fix works and breaks nothing else, run a regression test or CI gate on an AI app, or have NeatLogs test a fix in a sandbox and open a pull request.
---

# NeatLogs experiments

An experiment runs the current app (A) and a changed one (B) on the same cases, with the same checks. On this machine, the user's app produces the answers and NeatLogs grades them. Follow [product actions](../setup/references/product-actions.md).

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

More detail on source capture, retries and saving rounds is in [local testing](../neatlogs-local-testing/SKILL.md). It describes the older CLI, so take the method from there and the commands from this page.

## Or in a NeatLogs sandbox

List the environments first. If the project has none, the user sets one up on the website, because it needs their repository and secrets. Starting an experiment spends money up to its budget, so show the goal and budget and get a yes. NeatLogs then proposes a goal check and a test: show both and pass on the user's decision. To work on an existing experiment, read its goal, the files you may change, and its limits. Check the test contract before you submit it, measure the original app, then submit candidates. `finalize` uses the held-out cases, and that works only once, so pick the candidate first. Opening the pull request needs a separate yes.

## Decide

- **Better:** it meets the goal, and no working case broke.
- **Trade-off:** it improves the goal but costs more, is slower or breaks something. Show both sides and let the user choose.
- **Not proven:** too few cases, unfinished grading or failed runs. Say so. A failed grader is not a failing answer.

Quote the number of cases behind every result. A few cases can show that a fix works on them, not how often it works.

## Actions

| Need | Action | CLI |
|---|---|---|
| List or read experiments | `get_api_v1_public_local_experiments`, `get_api_v1_public_local_experiments_experimentId` | `experiments list`, `experiments get` |
| Create an experiment | `post_api_v1_public_local_experiments` | `experiments create` |
| Add a round | `post_api_v1_public_local_experiments_experimentId_rounds` | `experiments round` |
| Save setup or decision | `post_api_v1_public_local_experiments_experimentId_checkpoints` | `experiments checkpoint` |
| Follow a run | `get_api_v1_public_runs_runId` | `experiments run-status` |
| Compare with a baseline | `get_api_v1_public_runs_runId_comparison` | `experiments compare` |
| Grade again | `post_api_v1_public_runs_runId_regrade` | `experiments regrade` |
| Pass or fail for CI | `post_api_v1_public_runs_runId_gate` | `experiments gate` |
| Environments, and starting an experiment | `get_api_v1_public_sandbox_environments`, `post_api_v1_public_sandbox_environments_environmentId_experiments` | `experiments environments`, `experiments start` |
| Pause, resume or stop | `post_api_v1_public_sandbox_experiments_experimentId_control` | `experiments pause`, `experiments resume`, `experiments stop` |
| Decide on the goal check and the test | `post_api_v1_public_sandbox_experiments_experimentId_goal_check`, `post_api_v1_public_sandbox_experiments_experimentId_test_decision` | `experiments decide-goal`, `experiments decide-test` |
| Code each attempt ran | `get_api_v1_public_sandbox_experiments_experimentId_rounds_round_changes` | `experiments changes` |
| Delete one | `delete_api_v1_public_sandbox_experiments_experimentId` | `experiments delete` |
| Read a sandbox experiment | `get_api_v1_public_sandbox_experiments_experimentId`, `get_api_v1_public_sandbox_experiments_experimentId_status` | `experiments sandbox`, `experiments sandbox-status` |
| Check or submit the contract | `post_api_v1_public_sandbox_experiments_experimentId_contract_validate`, `post_api_v1_public_sandbox_experiments_experimentId_contract` | `experiments contract` |
| Measure the original | `post_api_v1_public_sandbox_experiments_experimentId_baseline` | `experiments baseline` |
| Submit a candidate | `post_api_v1_public_sandbox_experiments_experimentId_candidates` | `experiments submit` |
| Final test, evidence, pull request | `post_api_v1_public_sandbox_experiments_experimentId_finalize`, `get_api_v1_public_sandbox_experiments_experimentId_report`, `post_api_v1_public_sandbox_experiments_experimentId_pull_request` | `experiments finalize`, `experiments report`, `experiments pr` |

## Next

After the fix ships, check that the [incident](../incidents/SKILL.md) or [detection](../detections/SKILL.md) that started this goes quiet.
