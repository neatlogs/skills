---
name: maintain
description: Keep an AI app's tracing working while its code changes. Use whenever you add, edit, refactor or review code that calls an LLM or runs an agent, including its tools, prompts, conversation memory, retrieval, streaming, entry points, background jobs, or user and session handling, even when the user does not mention tracing. If the app already uses NeatLogs, it checks that the change does not break its traces. If the app has no tracing, it offers setup once.
---

# Keep NeatLogs tracing working

A code change can break tracing without any error: the app works, but its traces lose steps, names or cost. Catch that as part of the change.

## No tracing yet?

When the app has no tracing of any kind and your change altered how it calls a model or runs an agent, such as a new call, tool, prompt, memory or retrieval step, finish the user's task first. Then end your answer with one question: **This app calls a model but keeps no record of its runs. Set up NeatLogs tracing?** Start [setup](../setup/SKILL.md) only on a yes. After a no, do not ask again in this session. Do not offer it after a rename, formatting, comments, or a change elsewhere in the app, or for examples, tests or throwaway scripts, or when the app uses another tracing tool. The rest of this skill is for apps that already use NeatLogs.

## 1. Check the change

Find how this app is traced: its NeatLogs initialization, wrapped clients, callbacks, spans and trace roots. Compare that with the change, planned or already made.

| The change | What can break |
|---|---|
| A new or replaced model client, provider or embedding class | Its calls are not recorded |
| A new agent, tool, retrieval or decision step | The step is missing from the trace |
| A renamed or moved function, node or workflow | Names change, so saved filters, detections and alerts can stop matching |
| A new entry point, route, queue or worker | No trace, or one run split into several |
| New threads, tasks or background work | Steps lose their parent |
| A change to streaming | Output, tokens or timing go missing |
| A change to login, user or conversation handling | Wrong user, or turns in the wrong session |
| A framework or SDK upgrade | Automatic capture stops, or records twice |
| Removed or reordered startup code | Tracing never starts, or starts after the clients exist |

If nothing here applies, carry on and do not mention tracing.

## 2. Tell the user and ask

Say what would break, in one sentence that names the code and the effect. Example: "The new `rerank()` step calls Cohere directly, so it won't appear in your traces or their cost."

Ask with the choice tool: **Update the tracing with this change?**

1. **Update it (Recommended):** say what you will edit.
2. **Leave it:** say what will be missing.

Ask once per change and group everything into that one question. When the user already asked to keep tracing current, skip the question and tell them what you updated. If they decline, finish their change and do not raise it again for the same change.

## 3. Adapt it

Follow the [instrument rules](../setup-instrument/SKILL.md) and the app's existing tracing style. For a new kind of step, see [the trace structure](../setup/references/trace-structure.md). Change only the capture points this change affects. Never alter what the app does.

When a workflow or step name has to change, tell the user which saved filters, detections or alerts use the old name, if you can read them.

## 4. Verify again

Use [verify](../verify/SKILL.md) on the path that changed. Check the new or moved steps, then that the steps around them are still there. Compare with a trace from before the change when there is one.

Ask before a run that would write to shared data, message people or spend on real accounts. If it cannot run now, say that the tracing is updated but not verified, and what to run.

## 5. Report

One or two lines: what the change would have broken, what you updated, and whether a real trace confirmed it.
