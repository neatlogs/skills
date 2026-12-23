---
name: detections
description: Automatically flag traces that show a specific behavior, using NeatLogs detections. Use when the user wants to catch or count something across runs, such as leaked personal data, refusals, a wrong tool order, a phrase, or slow runs, wants to know how often it happens, asks which detections exist or help, or wants to preview, create, change, pause or review a detection. Also use it whenever you or the user find the same problem in many traces, or one serious problem, even if nobody mentions detections: it has the offer to make.
---

# NeatLogs detections

A detection checks new traces and records each match. Follow [product actions](../setup/references/product-actions.md).

## Answer questions about them

`detections list` (over MCP, the list action with `include=activity`) answers most questions in one call: status, group (Negative, Neutral or Positive), type, scope, origin, active alerts, and what each one flagged. It is ordered by most matches and covers 7 days unless you pass `--since`, up to 45 days.

- **More or fewer than before:** compare `matches` with `previousMatches`, the equal period before. If traffic changed too, say so. A match counts on the day it was found, so a detection created or changed in this period also shows older traces it re-checked: that is not a rise.
- **Matches and traces:** several steps of one trace can match, so report `traces` as "flagged traces".
- **Last flagged:** `lastFlaggedAt` covers only the chosen period. Null means nothing in that period, not never.
- **Are they helping:** name what each one caught, those that caught nothing, and those that catch real problems but have no alert. Read a few matches before you call a detection right or wrong.
- **Suggested ones:** `detections suggestions`. If there are none, offer to generate one, which uses AI credits.

## Offer one yourself

While you read traces, offer a detection when no existing one covers the problem and either is true:

- at least 20 traces show the same problem, counted with a search, not guessed; or
- one trace shows something clearly serious, such as leaked personal data or an unsafe answer.

Offer at most once per session. Choose every setting yourself and ask one question the user can answer with yes:

> 24 of this week's 310 answers promise a refund date, and no detection catches this. Want me to create one?
> **Promises a refund date** · Negative · checks each whole trace
> Uses AI credits: a test on 50 recent traces, then the last 14 days (about 600 traces) and every new one.
> Yes / Change something / No

The numbers are examples: count the real traces, or say you don't know. Leave out the credits line for types that run no model. After a yes, follow the steps below from the preview. The yes covers creating it if the preview catches what you described and little else. If it does not, show the result and ask again.

## Create one

1. **Look for an existing one.** Search the list first. Changing a rule is better than adding a near copy.
2. **Pin down the behavior.** Get one real example that should match and one that should not, from [traces](../traces/SKILL.md) when possible.
3. **Choose the simplest type that can tell them apart:**

| The user wants to catch | Type |
|---|---|
| Exact words or a text pattern in the input or output | `regex` |
| A field value, such as status, model, cost or duration | `conditional` |
| Emails, phone numbers, cards, IP addresses or URLs | `pii` |
| Tool order, repeated calls, or counts and totals within a trace | `trace_rules` |
| Jailbreaks, unsafe content, hate or refusals | `classifier` |
| Something that needs judgement, described in a sentence | `decision` |
| Logic none of these can express | `code` |

   `classifier` and `decision` run a model on each target. Prefer the others when they can do the job.

4. **Choose what it runs on:** the trace, the session, or spans of a given type or name. Use the session only when the behavior needs several turns.
5. **Preview it** on up to 7 days. For `classifier` and `decision`, first say how many traces or spans the model will read and that it uses AI credits, and get a yes. Read the matches and some of the non-matches. Check `evaluated`, `failed`, `skipped` and `countComplete` before you quote a rate: zero matches out of zero evaluated proves nothing. Adjust and preview again until both examples come out right.
6. **Show the rule and the preview result, then create it.** Ask first, unless the user already said yes to your offer. Creation needs a group, so list the groups and pick the fitting one. A new detection is active by default. Send `isActive: false` if the user wants to review it first.

An active detection checks new traces and also re-checks about the last 14 days, both when it is created and when its rule changes. Say so before you ask for a yes, because `classifier` and `decision` use AI credits for it. For a longer period, offer a backfill with a clear limit on days, traces and budget.

## Actions

| Need | Action | CLI |
|---|---|---|
| List | `get_api_v1_public_detections` | `detections list` |
| Read one | `get_api_v1_public_detections_detectionId` | `detections get` |
| Matches | `get_api_v1_public_detections_detectionId_results` | `detections results` |
| Trend | `get_api_v1_public_detections_detectionId_trends` | `detections trend` |
| Groups | `get_api_v1_public_detection_groups` | `detections groups` |
| Preview | `post_api_v1_public_detections_preview` | `detections preview` |
| Create | `post_api_v1_public_detections` | `detections create` |
| Change the rule | `patch_api_v1_public_detections_detectionId` | `detections update` |
| Enable, pause or disable | `patch_api_v1_public_detections_detectionId_status` | `detections enable`, `detections pause`, `detections disable` |
| Check past traces | `post_api_v1_public_detections_detectionId_backfills` | `detections backfill` |
| Compare before and after a change | `post_api_v1_public_detections_detectionId_compare` | `api run` |

- **Too many false matches:** read the results and their reasons, change the rule, preview it, then update it. Do not only raise the threshold.
- **Pausing:** alerts that depend on the detection stop firing. Name them before you ask for a yes.
- **After a fix ships:** compare the windows before and after the deploy, and say how much traffic each one had.

## Next

Offer an [alert](../alerts/SKILL.md) when someone must know about a match quickly.
