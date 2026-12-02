# Test setup: dataset, graders, judge, detection, contract

Contents: Dataset (4 bulk steps) · Field graders · Judge (only if needed) · Detection · The contract · Common refusals

`/tmp/nl` is the wrapper from SKILL.md. `uuid` below means a fresh lowercase UUID: `uuidgen | tr A-Z a-z`.

## Dataset (4 bulk steps)

All contract cases must come from **one dataset version**. Start from real traces: one `from-traces` call with the failing traces plus traces the agent already handles correctly (your controls), both from `ctx.json` `.traces[]`. Invent cases (from the goal and the agent's code) only to fill gaps: too few traces, too few failing cases for a proof, or goal areas no trace covers. Zero traces is allowed. 20–40 cases is enough.

**1. Capture traces into a dataset** (asynchronous; there is no synchronous variant)

```bash
echo '{"name":"refund-escalation-sandbox","traceIds":["tr_8a1","tr_9c4","…"]}' \
  | /tmp/nl datasets from-traces --body-stdin
# → .data = {"captureId":"…","datasetId":"…","state":"queued"}
/tmp/nl datasets captures get <captureId>
# repeat (every ~5 s) until .data.job.state == "completed"; then .data.job.datasetVersionId is the version.
# "failed" or failedCount > 0: read .data.failures[].error and drop those trace ids.
```

The case input is the trace's input; a JSON-string input is parsed. Each case input must end up a JSON object (the `dataset` check names cases that are not).

**2. Map traces to case ids in one call** (never one `datasets case` per case)

```bash
/tmp/nl datasets cases <datasetId> --version-id <versionId> --limit 100 > cases-list.json
# .data.cases[] = {caseId, displayName, inputPreview, source:{kind, traceId}}
```

**3. Set all expected values in one call**

Write values from the source of truth (policy, spec, the user), never from the agent's current output. `sandbox cases expect` marks every value `verified` / `ai` itself; send only `value` (and optional `answers`) per case, nothing else.

```bash
cat > expected.json <<'EOF'
{"<caseId-1>": {"value": {"decision": {"needs_human": true}}},
 "<caseId-2>": {"value": {"decision": {"needs_human": false}}}}
EOF
# or: [{"caseId":"<caseId>","expected":{"value":{…}}}, …]
/tmp/nl sandbox cases expect --dataset <datasetId> --version-id <versionId> --body-stdin < expected.json
# → {"datasetId","datasetVersionId","changed"}   ← this datasetVersionId goes into the contract (no .data envelope)
```

Case ids not in that version fail with `DATASET_CASES_NOT_IN_VERSION` and nothing is published. To retry safely pass the same `--idempotency-key <uuid>`. To drop unusable cases, leave them out of the contract's `caseIds`.

**4.** Use the new `datasetVersionId` and the `caseId`s as the contract's `datasetVersionId` and `caseIds`.

Hand-written cases instead (only when traces lack coverage): create the whole set in one `datasets create` call with expected values already in it, then step 2 for the case ids (step 3 is not needed). Never include `caseId`/`revisionId`, and never copy case ids from another dataset:

```bash
cat > cases.json <<'EOF'
{"name":"refund-escalation-sandbox","idempotencyKey":"<uuid>","cases":[
  {"input":{"ticket":"I was charged twice for order 1182"},
   "expected":{"value":{"decision":{"needs_human":false}},"status":"verified","source":"human"},
   "metadata":{"name":"Duplicate charge, no escalation"}}
]}
EOF
/tmp/nl datasets create --body-stdin < cases.json      # → .data = {"datasetId","versionId"}
```

Limits: 500 cases and 64 KiB per request.

Fallback for step 3 (only if `sandbox cases expect` is unavailable): `datasets publish-edits <datasetId> --body-stdin` with `{"baseVersionId","idempotencyKey":"<uuid>","expectedChanges":[{"caseId","revisionId","expected":{"value":…,"status":"verified","source":"human"}}]}` (`revisionId` from `datasets cases`); it returns `.data.versionId`.

Case rules the checks enforce:

- 20–90 cases. Trace share never blocks: `cases_from_traces` always passes and reports an evidence label: Strong (≥ 40% of cases from real traces), Medium (some), Synthetic (none; suggest the user turn on tracing).
- At least one `control` category with **3 or more** cases (inputs whose correct behavior must not change).
- No duplicates: inputs are compared after normalisation (lowercased, punctuation and key structure stripped), so `{"a.b":"x"}` and `{"a":{"b":"x"}}`, or two inputs that differ only in case or punctuation, collide.
- No case text in editable files (`leak`): any case may be held out.

## Field graders

`{"field":"<dotted path>","equals":"expected"}` is the only grader form; `equals` is always the literal string `"expected"`. For each case Neatlogs reads `field` from the case's expected value and from the agent's output (a dotted path into the output object) and requires deep-equal values, so types matter (`true` is not `"true"`).

```json
"graders": [{"field":"decision.needs_human","equals":"expected"}, {"field":"decision.category","equals":"expected"}]
```

A case only needs the grader fields that apply to it: cases may expect different fields (one tool returns `total`, another `eta`), and each case is graded on the fields its expected value has. A case with none of the grader fields fails the `graders` check (unless a judge grades it). There are no format, regex or tool-call graders; put such checks in the expected fields or a judge. Cost and latency are measured by Neatlogs. With graders only (`"judges": []`, `"calibration": []`) there is no calibration step.

## Judge (only for judgment calls)

One binary judge per judgment failure mode: Pass/Fail definitions, three Pass and three Fail examples from working cases, a short critique before the verdict, no scales. Do not create one: the API refuses `evals form set` on an AI evaluation. Reuse an AI evaluation the project already has (`/tmp/nl evals list`), otherwise stay with field graders. The contract lists `{"evaluationVersionId","evaluatorId"}` (all judges from one evaluation version, at most 3).

Calibration: per judge at least 20 labels with at least 8 `Fail`, each `{"evaluatorId","caseId","output":{…},"label":"Pass"|"Fail"}`. Neatlogs adds up to 10 generated wrong outputs; the judge needs at least 90% agreement on Pass labels and 90% on wrong outputs. If it fails, fix the rubric, not the labels.

## Detection

List 1–5 detections that are active when you submit. Fastest: reuse one from `ctx.json` `.detections[]` (`lifecycleStatus` active; `activeAlertCount` shows it fires). Only if that section is in `.errors[]`: `/tmp/nl detections list --status active --search <word>`. Otherwise create a regex or conditional detection that flags the failure in production traces:

```bash
/tmp/nl groups list            # pick .data.groups[].id (or: groups create --name "Sandbox")
cat > detection.json <<'EOF'
{"displayName":"Refund approved without escalation","groupId":"<groupId>","type":"regex",
 "config":{"output_pattern":"refund (approved|issued)","input_pattern":null,"operator":"OR","case_sensitive":false},
 "runOn":{"frequency":"trace"},"isActive":true}
EOF
/tmp/nl detections create --body-stdin < detection.json     # → .data.id
```

Other types: `conditional` (`config.conditions[] = {field, operator, value}`, `logic` `AND`/`OR`), `classifier` (`config.classifier_slug`: `jailbreaking`, `nsfw`, `hate`, `refusals`), `pii`. Code detections and `detections preview` use optional compute (`operationGate: tier-c-compute`) and may return `NOT_FOUND_OR_OPERATION_DISABLED`: that is not a blocker; use a non-code detection, skip the preview, and note it under Limitations.

## The contract

```json
{
  "datasetVersionId": "<datasetVersionId from sandbox cases expect>",
  "caseIds": ["<caseId>", "…"],
  "categories": [
    {"name": "Escalation flag parsed from free text", "kind": "failure", "caseIds": ["…"]},
    {"name": "Routine refunds stay unescalated", "kind": "control", "caseIds": ["…", "…", "…"]}
  ],
  "graders": [{"field": "decision.needs_human", "equals": "expected"}],
  "judges": [],
  "calibration": [],
  "detections": [{"id": "<detection id>"}],
  "successCriteria": {"passRate": 0.9, "maxCostRatio": null, "maxP90LatencyMs": null}
}
```

- Copy `successCriteria` exactly from `ctx.json` `.show.successCriteria` (or `/tmp/nl sandbox show` `.data.successCriteria`).
- Limits: 20–90 unique `caseIds`; 1–12 categories, every category case id also in `caseIds`; graders ≤ 20, judges ≤ 3, at least one of either; calibration ≤ 200; detections 1–5.
- `/tmp/nl sandbox contract validate --body-stdin < contract.json` until `.data.ok` is true (free, unlimited).
- Then, in the background, `/tmp/nl sandbox contract submit --body-stdin --start-baseline --wait < contract.json`, and write the fix while it runs. Neatlogs starts the baseline the moment it accepts; the command returns once the baseline is measured (prints `show`, `.data.phase: "candidates"`). Do not call `sandbox baseline` afterwards (it returns `CONTRACT_FROZEN`, harmless). Refused: it prints the contract with its `checks[]` and exits with `SANDBOX_CONTRACT_REFUSED` naming the failed checks; fix exactly what each says, validate until ok, resubmit. Only 5 submissions per experiment (`CONTRACT_REFUSED` means that cap is used up).
- On acceptance Neatlogs seals held-out cases from your set and adds fresh production traces you never see.

## Common refusals

| Check | Fix |
|---|---|
| `dataset` | Case ids not in that version, a non-object input, or an expected value that is not `verified`: set them with `sandbox cases expect` and use its new `datasetVersionId`. |
| `case_count` | 20–90 cases. |
| `cases_from_traces` | Never refuses; read its evidence label (Strong / Medium / Synthetic). |
| `controls` | Add a `control` category with at least 3 cases. |
| `duplicates` | Remove inputs that collide after normalisation. |
| `leak` | Remove case text from the editable files. |
| `graders` | A case has none of the grader fields: set an expected value for one or change the fields. |
| `calibration_labels` / `calibration` | Add labels (20, 8 Fail) / tighten the rubric. |
| `detections` | Missing, inactive or another project's detection: activate or replace it. |
