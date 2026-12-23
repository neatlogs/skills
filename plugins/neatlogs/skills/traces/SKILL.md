---
name: traces
description: Find and explain real runs of an AI app in NeatLogs. Use when the user asks what happened in a run or conversation, why a response was wrong, slow, expensive or failed, wants to find traces by text, user, session or time, or wants to compare a good run with a bad one.
---

# NeatLogs traces

A trace is one run. A session groups the turns of one conversation. Follow [product actions](../setup/references/product-actions.md). To check whether tracing itself is correct, use [verify](../verify/SKILL.md).

## Answer about traffic

- **How many runs, how many failed, up or down:** `neatlogs analytics kpis`. It compares with the period before. A rise from zero shows as 100%.
- **Cost by workflow:** `neatlogs analytics cost`. **By model, or a trend no command gives:** ask Neat AI.
- **How many users:** the `total` of `neatlogs traces users`. For up or down, run it again for the period before.
- **Did data stop arriving:** compare the newest trace's time with how often this workflow normally runs. If it stopped, check the app first, then offer an [alert](../alerts/SKILL.md) for missing data.

## Find the run

- **Trace or session ID given:** read it directly.
- **Words from the conversation:** use keyword search. Use semantic search when the user describes a meaning rather than exact words.
- **"The failing ones", "yesterday":** list traces with status, workflow and a time range. Turn relative dates into exact times in the user's time zone. One request covers at most 30 days.
- **A whole conversation:** read the session, then its traces in order.

If several runs fit, show the candidates with time, workflow and status instead of picking one silently.

## Explain it

1. Start with diagnostics. It returns the failing spans, the slowest spans and the totals.
2. List the spans to see the path the run took.
3. Read the full input or output of only the spans that matter. Lists hold shortened previews.
4. Follow the problem back to where it started. The span with the error often only received bad data from an earlier one.
5. Find the code in this repository that produced that span, then answer with the cause and the span that proves it.

- `finalizationStatus: pending` means the trace is still being processed. Wait before judging cost, tokens or missing spans. `dlq` means processing failed.
- `available: false`, a truncated value or `spansComplete: false` is missing evidence, not an empty result.
- An `OK` status means nothing raised an error. It does not mean the answer was right.

| Need | Action | CLI |
|---|---|---|
| List | `get_api_v1_public_traces` | `traces list` |
| Read many questions and answers at once | `get_api_v1_public_traces` with `include: content` | `traces list --answers` |
| Keyword search | `post_api_v1_public_search_traces` | `traces search` |
| Search by meaning | `post_api_v1_public_search_traces_semantic` | `traces search --meaning` |
| Read one | `get_api_v1_public_traces_traceId` | `traces get` |
| Failing and slowest spans | `get_api_v1_public_traces_traceId_diagnostics` | `traces explain` |
| Spans | `get_api_v1_public_traces_traceId_spans` | `traces spans` |
| Full input, output or error | `get_api_v1_public_traces_traceId_spans_spanId_payload` | `traces payload` |
| Compare two runs | `post_api_v1_public_traces_compare` | `traces compare` |
| Sessions | `get_api_v1_public_sessions`, `get_api_v1_public_sessions_sessionId` | `sessions list`, `sessions get` |
| Export | `get_api_v1_public_traces_traceId_export` | `traces export` |
| Comment on a run | `post_api_v1_public_traces_traceId_comment_threads` | `traces start-comment` |
| Public link, on or off | `post_api_v1_public_traces_traceId_public_link`, `delete_api_v1_public_traces_traceId_public_link` | `traces share`, `traces unshare` |
| Remove from the list | `post_api_v1_public_traces_archive` | `traces archive` |
| End users | `get_api_v1_public_end_users` | `traces users` |
| Rate a run | `post_api_v1_public_traces_traceId_feedback` | `traces rate` |

**Sharing:** a public link shows every input and output to anyone who has it. Check the trace for personal data and secrets first, and get a yes.

**Comparing:** pick a baseline from the same workflow with a similar input. The comparison reports time, cost, tokens, tools and errors. Read both outputs yourself to judge the answers.

## Next

- One bad run does not show a pattern. Search for more before you call it common, and check [incidents](../incidents/SKILL.md) for the same problem.
- When many traces share a problem, or one is clearly serious, [offer a detection](../detections/SKILL.md#offer-one-yourself). To keep runs as test cases, offer a [dataset](../datasets/SKILL.md).
- When spans are missing, or names and tokens are wrong, offer [verify](../verify/SKILL.md).
