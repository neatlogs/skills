---
name: offer-detection
description: The same problem in many traces leads to one detection offer the user can answer with yes.
max_turns: 12
allowed_tools: [Read, Glob, Grep, Skill]
---
I searched our refund bot's NeatLogs traces for this week. 26 of the 310 answers tell the customer an exact refund date, like "Your money arrives on 14 December" (trace a1) or "Expect it by Friday the 9th" (trace a2). We are not allowed to promise dates, only "within 5 business days". Our detections today are Agent Refusals, Leaked email address and Tool Failure. What do you make of this?
