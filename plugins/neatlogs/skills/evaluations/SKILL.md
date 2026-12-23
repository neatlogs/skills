---
name: evaluations
description: Judge the quality of an AI app's answers in NeatLogs, with AI or code evaluators or with human reviewers. Use when the user asks whether answers are good, wants to score traces, build or test an LLM judge, set up a review form for teammates, or read evaluation scores and reports.
---

# NeatLogs evaluations

Follow [product actions](../setup/references/product-actions.md). Two different things share this name:

- An **evaluator** is a judge, AI or code, that scores a trace or span.
- An **evaluation** is a review of many traces using a form, by people, AI evaluators or both.

Use an evaluator to score a few traces now. Use an evaluation for a set of traces, for future traffic, or when people must review. To compare two versions of the app, use an [experiment](../experiments/SKILL.md).

## Score with an evaluator

1. List the evaluators and reuse one that measures the same thing.
2. For a new one, agree on what good and bad mean, using real traces of both. Judge one quality per output field and prefer pass or fail or a few named choices over a 1–10 score. Use code when the check is exact, such as valid JSON.
3. Preview the draft on a known good and a known bad trace. An AI preview uses credits, so show those two traces and get a yes before the first one. If it gets either wrong, fix the instructions before saving.
4. Create it, then start a run with a trace ID, and a span ID to judge one step.
5. Read the run until `status` is `succeeded`, `failed` or `cancelled`. Report the score with its reasoning. A failed run is not a failing score.

Every AI evaluator preview, test and run uses credits, including the first. Before it, confirm which traces, how many, and that credits are used. A code evaluator uses none.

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
| Score a trace | `post_api_v1_public_evaluators_evaluatorId_runs` | `evaluators run --wait` |
| Read the score | `get_api_v1_public_evaluators_evaluatorId_runs_runId` | `evaluators run-status` |
| List or read evaluations | `get_api_v1_public_evaluations`, `get_api_v1_public_evaluations_evaluationId` | `evals list`, `evals get` |
| Create a draft | `post_api_v1_public_evaluations` | `evals create` |
| Set the form | `put_api_v1_public_evaluations_evaluationId_form` | `evals set-form` |
| Preview, then add traces | `post_api_v1_public_evaluations_evaluationId_cohort_preview`, `post_api_v1_public_evaluations_evaluationId_cohort_items_batch_add` | `evals add-traces` |
| Add members or AI evaluators | `post_api_v1_public_evaluations_evaluationId_reviewers_members`, `post_api_v1_public_evaluations_evaluationId_reviewers_ai` | `evals add-reviewers` |
| Activate | `post_api_v1_public_evaluations_evaluationId_activate` | `evals launch` |
| Progress and responses | `get_api_v1_public_evaluations_evaluationId_progress`, `get_api_v1_public_evaluations_evaluationId_responses` | `evals progress`, `evals responses` |
| Scores already on a trace | `get_api_v1_public_traces_traceId_evaluations` | `api run` |

Never submit a review on a person's behalf.

## Next

When one failure keeps appearing, offer a [detection](../detections/SKILL.md) so it is caught on every trace.
