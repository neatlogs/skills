---
name: trace-structure-job
description: A background job is not treated like a chat.
max_turns: 12
allowed_tools: [Read, Glob, Grep, Skill]
---
What should one trace look like for this app? Show the tree and say whether it needs a session. Don't write code.

Every night `run_batch()` loops over about 200 new invoices. For each one, `process(invoice)` asks a model to extract the fields, `validate_totals` compares them in plain Python, and `save(record)` writes the row or marks the invoice as rejected. One invoice failing does not stop the others.
