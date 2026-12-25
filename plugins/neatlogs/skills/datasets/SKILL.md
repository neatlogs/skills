---
name: datasets
description: Save real runs as test cases in NeatLogs datasets. Use when the user wants to keep failing or good examples, build a regression or test set from traces, import cases, set the expected answers, remove cases, or see what a dataset contains.
---

# NeatLogs datasets

A dataset is a saved set of cases to test an app against. Every change makes a new version, so earlier results stay comparable. Follow [product actions](../setup/references/product-actions.md).

## Build one

1. **Check for an existing one** that covers the same behavior, and add to it.
2. **Choose the cases.** Take failing runs from an [incident](../incidents/SKILL.md) or a [detection](../detections/SKILL.md), and a similar number of runs that worked. A set of failures alone cannot show that a fix broke something else.
3. **Choose what to save.** Save the whole trace to test the app end to end. Save one span to test a single step.
4. **Show the list before saving.** Traces can hold personal data, and a dataset keeps its copy even after the traces expire.
5. **Create it**, then read a few cases to check that the input and output are the ones you meant.
6. **Set expected answers** where the recorded answer was wrong. Ask the user for the right answer, or draft one via `post_api_v1_public_datasets_datasetId_cases_caseId_suggest_expected` (`api --live`, i.e. `neatlogs api <action-id> --live`) and have them check it. Never use the model's own output as the expected answer without their yes.

Saving from traces can run in the background. If the result has a capture ID, read the capture until it completes, and report failed items.

## Actions

| Need | Action | CLI |
|---|---|---|
| List | `get_api_v1_public_datasets` | `datasets list` |
| Read one and its versions | `get_api_v1_public_datasets_datasetId` | `datasets get` |
| List cases (needs `versionId`) | `get_api_v1_public_datasets_datasetId_cases` | `datasets cases <dataset-id> --version-id <version-id>` |
| Read one case in full | `get_api_v1_public_datasets_datasetId_cases_caseId` | `datasets case` |
| Create from traces or spans | `post_api_v1_public_datasets_from_traces` | `datasets from-traces` |
| Create from whole conversations | `post_api_v1_public_datasets_from_sessions` | `api --live` |
| Create from your own cases | `post_api_v1_public_datasets` | `datasets create` |
| Add traces or spans | `post_api_v1_public_datasets_datasetId_traces` | `datasets add-traces` |
| Set expected answers, or remove cases | `post_api_v1_public_datasets_datasetId_versions` | `datasets publish-edits` |
| Follow a capture | `get_api_v1_public_dataset_capture_jobs_jobId` | `datasets captures get` |
| Stop a trace capture | `post_api_v1_public_dataset_capture_jobs_jobId_cancel` | `api --live` |
| Abort an SDK recording | `post_api_v1_public_dataset_capture_jobs_jobId_abort` | `datasets captures abort` |
| Draft an expected answer (AI credits) | `post_api_v1_public_datasets_datasetId_cases_caseId_suggest_expected` | `api --live` |
| Retry failed items | `post_api_v1_public_dataset_captures_captureId_retry` | `datasets retry-capture` |

- Changes start from the version you read. If someone changed the dataset since, read it again before you retry.
- `idempotencyKey` goes in the body. Reuse it when you retry, or the cases can be added twice.
- An empty dataset, or one where every case failed to save, is not ready for an experiment.

## Next

Offer an [experiment](../experiments/SKILL.md) that runs the current app and a fix on this dataset.
