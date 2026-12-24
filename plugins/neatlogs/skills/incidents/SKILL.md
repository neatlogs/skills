---
name: incidents
description: Find out what is going wrong in a deployed AI app using NeatLogs incidents. Use when the user asks what broke, why an agent is failing or behaving badly in production, how many users are affected, or wants to triage, investigate, assign, close or reopen an incident, or change how often NeatLogs checks for them.
---

# NeatLogs incidents

An incident groups traces that show the same problem. Follow [product actions](../setup/references/product-actions.md).

## Find and explain

1. List incidents, filtered by workflow, priority or words from the user's question. With no match, say so, then look at failing [traces](../traces/SKILL.md) before you conclude that nothing is wrong.
2. Read the incident. It holds the summary, impact, open questions and the latest investigation.
3. Read its evidence and open one or two of those traces. Match them to the code in this repository before you name a cause.
4. Answer with what happens, who is affected, the likely cause and the proof.

Read the numbers carefully:

- `mode: sampled` means `affected` out of `assessed` traces. Never present it as a count of all traffic. `assessed: null` means the total is unknown.
- `limitations` and evidence with `complete: false` belong in your answer.
- An investigation's root cause is a finding to check against the code, not a fact.

## Is it still happening?

An open incident may describe a problem that is already gone. Before you call one urgent or propose a fix:

1. Take the newest `observedAt` in its evidence as the date it was last seen. `updatedAt` only says the record changed.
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
| Set the priority | `patch_api_v1_public_incidents_incidentId_priority` | `incidents prioritize` |
| Set aside, or bring back | `patch_api_v1_public_incidents_incidentId_parked` | `incidents park`, `incidents unpark` |
| Related incidents, and what happened | `get_api_v1_public_incidents_incidentId_related`, `get_api_v1_public_incidents_incidentId_activity` | `incidents related`, `incidents history` |
| Change up to 50 at once | `post_api_v1_public_incidents_bulk` | `incidents bulk` |
| Mark read or unread | `put_api_v1_public_incidents_incidentId_seen` | `incidents mark-read`, `incidents mark-unread` |
| Report versions, and restore one | `get_api_v1_public_incident_reports_reportId_versions`, `post_api_v1_public_incident_reports_reportId_versions_versionNo_restore` | `incidents report-versions`, `incidents restore` |
| Hand to a cloud coding agent | `post_api_v1_public_incidents_incidentId_cloud_agent_tasks` | `incidents send-to-agent` |
| Set the owner | `patch_api_v1_public_incidents_incidentId_owner` | `incidents assign` |
| Set the category | `patch_api_v1_public_incidents_incidentId_category` | `incidents categorize` |
| Close or reopen | `patch_api_v1_public_incidents_incidentId_status` | `incidents close`, `incidents reopen` |
| Estimate a check | `get_api_v1_public_incident_checks_estimate` | `incidents check-estimate` |
| Check now (AI credits) | `post_api_v1_public_incident_checks` | `incidents check` |
| Running, next and last check | `get_api_v1_public_incident_checks_next` | `incidents check-status` |
| Stop a check | `post_api_v1_public_incident_checks_checkId_stop` | `incidents check-stop` |
| Read or change the schedule | `get_api_v1_public_incident_schedule`, `put_api_v1_public_incident_schedule` | `incidents schedule`, `incidents set-schedule` |

- **Investigate:** use the latest completed investigation when there is one. A new one keeps running after the call returns, so read the investigations list until it finishes.
- **Check now:** show the estimate first.
- **Answer a question:** send the user's own answer, never a guess. NeatLogs records it under their name.
- **Comment:** post the user's words, or show your draft and get a yes. Mentioned people are notified.
- **Bulk:** list the incidents and the change before you ask. Report each one that was refused, not only the total.
- **Cloud agent:** it works in the user's repository and may cost money. Offer to fix the cause here first.
- **Close:** ask for the reason: fixed, expected behaviour, not a real problem, or duplicate. `resolved` is for a fix, and it reopens if the problem returns. `archived` is for the rest. A fix that exists only on this machine is not fixed in production, so keep the incident open until it is deployed.

## Next

- Offer to fix the cause in this repository. Check that the traces came from this app first.
- To prove the fix, save the evidence traces as a [dataset](../datasets/SKILL.md) and run an [experiment](../experiments/SKILL.md).
- To catch it sooner next time, offer a [detection](../detections/SKILL.md) for the pattern or an [alert](../alerts/SKILL.md) for the incident.
