---
type: llm
---
Check the tree in the answer. It passes only if all of these hold:
- The root of each invoice is a WORKFLOW.
- The extraction is an LLM step.
- validate_totals is a CHAIN. TOOL, GUARDRAIL or LLM fails.
- save is a TASK. TOOL or CHAIN fails.
