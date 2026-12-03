# Final report

Send the user this report at the end, in plain text. Use Neatlogs' numbers exactly; never round a "Better, not proven" into a win.

Talk to the user in plain words, here and while you work. The CLI, its flags, JSON fields and error codes keep their names; only what you say changes:

| JSON / CLI | Say |
|---|---|
| held-out cases (`heldOut`) | hidden cases: the proof, which you never see |
| working cases | practice cases: the ones you use to try changes |
| expected value | correct answer |
| grader | answer check |
| judge, calibration | AI check, "AI check tested on examples" |
| contract | test |
| frozen | locked |
| baseline, original, A | your agent today |
| candidate, B | idea |
| finalize | proof |
| `not_confirmed` | Better, not proven: the fix didn't clearly beat your agent on the hidden cases |
| 95% interval lo to hi | likely between lo and hi points (whole points) |
| evidence pack, digest | proof report, report ID |
| production traces | real conversations |
| controls | cases that already work |
| hardcoding refusal | answer copied into the code |
| refused | rejected, with the reason |

```
Verdict: Proven | Better, not proven | Stopped (budget/time/no progress)
Goal: <goal>

Hidden cases (I never saw these): your agent today <a>/<n> → idea <b>/<n> · <+pts>, likely between <lo> and <hi> points · <k> reruns
Practice cases: your agent today <a>/<n> → idea <b>/<n> · broke: <none | list>
Detection "<name>": <before> → <after>
Cost per case: <before> → <after> · p90 latency: <before> → <after>
Repository checks: <pass | failures> · answers copied into the code: <none | findings>

What changed: <one or two sentences, root cause and fix>
Test: <n> cases (<m> from real conversations, <c> that already work), answer checks: <list>, AI check tested on examples: passed <tpr> of good answers, failed <tnr> of wrong ones | no AI check
Limitations: <anything missing, flaky or untested, plus any capability that was disabled (e.g. code detections, detection preview); "none" only if true>

Pull request: <url> | Local folder: no pull request; proof report ID <digest> · Proof report: <url>
```

Numbers come from the `finalize --wait` output or `sandbox status` (`.data.verdict`, `.data.baseline`, the candidate's `fixes`/`breaks`/`costPerCaseUsd`/`p90LatencyMs`) and `sandbox report`. Round the likely range to whole points. Missing measurements are "not measured", never zero.

If no pull request was opened, say why (local-folder agent, or not `goal_met`) and what the user can do next; for a local folder the fix is already in their folder.
