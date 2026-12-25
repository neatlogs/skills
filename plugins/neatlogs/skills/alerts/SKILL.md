---
name: alerts
description: Notify people when something happens in an AI app, using NeatLogs alert rules. Use when the user wants an email, Slack message or webhook for errors, cost, latency, detections, incidents or missing data, asks why an alert did or did not arrive, or wants to test, change or turn off an alert.
---

# NeatLogs alerts

An alert rule watches a condition and notifies people. Follow [product actions](../setup/references/product-actions.md).

## Create one

1. Read the existing rules, so the same event does not notify people twice.
2. Choose the rule type:

| Notify when | `ruleType` |
|---|---|
| A detection matches, every time | `per_event` |
| A detection matches several times within a window | `threshold` |
| Several detection conditions hold together | `compound` |
| Cost, latency, error rate, tokens, trace count, tool failures or detection rate crosses a value | `metric_threshold` |
| A new incident appears | `incident_created` |
| One incident is created or happens again | `incident_per_event` |
| Incidents pass a count, a metric or combined conditions | `incident_threshold`, `incident_metric_threshold`, `incident_compound` |
| No traces arrive for a while | `ingestion_health` |

3. Pick the threshold from real numbers. The API stores rates as fractions, so 5% is `0.05`; sending `5` means 500% and never fires. Latency is in milliseconds and cost in US dollars. The CLI takes `5%` and `10s`. Look at recent [traces](../traces/SKILL.md) or detection results, and say how often the rule would have fired.
4. Set a channel. To hear about every new incident, use the incident channel instead of a rule. Email, Slack and webhook are all off unless you turn them on, so a rule without one reaches nobody. If Slack or a webhook is not connected, send the user to the project's integration settings.
   **Slack needs a channel.** Without one, each person gets a direct message instead. Ask which channel, find its ID with `get_api_v1_public_slack_channels` (follow `nextCursor`), and send it as `slackChannelId` with `channelMask.slack` on. In the CLI, `alerts create` and `alerts update` take `--body-stdin` JSON with `slackChannelId` and `channelMask` (not a `--slack-channel` flag). A private channel is listed only after someone invites the NeatLogs app to it. Say which channel you chose, because everyone in it sees the alert.

   **Email needs one more check.** Each person's own settings decide what reaches them, and by default only `critical` alerts are emailed; `warning` and `info` go to the app and Slack. When the user asks for an email, offer two choices: make the alert `critical`, or turn on email for "Non-critical alerts" in Settings → Notifications in the web app. Never say an email will arrive for a `warning` or `info` alert unless they confirm that setting is on.
5. Set a cooldown, so one problem does not send a stream of messages. While a problem goes on, the same alert repeats after an hour at the earliest, even with a shorter cooldown. So a second match soon after the first sends nothing, and that is not a fault. For `ingestion_health`, `silenceMinutes` is how long without traces counts as a problem. It does not mute the alert.
6. Show the rule in plain words, including who gets notified, then create it.
7. Test it first with `alerts test <id> --mode dry-run --idempotency-key <uuid>` (CLI flag takes `--mode dry-run`, not `--mode dry_run` or bare `--dry-run`; the API JSON field value is `dry_run`). A real test (`--mode deliver`) sends a message, so get a yes first. Its `queued` result means handed over for sending, not delivered: ask the user whether it arrived.

## Actions

| Need | Action | CLI |
|---|---|---|
| List | `get_api_v1_public_alert_rules` | `alerts list` |
| Find a Slack channel | `get_api_v1_public_slack_channels` | `api --live` |
| Read one | `get_api_v1_public_alert_rules_alertRuleId` | `alerts get` |
| Create | `post_api_v1_public_alert_rules` | `alerts create` |
| Change | `patch_api_v1_public_alert_rules_alertRuleId` | `alerts update` |
| Turn on or off | `post_api_v1_public_alert_rules_alertRuleId_status` | `alerts enable`, `alerts disable` |
| Test | `post_api_v1_public_alert_rules_alertRuleId_test` | `alerts test` |
| When it fired | `get_api_v1_public_alert_history` | `alerts history` |
| Traces behind a firing | `get_api_v1_public_alert_history_eventId_evidence` | `alerts fire-evidence` |
| Where notifications go | `get_api_v1_public_alert_delivery`, `patch_api_v1_public_alert_delivery` | `api --live` |
| Slack channel for new incidents | `get_api_v1_public_incident_alert_settings`, `put_api_v1_public_incident_alert_settings` | `api --live` |
| Who changed the rule | `get_api_v1_public_alert_rules_alertRuleId_history` | `alerts changes` |

- **Testing:** `--mode dry-run` (API JSON `dry_run`; not `--mode dry_run` or bare `--dry-run`) sends nothing. `--mode deliver` messages real people, so use it only after the user says yes to that. `queued` means accepted, not delivered. Ask the user whether it arrived.
- **"I did not get an alert":** check in this order: is the rule on, did it fire, was it cooling down, is a channel set, does its detection still run, and did any trace meet the condition.
- **Too noisy:** look at what fired before changing anything. A longer cooldown hides repeats. A better detection or threshold removes false ones.
