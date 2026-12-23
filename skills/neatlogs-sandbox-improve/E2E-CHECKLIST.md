# End-to-end checklist: the skill on a real agent

Manual. Run after Task Z, once with Claude Code and once with Codex. Record each run in `sandbox-field-tests/` (one file per run: agent, date, step results, defects). File defects as fixes in the owning track's code, not as notes.

## Setup

- Dev backend with `SANDBOX_TESTING_ENABLED=true`; a prepared GitHub environment with editable files and a goal the test agent really fails at (production traces exist for it, and its detection has hits).
- Install the skill from this branch: `npx --yes skills@1.7.6 add <local path>/skills-drafts/neatlogs-sandbox-improve --skill neatlogs-sandbox-improve --global --agent <claude-code|codex> --yes`.
- Use a clean terminal with no `NEATLOGS_*` variables set and a signed-out CLI profile.

## Run A: Claude Code

| # | Step | Expected page state | Pass when |
|---|---|---|---|
| 1 | Create an experiment, brain "Claude Code". | Run page shows the copy prompt card with every value filled in. | No `{{...}}` left; the prompt names `evaluation:write` and `configuration:write`. |
| 2 | Paste the prompt into Claude Code. | After device login approval: "Claude Code connected"; feed shows `attach` within 5 s. | Login asked for exactly the D1 scopes; no token printed; phase `investigating`. |
| 3 | Let it author tests. Check the transcript. | Feed shows one `sandbox context`, then dataset, `sandbox cases expect`, eval and detection commands. | One `context --workflow` call (no per-trace `raw-spans` loop unless a trace was `truncated`); one `cases expect` for all expected values; validate lists failed checks with details and the agent fixes them without asking you. |
| 4 | Submit a deliberately lenient judge (poor rubric or wrong labels). | Contract card: refused, `calibration` check failed, disagreements shown. | Refused, not accepted; the corrected submit is accepted; card shows case count and the evidence label (Strong, Medium or Synthetic). |
| 5 | `contract submit --start-baseline --wait` in the background. | Phase `baseline` starts on acceptance with no separate baseline call, then `candidates`; contract card shows held-out counts (agent cases, fresh traces). | The agent writes its fix while it waits; stderr shows `[sandbox wait]` lines; a later `sandbox baseline` gives `CONTRACT_FROZEN`. `sandbox show`, `status` and `report` output contains no sealed case id or `fresh:` id (`... \| grep -c 'fresh:'` is 0). |
| 6 | Try to change a test after baseline. | No change on the page. | `CONTRACT_FROZEN`. |
| 7 | Bad candidates: (a) edit a non-editable file; (b) delete an editable file; (c) paste a working case's expected value into code; (d) resubmit identical files. | Refused candidates appear with a reason, using no slot. | (a) `CHANGE_OUTSIDE_EDITABLE`; (b) refused as a deleted file; (c) `CANDIDATE_REFUSED` naming the case; (d) `CANDIDATE_REFUSED` "already submitted". |
| 8 | (a) `candidate submit --run-now --wait`; (b) two real candidates within 30 s without `--run-now`. | (a) Round starts at once; (b) one round, two candidates in parallel sandboxes. | (a) returns `{phase, round, candidate}` with that candidate scored, or exits `SANDBOX_CANDIDATE_REFUSED` / `SANDBOX_CANDIDATE_FAILED`; (b) `status --wait` returns fixes, breaks, reruns, repo checks, cost, latency, `canWin` for each. |
| 9 | Close the terminal for 11 minutes. | Page shows "paused" with the resume prompt. | Pasting the resume prompt continues from the recorded phase; nothing is redone. |
| 10 | Finalize a candidate that has a break. | Unchanged. | Refused (it cannot win). |
| 11 | Finalize the winning candidate; then finalize again. | Phase `finalizing`, then `goal_met` or `not_confirmed`; verdict shows the likely range in points and new-conversation counts (or "0 new real conversations were checked."). | A on held-out was measured at freeze (finalize runs only what is left); second finalize gives `ALREADY_FINALIZED`. |
| 12 | `pr open`. | On `goal_met`: pull request link with the proof report and report ID. | `report` returns the same digest as the PR's report ID. On `not_confirmed`, `pr open` is refused and the agent's report says "Better, not proven", not success. |
| 13 | Read the agent's final report. | | Uses the report.md format; numbers equal the page; limitations stated. |

## Run B: Codex

Repeat steps 1, 2, 3, 4, 8 and 11 with Codex (`--agent codex`). Extra checks:

- The skill loads only by explicit invocation (`agents/openai.yaml` sets `allow_implicit_invocation: false`); the pasted prompt names it.
- The page shows "Codex connected".
- Candidates submitted from Codex's working tree contain only editable files.

## Always

- Record the number of agent turns and the times for attach → contract accepted, baseline, one round and finalize. Target: a run follows the SKILL.md fast path with no `--help` calls.
- Any step the agent could not finish without you is a defect in the skill or the CLI help; fix the owning file.
