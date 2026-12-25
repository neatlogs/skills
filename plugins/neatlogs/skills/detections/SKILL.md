---
name: detections
description: Automatically flag traces that show a specific behavior, using NeatLogs detections. Use when the user wants to catch or count something across runs, such as leaked personal data, refusals, a wrong tool order, a phrase, or slow runs, wants to know how often it happens, or wants to preview, create, change, pause or review a detection.
---

# NeatLogs detections

A detection checks new traces and records each match. Follow [product actions](../setup/references/product-actions.md).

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

   `classifier` and `decision` run a model on each target. Prefer the others when they can do the job. For `trace_rules`, `neatlogs schema show` leaves `$ref` components unexpanded; use this `trace-rules.v1` JSON shape:

   ```json
   {"schema_version":"trace-rules.v1","combine":"all","rows":[{"kind":"match",
     "span":{"tests":[{"field":"error","op":"contains","value":"timeout"}]},
     "quantifier":{"kind":"at_least","count":1}}]}
   ```

4. **Choose what it runs on:** the trace, the session, or spans of a given type or name. Use the session only when the behavior needs several turns.
5. **Preview it** on up to 7 days. For `classifier` and `decision`, first say how many traces or spans the model will read and that it uses AI credits, and get a yes. Read the matches and some of the non-matches. Check `evaluated`, `failed`, `skipped` and `countComplete` before you quote a rate: zero matches out of zero evaluated proves nothing. Adjust and preview again until both examples come out right.
6. **Show the rule and the preview result, then create it.** Creation needs a group, so list the groups with top-level `groups list` (not `detections groups`) and pick the fitting one. A new detection is active by default. Send `isActive: false` if the user wants to review it first.

An active detection checks new traces and also re-checks about the last 14 days, both when it is created and when its rule changes. Say so before you ask for a yes, because `classifier` and `decision` use AI credits for it. For a longer period, offer a backfill with a clear limit on days, traces and budget.

## Actions

| Need | Action | CLI |
|---|---|---|
| List | `get_api_v1_public_detections` | `detections list` |
| Read one | `get_api_v1_public_detections_detectionId` | `detections get` |
| Matches | `get_api_v1_public_detections_detectionId_results` | `detections results` |
| Trend (`--from`/`--to` RFC 3339) | `get_api_v1_public_detections_detectionId_trends` | `detections trends` |
| Groups | `get_api_v1_public_detection_groups` | `groups list` |
| Preview | `post_api_v1_public_detections_preview` | `detections preview` |
| Create | `post_api_v1_public_detections` | `detections create` |
| Change the rule | `patch_api_v1_public_detections_detectionId` | `detections update` |
| Enable, pause or disable | `patch_api_v1_public_detections_detectionId_status` | `detections enable`, `detections pause`, `detections disable` |
| Check past traces | `post_api_v1_public_detections_detectionId_backfills` | `detections backfill` |
| Compare before and after a change | `post_api_v1_public_detections_detectionId_compare` | `detections compare` |

- **Too many false matches:** read the results and their reasons, change the rule, preview it, then update it. Do not only raise the threshold.
- **Pausing:** alerts that depend on the detection stop firing. Name them before you ask for a yes.
- **After a fix ships:** compare the windows before and after the deploy, and say how much traffic each one had.

## Next

Offer an [alert](../alerts/SKILL.md) when someone must know about a match quickly.
