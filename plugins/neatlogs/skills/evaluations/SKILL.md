---
name: evaluations
description: Judge the quality of an AI app's answers in NeatLogs, with AI or code evaluators or with human reviewers. Use when the user asks whether answers are good, wants a first quality check or does not know what to measure, wants to score traces, build or test an LLM judge, set up a review form for teammates, or read evaluation scores and reports.
---

# NeatLogs evaluations

Follow [product actions](../setup/references/product-actions.md). Two different things share this name:

- An **evaluator** is a judge, AI or code, that scores a trace or span.
- An **evaluation** is a review of many traces using a form, by people, AI evaluators or both.

Use an evaluator to score a few traces now. Use an evaluation for a set of traces, for future traffic, or when people must review. To compare two versions of the app, use an [experiment](../experiments/SKILL.md).

## Get a first check working

Use this when the project has no evaluator that fits, or the user does not know what to measure. Do the reading and the proposal yourself. The user should only have to answer "is this one good or bad?" and say yes.

1. **Read real answers.** List recent traces of one workflow and read the input and final answer of about 20, or all of them if there are fewer. With no traces, run [setup](../setup/SKILL.md) first.
2. **Name what goes wrong.** Write one line per bad answer, then group them. Choose the group that hurts the user most, not a general quality such as "helpfulness". If every answer looks fine, choose the promise that would hurt most if broken, and say you saw no failure.
3. **Show the user one good and one bad answer** with links, and ask if they agree. Their answer defines the check. With no bad one, agree on an invented example and say it is invented.
4. **Write one pass-or-fail check.** Use code when a rule can decide it: valid JSON, a required phrase, a number that must match. Code is free and gives the same answer every time. Use an AI judge only when it takes reading to decide.
5. **Try it on those two answers.** It must pass the good one and fail the bad one. Then score a few more and show the results with links.

A code check is a file with one function. It returns each question's key, which is the `--pass-fail` label in lower case with underscores:

```python
def evaluate(item):
    output = str(item.get("output") or "")
    return {"names_a_time_limit": "business days" in output}
```

```sh
neatlogs evaluators preview --code check.py --pass-fail "Names a time limit" --trace <trace-id>
neatlogs evaluators create --name "Names a time limit" --code check.py --pass-fail "Names a time limit"
```

For an AI judge, write what passes, what fails, and one example of each, taken from step 3. Ask one question per field. Avoid 1–10 scores: nobody can say what separates a 6 from a 7.

Then stop and show the result. Add a second check only for another problem you actually saw.

## Who runs what

- **A check on traces:** NeatLogs runs it. Nothing runs on the user's machine.
- **An [experiment](../experiments/SKILL.md):** the user's app produces the answers on their machine, and NeatLogs grades them.
- **Every new trace, automatically:** a [detection](../detections/SKILL.md), or an evaluation with `traceSource: future`. An evaluator alone scores only the traces you give it.

## Trust an AI judge

Before anyone relies on its scores, have the user mark about 20 answers as pass or fail, with both kinds present, without seeing the judge's result. Run the judge on the same ones. Report how many bad answers it caught and how many good ones it passed, as two numbers. One average hides a judge that passes everything. Fix the instructions where they differ, then check on answers you did not use for fixing.

## Score with an evaluator

1. List the evaluators and reuse one that measures the same thing.
2. Preview a new or changed one on a known good and a known bad trace. An AI preview uses credits, so show those two traces and get a yes before the first one. If it gets either wrong, fix the instructions before saving.
3. Create it, then start a run with a trace ID, and a span ID to judge one step.
4. Read the run until `status` is `succeeded`, `failed` or `cancelled` (`evaluators run` has no `--wait` flag — poll with `evaluators run-status`). Report the score with its reasoning. A failed run is not a failing score.

Every AI evaluator preview, test and run uses credits, including the first. Before it, confirm which traces, how many, and that credits are used. A code evaluator uses none.

**Credentials:** `evaluators preview`, `evaluators validate-code`, `evaluators create`/`update`, and `evals` authoring routes require a user OAuth Bearer token (`--credential-source profile` from `neatlogs auth login` / `nloa_*`); service-account `nlsa_*` tokens fail locally with exit `4` (`UNSUPPORTED_CREDENTIAL`) even when `whoami` lists `evaluation:write`.

## Run an evaluation

1. **Create a draft.** `traceSource: existing` reviews traces you choose. `future` samples new traffic and also needs a schedule or an end date.
2. **Set the form.** Ask only what the reader of the results will act on.
3. **Choose the traces.** For existing ones, preview the additions, then add them using the returned `previewHash`.
4. **Add reviewers:** members, guests or AI evaluators.
5. **Activate it.** This assigns work and can message reviewers. Show who is notified, how, how many items and the deadline, and get a yes first.
6. **Read progress, then responses.** Report how many of the expected reviews are in before you quote a result.

## Actions

| Need | Action | CLI |
|---|---|---|
| List or read evaluators | `get_api_v1_public_evaluators`, `get_api_v1_public_evaluators_evaluatorId` | `evaluators list`, `evaluators get` |
| Preview an evaluator | `post_api_v1_public_evaluators_preview` | `evaluators preview` |
| Create or change an evaluator | `post_api_v1_public_evaluators`, `patch_api_v1_public_evaluators_evaluatorId` | `evaluators create`, `evaluators update` |
| Score a trace | `post_api_v1_public_evaluators_evaluatorId_runs` | `evaluators run` |
| Read the score | `get_api_v1_public_evaluators_evaluatorId_runs_runId` | `evaluators run-status` |
| List or read evaluations | `get_api_v1_public_evaluations`, `get_api_v1_public_evaluations_evaluationId` | `evals list`, `evals get` |
| Create a draft | `post_api_v1_public_evaluations` | `evals create` |
| Set the form | `put_api_v1_public_evaluations_evaluationId_form` | `evals form set` |
| Preview, then add traces | `post_api_v1_public_evaluations_evaluationId_cohort_preview`, `post_api_v1_public_evaluations_evaluationId_cohort_items_batch_add` | `evals cohort preview`, `evals cohort add` |
| Add members or AI evaluators | `post_api_v1_public_evaluations_evaluationId_reviewers_members`, `post_api_v1_public_evaluations_evaluationId_reviewers_ai` | `evals add-members`, `evals add-ai` |
| Activate | `post_api_v1_public_evaluations_evaluationId_activate` | `evals activate` |
| Progress and responses | `get_api_v1_public_evaluations_evaluationId_progress`, `get_api_v1_public_evaluations_evaluationId_responses` | `evals progress`, `evals responses` |
| Scores already on a trace | `get_api_v1_public_traces_traceId_evaluations` | `traces evaluations` |

Never submit a review on a person's behalf.

## Next

When one failure keeps appearing, offer a [detection](../detections/SKILL.md) so it is caught on every trace.
