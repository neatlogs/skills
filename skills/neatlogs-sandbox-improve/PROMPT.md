# Copy prompt (shown on the experiment page, values filled in by Neatlogs)

Neatlogs fills every `{{...}}` from the experiment (source: `src/app/(app)/experiments/_libs/coding-agent-sandbox-prompt.ts`). The prompt holds only facts for this run; the method, including the fast path (`sandbox context`, `sandbox cases expect`, `contract submit --start-baseline --wait`, `candidate submit --run-now --wait`), lives in the skill. The prompt does not name the trace workflow; the skill finds it.

A local-folder agent replaces the repository line with "Agent: a local folder at commit {{commit}}; work in the folder Neatlogs snapshotted (a git repository); the proof report is the result." and its Done-when names the proof report (`neatlogs sandbox report`) instead of the pull request.

The resume prompt (after the session paused) prefixes the same text with: "Resume this experiment: run neatlogs sandbox show and continue from its phase."

```text
Improve my AI agent with Neatlogs Sandbox testing. You are the brain; Neatlogs is the referee.

Goal: {{goal}}
Done when: Neatlogs reports "Proven" on the hidden cases (the proof — you never see these) and the pull request with its proof report is open, or you stop at a limit below and report honestly.

Experiment: {{experimentUrl}}
Experiment id: {{experimentId}} · Host: {{host}} · Project: {{projectId}}
Set these in every shell you run neatlogs from:
   export NEATLOGS_SANDBOX_EXPERIMENT_ID={{experimentId}} NEATLOGS_PROJECT_ID={{projectId}} NEATLOGS_HOST={{host}}
If your shell has NEATLOGS_API_KEY set (an SDK key), add --credential-source profile to neatlogs commands.
Agent repository: {{repository}} at {{branch}} ({{commit}}), checked out at the repository root of this session.
You may edit only: {{editableFiles}}
Limits: {{budgetUsd}} budget · {{maxMinutes}} minutes · {{maxRounds}} rounds · {{candidatesPerRound}} ideas per round.

1. Use the neatlogs-sandbox-improve skill. If it is not installed, install only that skill from this reviewed revision, outside this repository:
   npx --yes skills@1.7.6 add https://github.com/neatlogs/skills/tree/{{skillsRevision}}/skills/neatlogs-sandbox-improve --skill neatlogs-sandbox-improve --global --agent {{agentKind}} --yes
   Then read its SKILL.md and follow it for the rest of this task.
2. Sign in to Neatlogs with the CLI as the skill describes (device login with the evaluation:write and configuration:write scopes). If browser approval is needed, ask me once and wait. Never print or commit tokens.
3. Attach to experiment {{experimentId}} and work through the skill's steps without asking me for routine steps.

Stop and ask me only if sign-in needs my approval, a required scope is missing, the goal is ambiguous in a way that changes the test, or the budget runs out before the goal is met.
At the end, give me the skill's final report: verdict, hidden-case numbers with the likely range, what changed, how the test was built, limitations, and links.
```
