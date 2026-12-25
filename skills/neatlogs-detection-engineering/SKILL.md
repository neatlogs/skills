---
name: neatlogs-detection-engineering
description: Use when authoring, validating, backtesting, calibrating, or wiring alerts for NeatLogs detections through neatlogs-cli@0.4.0. Covers detections list/preview/validate/create/backfill/compare, alerts fire-evidence and dry-run testing, global --dry-run, precision and recall calibration, and synthetic adversarial fixture discipline.
---

# NeatLogs Detection Engineering (`neatlogs-cli@0.4.0`)

Use this skill to design, validate, backtest, calibrate, and wire alerts for NeatLogs detections through shipped **`neatlogs-cli@0.4.0`** commands—maximizing signal-to-noise ratio before turning on live alert delivery.

## 1. Auth, Scopes & Safety Rules

- Verify standalone **`neatlogs-cli@0.4.0`** (`command -v neatlogs && neatlogs --version` or `npx neatlogs-cli@0.4.0 --version`) and host reachability (`neatlogs --host "$NEATLOGS_CLI_HOST" ping`) against the **dashboard/app origin** (`https://app.neatlogs.com`, `https://eu.app.neatlogs.com`, `https://staging.neatlogs.com`, or `https://dev.neatlogs.com`).
- Pass explicit `--credential-source profile --profile "$NEATLOGS_CLI_PROFILE"` (keychain OAuth) or `--credential-source token` (`NEATLOGS_TOKEN`). **Never use `nli_*` / `NEATLOGS_API_KEY` for CLI reads** (`0.4.0` fails fast locally with exit `3`, `0` wire bytes), and never pass tokens or keys in CLI flag arguments.
- **Required scopes:** `context:read observability:read configuration:read` for reads/previews/validation; add `configuration:write` **only** when the user explicitly authorizes creating, editing, backfilling, or enabling detections or alert rules. Preview mutations offline with global `--dry-run`, confirm with the user, and pass `--idempotency-key <uuid>`. Check active scopes with project-scoped `whoami --json`.
- **Synthetic fixtures first:** author and validate rule logic against synthetic positive and adversarial negative fixtures before running backfills on historical traces; never copy raw customer PII into rule descriptions or repo fixtures.

## 2. Detection Authoring & Validation Workflow (`0.4.0`)

Always validate and preview before creating or enabling a rule:

```bash
BASE=(neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT")

# 1. Inspect existing detections & groups to avoid duplicates
"${BASE[@]}" detections list --limit 50 --json

# 2. Search schemas offline (note: neatlogs schema show leaves $ref components unexpanded)
neatlogs schema search detections

# 3. Validate rule syntax / code detections before saving
"${BASE[@]}" detections trace-rules validate --request-stdin --json < rule-spec.json
"${BASE[@]}" detections code validate --request-stdin --json < code-spec.json

# 4. Preview against sample traces without creating or mutating live rules
"${BASE[@]}" detections preview --request-stdin --json < preview-req.json

# 5. Preview request offline (--dry-run), confirm, then create inactive first
# Set "isActive": false inside detection.json — never combine --inactive with --body-stdin (exits 2)
"${BASE[@]}" --dry-run detections create --body-stdin \
  --idempotency-key '<uuid>' --json < detection.json
# Flag-based alternative without --body-stdin:
# "${BASE[@]}" detections create --group '<group-uuid>' --name '<name>' \
#   --type trace_rules --config '<json>' --inactive --idempotency-key '<uuid>' --json

# 6. Evaluate on specific known-good and known-bad traces (--mode evaluate|inspect is required)
"${BASE[@]}" detections trace '<detection-id>' --trace-id '<trace-id>' --mode evaluate --json
```

Because `neatlogs schema show` leaves `$ref` components unexpanded, use this valid `trace-rules.v1` JSON body for `detections trace-rules validate --request-stdin`:

```json
{"rule":{"schema_version":"trace-rules.v1","combine":"all","rows":[{"kind":"match","span":{"tests":[{"field":"error","op":"contains","value":"Timeout"}]},"quantifier":{"kind":"at_least","count":1}}]}}
```

## 3. Backtesting, Calibration & Alert Dry-Run

1. **Backfill before enabling alerts:** run a bounded historical backfill (`detections backfill <detection-id> --body-stdin --confirm <detection-id> --idempotency-key <uuid>`) and monitor via `detections backfills get <detection-id> <job-id>`.
2. **Audit precision & recall:** inspect `detections results <detection-id>`, `detections hits <detection-id>`, `detections trends <detection-id>`, and `detections compare`. Review both hit traces (`traces context <trace-id> --wait --json`) and non-hit failing traces to catch false positives and false negatives.
3. **Wire alerts dry-run first:** preview `alerts create` with global `--dry-run`, get approval, then **always** verify with **`alerts test <alert-rule-id> --mode dry-run --idempotency-key <uuid> --json`** before ever using `--mode deliver` or enabling live notifications. Inspect fired alert traces via `alerts fire-evidence <event-id> --max-traces 10 --json`.
4. **Honest disposition:** report rule creation, validation, backfill execution, and findings separately—zero hits does **not** prove a detection executed cleanly unless backfill/run status completed.

Load [the detection rules, calibration & alert wiring guide](references/detection-rules-and-calibration.md) for rule-type selection, precision/recall discipline, synthetic adversarial testing, and alert cooldown hygiene.
