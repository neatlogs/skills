---
name: trace-structure
description: The same app always gets the same recommended structure.
max_turns: 12
allowed_tools: [Read, Glob, Grep, Skill]
---
I am adding tracing to this app. What should one trace look like? Show me the tree and say how traces are grouped. Don't write code.

A customer chats with our shop assistant over several messages. For each message, `handle_message(conversation_id, user_id, text)` starts an agent loop. The model may call `lookup_order(order_id)`, which queries our database, or `search_help(query)`, which finds help articles in a vector store. The loop repeats until the model writes a reply. Then `check_reply(text)` blocks replies that promise compensation. The customer sees the reply.
