---
name: incidents
description: Find out what is going wrong in a deployed AI app using NeatLogs incidents. Use when the user asks what broke, why an agent is failing or behaving badly in production, how many users are affected, or wants to triage, investigate, assign, close or reopen an incident, or change how often NeatLogs checks for them.
---

# NeatLogs incidents

An incident groups traces that show the same problem. Follow [product actions](../setup/references/product-actions.md).

## Answer from the list first

`incidents list` answers most questions in one call. With MCP, call `get_api_v1_public_incidents` with `query: {"include": "overview", "sort": "affected"}`, and `include` on one incident too. **For questions about counts, alerts, detections or users, answer from this and stop.** Mention anything odd, such as a detection that looks wrong, and offer to look into it instead of doing it unasked. Its totals cover every matching incident, by priority, stage and workflow. Incidents come biggest first, and each one's `overview` says when it was last seen, the last 7 days against the 7 before, how many users it affects, which detections catch it, and its alerts.

- **Most common, and why:** take the biggest, then explain it as below. Give the cause, not only the count.
- **Who is affected, and what can act on it:** `incidents get` names the end users and says whether Slack, Linear, Jira or a cloud agent is connected.
- **A detection "helps"** when it catches most of the incident's runs. One that catches runs of many different incidents may be too broad: say so and offer to check its rule.
- `null` means unknown or not visible to the user, never zero.

## Explain one

1. Filter by workflow, priority or words from the user's question. With no match, say so, then look at failing [traces](../traces/SKILL.md) before you conclude that nothing is wrong.
2. Read the incident: its summary, impact, open questions and latest investigation.
3. Read its evidence and open one or two of those traces. Match them to the code in this repository before you name a cause.
4. Answer with what happens, who is affected, the likely cause and the proof.

Read the numbers carefully:

- `mode: sampled` means `affected` out of `assessed` traces. Never present it as a count of all traffic. `assessed: null` means the total is unknown.
- `limitations` and evidence with `complete: false` belong in your answer.
- An investigation's root cause is a finding to check against the code, not a fact.

## Is it still happening?

An open incident may describe a problem that is already gone. Before you call one urgent or propose a fix:

1. Use `overview.lastSeenAt`. `updatedAt` and `windowEnd` only say when it was last checked.
2. List traces of the same workflow since then and read the ones that take the same path. Say in how many the problem came back.
3. With no such runs, say you cannot tell yet. When a deployed change explains why it stopped, offer to close it as fixed.

In a list, put the ones still happening first and give the others' last-seen date.

## Act

| Need | Action | CLI |
|---|---|---|
| List | `get_api_v1_public_incidents` | `incidents list` |
| Read one | `get_api_v1_public_incidents_incidentId` | `incidents get` |
| Evidence | `get_api_v1_public_incidents_incidentId_evidence` | `incidents evidence` |
| Comments | `get_api_v1_public_incidents_incidentId_comments` | `incidents comments` |
| Past investigations | `get_api_v1_public_incidents_incidentId_investigations` | `incidents investigations` |
| Investigate (AI credits) | `post_api_v1_public_incidents_incidentId_investigations` | `incidents investigate` |
| Answer an open question | `post_api_v1_public_incidents_incidentId_answers` | `incidents answer` |
| Create a Linear or Jira issue | `post_api_v1_public_integrations_providerId_issue_runs` | `incidents push` |
| Comment or reply | `post_api_v1_public_incidents_incidentId_comments` | `incidents comment` |
| Set the priority, owner or category | `patch_api_v1_public_incidents_incidentId_` with `priority`, `owner` or `category` | `incidents set` |
| Mark read or unread, set aside or bring back | `put_api_v1_public_incidents_incidentId_seen`, `patch_api_v1_public_incidents_incidentId_parked` | `incidents mark --as` |
| Related incidents, and what happened | `get_api_v1_public_incidents_incidentId_related`, `get_api_v1_public_incidents_incidentId_activity` | `incidents related`, `incidents history` |
| Change up to 50 at once | `post_api_v1_public_incidents_bulk` | `incidents bulk` |
| Report versions, and restore one | `get_api_v1_public_incident_reports_reportId_versions`, `post_api_v1_public_incident_reports_reportId_versions_versionNo_restore` | `incidents reports`, `incidents restore` |
| Hand to a cloud coding agent | `post_api_v1_public_incidents_incidentId_cloud_agent_tasks` | `incidents send-to-agent` |
| Close or reopen | `patch_api_v1_public_incidents_incidentId_status` | `incidents close`, `incidents reopen` |
| Estimate a check | `get_api_v1_public_incident_checks_estimate` | `incidents checks --estimate` |
| Check now (AI credits) | `post_api_v1_public_incident_checks` | `incidents check` |
| Running, next and last check | `get_api_v1_public_incident_checks_next` | `incidents checks --next` |
| Stop a check | `post_api_v1_public_incident_checks_checkId_stop` | `incidents check-stop` |
| Read or change the schedule | `get_api_v1_public_incident_schedule`, `put_api_v1_public_incident_schedule` | `incidents schedule`, `incidents set-schedule` |

- **Investigate:** use the latest completed investigation when there is one. A new one keeps running after the call returns, so read the investigations list until it finishes.
- **Check now:** show the estimate first.
- **Answer a question:** send the user's own answer, never a guess. NeatLogs records it under their name.
- **Comment:** post the user's words, or show your draft and get a yes. Mentioned people are notified.
- **Bulk:** list the incidents and the change before you ask. Report each one that was refused, not only the total.
- **Cloud agent:** offer to fix the cause here first. Otherwise it fills in the repository, the prompt and the only connected agent; it may cost money there.
- **Close:** ask for the reason: fixed, expected behaviour, not a real problem, or duplicate. `resolved` is for a fix, and it reopens if the problem returns. `archived` is for the rest. A fix that exists only on this machine is not fixed in production, so keep the incident open until it is deployed.

## Next

Offer one of these, the first that fits, with real numbers from the incident:

1. **No alert on a critical or growing incident:** an [alert](../alerts/SKILL.md) for when it happens again, by email, and by Slack when it is connected. For every new incident instead, turn on the project's incident channel with `alerts set-delivery`.
2. **Its cause is in this repository:** fix it here. Check that the traces came from this app first.
3. **You fixed it:** prove it with an [experiment](../experiments/SKILL.md). Put the incident's link in the goal and NeatLogs uses its failing runs as cases.
4. **Someone else owns it:** a Linear or Jira issue, when one is connected.
5. **No detection catches it:** a [detection](../detections/SKILL.md) for the pattern.
