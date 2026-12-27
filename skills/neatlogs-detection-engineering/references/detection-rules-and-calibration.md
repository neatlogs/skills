# Detection Rules, Calibration & Alert Wiring (`neatlogs-cli@0.4.0`)

Use this reference to pick the right detection type, calibrate thresholds honestly, test with synthetic adversarial cases, and wire non-noisy alerts using shipped `neatlogs-cli@0.4.0` commands.

## 1. Choosing the Right Detection Mechanism

Prefer the simplest deterministic mechanism that catches the failure mode reliably:

| Detection kind | Best for | Validation command (`0.4.0`) | Failure risks |
| --- | --- | --- | --- |
| **Trace rules** (deterministic filters/thresholds) | Missing `TOOL`/`RETRIEVER` spans, error status spikes, step/token/latency ceilings, repeated tool loops | `neatlogs detections trace-rules validate --request-stdin --json` | Too-tight latency/token thresholds causing alert fatigue |
| **Code detections** (deterministic script checks) | Structural JSON validation, banned substring/secret-pattern checks, invariant verification across spans | `neatlogs detections code validate --request-stdin --json` | Unhandled null span fields crashing evaluation |
| **LLM / Classifier detections** (semantic judge) | Hallucination, policy drift, tone violations, groundedness against retrieved docs | `neatlogs detections preview --request-stdin --json` | Prompt ambiguity, judge variance, higher per-trace cost |

## 2. Iterative Authoring & Backtest Loop

1. **Define exact scope:** narrow `--run-on` to the target low-cardinality `workflowName` (`2–25`/project) so unrelated workflows do not dilute hit rates or inflate judge cost.
2. **Draft & revise safely:** use `detections authoring prepare --request-stdin`, `detections authoring show --draft-id <id>`, `detections authoring revise --draft-id <id> --request-stdin`, and `detections authoring retest --draft-id <id> --request-stdin` (or `detections preview --request-stdin`) before committing with all 4 required flags: `detections authoring commit --draft-id <id> --revision <number> --fingerprint <hash> --approval-fingerprint <hash>` (add optional `--confirm <draft-id>` to activate immediately).
3. **Create inactive first:** preview offline with `--dry-run`, get approval, then set `"isActive": false` inside the `--body-stdin` JSON payload (or use flag-based `detections create --group <uuid> --name <name> --type <type> --config '<json>' --inactive`—never mix `--inactive` with `--body-stdin`, which exits `2`). Verify on at least 5 true-positive traces and 5 hard negative traces via `detections trace <detection-id> --trace-id <trace-id> --mode evaluate --json` (use `--mode inspect` to read stored findings).
4. **Run bounded backfill & compare:**
   ```bash
   BASE=(neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
     --credential-source profile --project "$NEATLOGS_CLI_PROJECT")

   "${BASE[@]}" detections backfill '<detection-id>' --body-stdin \
     --confirm '<detection-id>' --idempotency-key '<uuid>' --json < backfill.json
   "${BASE[@]}" detections backfills get '<detection-id>' '<job-id>' --json
   "${BASE[@]}" detections results '<detection-id>' --from '<ts1>' --to '<ts2>' --limit 50 --json
   "${BASE[@]}" detections trends '<detection-id>' --from '<ts1>' --to '<ts2>' --granularity day --json
   "${BASE[@]}" detections compare '<detection-id>' --body-stdin --json < compare.json
   ```
5. **Enable only after calibration:** once precision and recall meet the owner's bar, run `detections enable <detection-id> --idempotency-key <uuid>` (or `detections pause` / `detections disable` if noise spikes).

## 3. Precision, Recall & Synthetic Adversarial Fixtures

- **Never rely on positive examples alone:** construct synthetic **hard negatives** (long benign answers, legitimate multi-tool chains, empty-result retrievals handled gracefully, zero-token provider metadata) and confirm the rule does **not** fire on them.
- **Construct synthetic true positives** (infinite tool retries, missing tool error propagation, ungrounded claims, malformed JSON, secret-shaped placeholders like synthetic `EXAMPLE_TOKEN` strings) and prove the rule fires deterministically.
- **Track both error modes:** sample hits from `detections hits <detection-id>` to estimate false-positive rate (precision), and sample known-bad traces (`traces list --status ERROR`) to check false-negative rate (recall). Report sample size (`n`) alongside any rate—never extrapolate 100% accuracy from 2 traces.
- **Avoid metric gaming:** never broaden filters or lower thresholds solely to reduce alerts without documenting missed failure modes.

## 4. Alert Wiring, Fire Evidence & Dry-Run Discipline

```bash
# Inspect existing rules, recent fire volume & concrete fire evidence first
"${BASE[@]}" alerts list --enabled all --limit 50 --json
"${BASE[@]}" alerts history --start-time '<ts1>' --end-time '<ts2>' --limit 50 --json
"${BASE[@]}" alerts fire-evidence '<event-id>' --max-traces 10 --json

# Preview with global --dry-run, confirm, create, then test with --mode dry-run before live delivery
"${BASE[@]}" --dry-run alerts create --body-stdin --idempotency-key '<uuid>' --json < alert-rule.json
"${BASE[@]}" alerts test '<alert-rule-id>' --mode dry-run --idempotency-key '<uuid>' --json

# Correlate fired alert windows with failing traces/hits & audit rule changes after enabling
"${BASE[@]}" traces list --from '<ts1>' --to '<ts2>' --status ERROR --limit 20 --json
"${BASE[@]}" detections hits '<detection-id>' --limit 25 --json
"${BASE[@]}" alerts changes '<alert-rule-id>' --limit 20 --json
```

- Always use `--dry-run` before creating/editing and `--mode dry-run` before `--mode deliver` (live delivery requires explicit user approval).
- Size alert windows, minimum trace counts, and cooldowns to avoid paging on single transient blips.
- Keep `detections update` / `alerts update` idempotent with saved UUID `--idempotency-key` values and verify rule changes via `alerts changes <alert-rule-id>`.
