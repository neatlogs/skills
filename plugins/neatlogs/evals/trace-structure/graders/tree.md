---
type: llm
---
Check the tree in the answer. It passes only if all of these hold:
- The root is a WORKFLOW, and one AGENT step inside it holds the whole tool loop. An AGENT as the root fails.
- lookup_order and search_help are TOOL steps beside the model calls, not nested under a model call.
- The article search is a RETRIEVER inside search_help.
- check_reply is a GUARDRAIL.
