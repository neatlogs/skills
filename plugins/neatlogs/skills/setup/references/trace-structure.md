# Choose the trace structure

Use this when you recommend, write or check an expected trace. Several structures look reasonable for the same app. These rules pick one, so the same code gets the same structure every time. Read the features from the code, not from what the app is called. Names follow [trace semantics](trace-semantics.md).

## 1. Decide what one trace is

| The app | One trace | Session |
|---|---|---|
| Answers messages in a conversation | One message and its reply | The conversation's own ID |
| Handles one request, document or job | That request, document or job | None |
| Runs a batch | One item, when items succeed or fail on their own. Otherwise the batch | None. Put the batch ID in metadata |
| Pauses for a person, then continues in a new process | Each stretch of work | The case or ticket ID that joins them |

Each independent feature is its own workflow, even when features share helpers.

## 2. Choose the kinds

The root is always `WORKFLOW`: its input is what came in, its output is what the user or system finally received. Below it, add only what the code has:

| The code | Kind | Under |
|---|---|---|
| Lets a model choose tools in a loop | `AGENT`, one for the whole loop | The root, or the agent that handed work to it |
| Calls a model | `LLM` | The agent or step that called it |
| Runs something **a model asked for** | `TOOL` | The agent, beside the `LLM` that asked |
| Looks up documents or memory | `RETRIEVER` or `MEMORY`, with the content returned | The step that needed it, such as the `TOOL` |
| Creates embeddings, or reorders results | `EMBEDDING`, `RERANKER` | Beside the retriever |
| Allows or blocks something, or scores it | `GUARDRAIL`, or `EVALUATOR` for a score, with the reason | The step it protects or judges |
| Decides, checks or transforms data **in your own code** | `CHAIN` | The step it belongs to |
| Saves, sends or pays **because your own code says so** | `TASK` | The step that triggered it |

The choices people get wrong: a loop that picks tools is an `AGENT` inside the `WORKFLOW`, not the root itself. A database write is a `TOOL` only when a model asked for it. Checking that totals match is a `CHAIN`, not a `GUARDRAIL`, because it judges data and not what the AI may say or do.

When a framework integration already records a step, keep its span and nesting and do not add another. Skip helpers that only format, log or pass a value on.

## 3. Example

A support chat where a model picks the tools, and a reply is checked before it is sent:

```text
WORKFLOW   Handle support message      message → reply the user saw
├── AGENT      Support agent               message → draft reply
│   ├── LLM        Choose next step            → asks for search_help
│   ├── TOOL       search_help                 query → articles
│   │   └── RETRIEVER  Search articles             query → article text
│   └── LLM        Choose next step            → draft reply
├── GUARDRAIL  Check reply is allowed      draft → allowed or blocked, reason
└── TASK       Send reply                  reply → sent
```

If the app fits none of this, each span is a step a developer would name when explaining why this run went wrong. Say which part you were unsure about.
