# Prompts, Datasets, Evaluators & Evals (`neatlogs-cli@0.4.0`)

Use this reference to inspect managed prompts, version diffs, datasets, evaluators, and evaluation runs via shipped `neatlogs-cli@0.4.0` commands.

## 1. Prompts & Version History

Requires `configuration:read` (and `configuration:write` plus `--dry-run` preview for explicitly authorized edits):

| Task | Shipped `0.4.0` command | Key flags |
| --- | --- | --- |
| List prompts | `neatlogs prompts list --limit 25 --json` | `--name`, `--label`, `--source`, `--cursor`, `--all --max-items` |
| Read prompt | `neatlogs prompts get <prompt-id> --json` | Current prompt content, config & metadata |
| Version history | `neatlogs prompts history <prompt-id> --limit 25 --json` | Cursor-paginated revision list (`--all --max-items`) |
| Changelog | `neatlogs prompts changelog <prompt-id> --limit 25 --json` | Audit trail of prompt edits |
| Diff / compare versions | `neatlogs prompts diff <from-id> <to-id> --json` / `prompts compare --body-stdin --json` | Line-level diff or structured prompt comparison |
| Labels & tags | `neatlogs prompts labels <prompt-id>` / `prompts tags <prompt-id>` | Promotion labels (`prod`, `staging`) & tags |

```bash
BASE=(neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT")

"${BASE[@]}" prompts list --name 'support-copilot' --json
"${BASE[@]}" prompts history '<prompt-id>' --limit 10 --json
"${BASE[@]}" prompts diff '<v1-prompt-id>' '<v2-prompt-id>' --json
```

## 2. Datasets Readback & Curation

Requires `evaluation:read` (plus `evaluation:write` for mutations):

| Task | Shipped `0.4.0` command | Key flags |
| --- | --- | --- |
| List datasets | `neatlogs datasets list --json` | `--before <uuid>` cursor pagination |
| Dataset & versions | `neatlogs datasets get <dataset-id> --json` | Optional `--version-id <id>` to pin an immutable version |
| List cases | `neatlogs datasets cases <dataset-id> --version-id <ver> --limit 50 --json` | `--offset`, `--limit`; single case via `datasets case <dataset-id> <case-id>` |
| Build / retry capture | `neatlogs datasets from-traces --body-stdin --idempotency-key <uuid>` | Curate golden cases; recover failed captures via `datasets retry-capture` |
| Append traces | `neatlogs datasets add-traces <dataset-id> --base-version-id <ver> --body-stdin` | Produces a new version without mutating prior versions |

Always pin `--version-id` when comparing baseline vs. candidate runs so dataset edits never skew results.

## 3. Evaluations & Evaluators (`evals` / `evaluators`)

In `neatlogs-cli@0.4.0`, evaluation commands live under **`evals`** and **`evaluators`** (plus `traces evaluations <trace-id>` for trace-level scores):

| Task | Shipped `0.4.0` command | Key flags |
| --- | --- | --- |
| List evaluations | `neatlogs evals list --limit 25 --json` | `--status`, `--cursor`, `--all --max-items` |
| Evaluation detail / stats | `neatlogs evals get <evaluation-id> --json` | `evals stats --period <period>` |
| Batches & responses | `neatlogs evals batches list <evaluation-id> --json` | `evals batches summary <eval-id> <batch-id>`, `evals responses <eval-id>` |
| Run local eval task | `neatlogs evals run <task-file> --dataset <id> --label <label> --version-id <ver> --json` | Required `--dataset` and `--label`; optional `--case`, `--trials`, `--evaluator-id`, `--form-version-id`, `--gate`, `--baseline`, `--trace-evidence`, `--state <file> --resume` |
| Check run & gates | `neatlogs evals status <run-id> --json` | `evals gates <run-id> --gate <rule> --baseline <ref>` (exit `1` on gate failure, **`13` `EvalIncomplete`** if incomplete) |
| Compare two runs | `neatlogs evals compare <baseline-run> <candidate-run> --json` | `--new-failures-only` surfaces regressions fast |
| Trace-level evals | `neatlogs traces evaluations <trace-id> --json` | Lists evaluations attached to a specific trace |
| List / inspect evaluators | `neatlogs evaluators list --json` / `evaluators get <evaluator-id>` | `--type`, `--include-archived` |
| Preview / validate grader | `neatlogs evaluators preview --request-stdin --explanations --json` | `evaluators validate-code --request-stdin`, `evaluators run <id> --request-stdin` |

## 4. Verification Discipline & Exit Code `13`

- Separate **execution/grader errors** from **quality failures**: a crashed evaluator or exit **`13` (`EvalIncomplete` / `EVAL_RUN_INCOMPLETE`)** is not a quality score. (Only set `NEATLOGS_CLI_COMPAT_EXIT_CODES=0.3` if a legacy CI script still expects `0.3.0`'s overloaded exit `4`.)
- Verify pinned `datasetVersionId`, case selection, trial count, and evaluator IDs match across baseline and candidate before citing `evals compare`.
- Never log secrets or raw customer payloads into eval `--state` resume files; use sanitized synthetic fixtures for CI evaluation gates.
