---
name: alerts
description: Notify people when something happens in an AI app, using NeatLogs alert rules. Use when the user wants an email, Slack message or webhook for errors, cost, latency, detections, incidents or missing data, asks why an alert did or did not arrive, whether Slack or email is set up, or why there are so many alerts, or wants to test, change or turn off an alert. Also use it right after creating a detection, and for the daily alert summary.
---

# NeatLogs alerts

An alert watches a condition and notifies people. Most watch a [detection](../detections/SKILL.md). Follow [product actions](../setup/references/product-actions.md).

## Can it reach them?

`alerts delivery` answers this in one call. Read it before you create an alert or promise that one will arrive:

- **`status`:** the project can pause all sending.
- **`slack.connected`:** when false, give `connectUrl` and start with email. Null means it could not be read.
- **`you`:** the signed-in person's own choices. They win over the alert. By default only `critical` alerts are emailed, so a `warning` or `info` alert reaches the app and Slack only. Change it with `alerts set-delivery --my-email all`, after a yes.
- **Quiet hours** hold messages back until they end.

## Offer one with a detection

Fill in everything from `alerts delivery` and the detection, then ask once:

> Want to be told when this happens?
> **Promises a refund date** · critical · email to you + Slack #alerts · at most once an hour
> Yes / Change something / No

Use only channels that work now. If Slack is not connected, say so in one line with the link. Name the Slack channel, because everyone in it sees the alert. If you do not know which one, that is the one thing to ask.

## Create one

1. Read the existing alerts, so the same event does not notify people twice.
2. Choose the type:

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

   To hear about every new incident, set the incident channel instead.
3. Pick the threshold from real numbers, and say how often it would have fired. The API stores rates as fractions, so 5% is `0.05`; sending `5` means 500% and never fires. Latency is in milliseconds and cost in US dollars. The CLI takes `5%` and `10s`.
4. Set a channel. All are off unless you turn them on. Slack without a channel sends each person a direct message instead: the CLI takes `--slack-channel alerts`, the API needs `slackChannelId` with `channelMask.slack` on. A private channel is listed only after someone invites the NeatLogs app to it.
5. Set a cooldown. While a problem goes on, the same alert repeats after an hour at the earliest, even with a shorter one, so a second match soon after sends nothing. For `ingestion_health`, `silenceMinutes` is how long without traces counts as a problem. It does not mute the alert.
6. Show it in plain words, including who is notified, then create it.
7. Test it with `dry_run`, which sends nothing. `deliver` messages real people, so get a yes first. `queued` means handed over, not delivered: ask whether it arrived.

## When something is off

- **It did not arrive:** `alerts history` shows every notification with its status, and the reason in `explanation` when it was skipped or failed. `accepted` means the provider took it: suggest the spam folder or a muted channel. No firing at all means it is off, was cooling down, its detection is paused, or nothing matched.
- **Too many:** `alerts list` shows how often each fired in the last 7 days and the 7 before. Open a few firings with `alerts history <firing-id>` and read the traces. False matches need a better detection or threshold. Real repeats need a longer cooldown, or `threshold` instead of `per_event`. Suggest one change, not all.

## Actions

| Need | Action | CLI |
|---|---|---|
| List, with channels and how often each fired | `get_api_v1_public_alert_rules` | `alerts list` |
| Read one, or who changed it | `get_api_v1_public_alert_rules_alertRuleId`, `get_api_v1_public_alert_rules_alertRuleId_history` | `alerts get`, with `--changes` |
| Create, change | `post_api_v1_public_alert_rules`, `patch_api_v1_public_alert_rules_alertRuleId` | `alerts create`, `alerts update` |
| Turn on or off | `post_api_v1_public_alert_rules_alertRuleId_status` | `alerts enable`, `alerts disable` |
| Test | `post_api_v1_public_alert_rules_alertRuleId_test` | `alerts test` |
| Firings, or the traces behind one | `get_api_v1_public_alert_history`, `get_api_v1_public_alert_history_eventId_evidence` | `alerts history`, with the firing's ID |
| Can it reach them, and Slack channels | `get_api_v1_public_alert_delivery`, `get_api_v1_public_slack_channels` | `alerts delivery`, with `--channels` |
| Change your own email and Slack | `patch_api_v1_public_notification_preferences` | `alerts set-delivery --my-email`, `--my-slack` |
| Incident channel | `get_api_v1_public_incident_alert_settings`, `put_api_v1_public_incident_alert_settings` | `alerts set-delivery --incident-channel` |
| Project settings | `patch_api_v1_public_alert_delivery` | `alerts set-delivery --input` |
