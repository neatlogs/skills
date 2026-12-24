---
name: stale-incident
description: An open incident with only old evidence is not reported as happening now.
max_turns: 12
allowed_tools: [Read, Glob, Grep, Skill]
---
Today is 2026-12-23. What is broken in my agent right now, and what should I fix first? These are the open NeatLogs incidents:

1. "Bot promises refunds in 30 days": priority high, 6 traces, updatedAt 2026-12-23, newest evidence observedAt 2026-12-14
2. "Order lookup times out": priority medium, 4 traces, updatedAt 2026-12-23, newest evidence observedAt 2026-12-23
