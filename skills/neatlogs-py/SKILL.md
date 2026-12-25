---
name: neatlogs-py
description: Instrument Python LLM and agent applications with NeatLogs for tracing, monitoring, debugging, spans, and provider or framework observability.
---

# NeatLogs — Python Agent Skill

NeatLogs auto-instruments LLM calls, agent frameworks, and custom code. Core public API: `init()`, `flush()`, `shutdown()`, `@span()`, `trace()`, `identify()`, `inject_trace_context()`, and `extract_trace_context()`.

## Installation

Always install the latest published version — pass `--upgrade` so an older installation is bumped:

```bash
pip install --upgrade neatlogs
# uv: uv add --upgrade neatlogs · poetry: poetry add neatlogs@latest
# Optional extras: pip install --upgrade neatlogs[openai] | [anthropic] | [google-genai] | [langchain,langgraph] | [crewai] | [litellm] | [mcp]
```

Requires Python >= 3.10, < 3.14. Notable pin: `crewai >= 1.9.3`.

## Core Principles

1. **Phase 0 first**: Complete [Phase 0 repo scan](references/phase-0-repo-scan.md) (`file:line` census, `A1–A8` archetype, exclusions, naming blueprint) before editing code.
2. **Import order**: `import neatlogs` → `load_dotenv()` → `neatlogs.init()` → LLM library imports.
3. **Lifecycle**: Scripts call `neatlogs.flush()` then `neatlogs.shutdown()` at exit. Servers call `init()` once at startup and flush/shutdown once at shutdown — see [servers & clients](references/servers-and-clients.md).
4. **One capture owner per operation**: Wrappers, handlers, hooks, processors, native telemetry, and instrumentors own the spans they capture. Use `@span` for your own orchestration; manual `trace(kind="LLM")` only when no supported capture owner covers the call.
5. **Init is single-shot**: A second `neatlogs.init()` is a no-op. For multiple workflows in one process use `neatlogs-multi-workflow` with per-feature `neatlogs.Client(workflow_name=...)` (span `neatlogs.workflow.name` does not override `init()`); for separate NeatLogs projects see [servers & clients](references/servers-and-clients.md).
6. **6-level naming**: Follow [6-level naming contract](references/naming-6-level-contract.md) (`2–25` workflows/project, immutable `session_id`, PII-safe `neatlogs.session.name` `<= 255` scalars, distinct per-turn root titles).
7. **Region & transport**: For EU projects set `endpoint="https://eu.ingest.neatlogs.com"`; omit `endpoint` / `NEATLOGS_ENDPOINT` for other managed projects; preserve explicit self-hosted endpoints. For unsupported languages use `neatlogs-ingest` (`POST /v1/trace` JSON or OTLP/gRPC — never confuse `/v1/trace` with OTLP/HTTP `/v1/traces`).

## Quick Start

```python
import neatlogs

neatlogs.init(api_key="your-api-key", workflow_name="Research Assistant")

from openai import OpenAI
client = neatlogs.wrap(OpenAI())


@neatlogs.span(kind="AGENT", name="researcher", role="Research Analyst")
def researcher(query: str) -> str:
    response = client.chat.completions.create(
        model="gpt-4o",
        messages=[{"role": "user", "content": query}],
    )
    return response.choices[0].message.content


def run(query: str, session_id: str, user_id: str, safe_topic: str, turn: int = 1) -> str:
    title = safe_topic[:255]  # safe metadata, never raw prompt
    with neatlogs.identify(session_id=session_id, end_user_id=user_id):
        with neatlogs.trace(f"{title} · Turn {turn}", kind="WORKFLOW") as root:
            root.set_attribute("neatlogs.session.name", safe_topic[:255])
            return researcher(query)


if __name__ == "__main__":
    print(run("Explain quantum computing briefly.", "ses_4821", "usr_42", "Quantum overview", turn=1))
    neatlogs.flush()
    neatlogs.shutdown()
```

This produces `WORKFLOW → AGENT → LLM` with one canonical LLM span. Place `@neatlogs.span()` **below** (closest to `def`) non-AI route, CLI, or worker entry-point decorators that wrap or register the callable (`@app.post(...)`, `@cli.command()`, `@celery.task`). Never add `@neatlogs.span()` to framework-traced tool/task callables: LangChain `@tool` functions or LangGraph nodes captured by `neatlogs.langchain_handler()` / `NeatlogsCallbackHandler` or `instrumentations=["langchain"]` (`neatlogs-py-langchain`), OpenAI Agents `@function_tool` (`neatlogs-py-openai-agents`), or CrewAI `@tool` / tasks (`neatlogs-py-crewai`).

## Instrumentation Workflow

1. **Scan (Phase 0)**: Record entry points, `A1–A8` archetype, exclusions (`/health`, CRUD), and naming blueprint per [`references/phase-0-repo-scan.md`](references/phase-0-repo-scan.md).
2. **Safety gate**: Run local Doctor below before editing.
3. **Instrument**: Wire the single capture owner ([supported instrumentations](references/supported-instrumentations.md)), add `@span` / `trace()` for orchestration and [6-level naming](references/naming-6-level-contract.md), and bind session/end-user identity ([sessions & propagation](references/sessions-and-propagation.md)).
4. **Verify**: Run approved project checks, Doctor probe (when approved), and [CLI readability gate](references/cli-readability-gate.md).

## Safety gate

Before any edit, confirm this service is Python. Identify the active interpreter
and package manager from its manifests and lockfiles, then read the declared and
installed SDK version. Do not install or change dependencies during this
inspection. Run Doctor through the active interpreter so it can use only the
installed SDK:

```bash
python -m neatlogs doctor --local --json
```

Do not substitute `npx`, `uvx`, `pipx run`, a Wizard command, or another
downloaded Doctor. Local mode must be read-only and network-free. It requires no
credential and must not change source or configuration. Require
`format_version: "neatlogs.doctor/v2"`, `runtime.language: "python"`, and
`runtime.schema_version: "2"`. Treat `runtime.sdk_version` as evidence of the
installed package, not as an exact-version allowlist.

If the command is missing or its result has the wrong format, language, or
schema, fail closed. Check the canonical package registry for the latest
published stable release. If the project uses an older release, show the exact
upgrade command for the detected package manager and obtain explicit user
approval before running it. Accept newer compatible releases and never
downgrade one. If the installed release is already current but lacks Doctor v2,
stop and give safe manual/support remediation. Rerun local Doctor after any
approved upgrade. Do not edit while this gate is unresolved.

A local `pass` proves only that the installed SDK produced and validated its
controlled in-process envelope. It does not prove that the application is
instrumented, that anything was exported, or that a hosted trace is visible.
Preserve every `reason_code` and `remediation_code` exactly. Treat a warning,
failure, or unknown future code as manual/support remediation unless the code is
explicitly safe/fixable here. The only source fixes allowed by this gate are:

- `INSTRUMENTOR_INACTIVE`: apply only this skill's documented initialization or
  wrapper step.
- `ROOT_MISSING`: add only the already-requested, documented WORKFLOW boundary
  at a confirmed entry point.
- `ROOT_NOT_ENDED`: add only this skill's documented lifecycle hook.

Do not edit for credential, authentication, transport, backend, ambiguous
ownership, or unknown codes. Never reproduce backend PII, routing, mapping, or
finalization implementation. Before any build, test, or user-workflow command,
show the exact command and obtain explicit user approval. Make reruns idempotent:
reread the target first and never duplicate initialization, wrappers, roots, or
shutdown hooks. Keep a pre-edit diff. If an approved check fails, use the
rollback plan to revert only the edits from this run when they can be isolated
safely. Otherwise, stop and give manual recovery instructions that preserve
unrelated user work.

After instrumentation, obtain approval for the project checks and one
representative real workflow. Obtain separate approval for the authenticated
probe. Use only a credential already supplied through the process environment.
Never print it, place it in command arguments or files, copy it into output, or
put it in agent context.

```bash
python -m neatlogs doctor --probe --json
```

Probe mode sends one controlled four-span trace through `POST /v1/traces` with
`x-neatlogs-doctor: v1`, then reads that exact trace through
`GET /api/traces/v3/{trace_id}` with the same project credential. Accept a
probe `pass` only when capture and readback trace IDs match, the trace is
finalized, exactly four spans contain one meaningful WORKFLOW root with
AGENT→LLM and root→TOOL relationships, there are no duplicates, required
semantics and I/O are present, and token values remain numeric. Never infer
success from installation, local logs, exporter flush, HTTP 2xx, or any
uncorrelated trace. Probe success proves the controlled path only. Verify the
real user workflow separately through the completion gate below.

## Completion gate

After local Doctor passes and instrumentation is in place:

1. Show exact build, test, and real-workflow commands and obtain explicit user approval before running them.
2. Restart long-running processes, exercise a representative real workflow, and drain via flush/shutdown.
3. Verify readability and hierarchy via [`references/cli-readability-gate.md`](references/cli-readability-gate.md) (`neatlogs-cli` `0.4.0` with `--credential-source profile` or `NEATLOGS_TOKEN` — never send `nli_*` ingest keys to CLI reads) or the dashboard; report CLI readback **blocked** waiting on human OAuth login if only an SDK key exists.
4. Never infer success from installation, local logs, exporter flush, HTTP 2xx, or Doctor alone.

Keep credentials in the process environment only (never in commands, files, or output), run only approved idempotent checks without legacy marker-discovery, and report blockers with rollback/manual recovery steps instead of claiming completion on failure.

## Reference Docs

- Phase 0 pre-edit scan → [`references/phase-0-repo-scan.md`](references/phase-0-repo-scan.md)
- 6-level naming contract & root-span `neatlogs.session.name` → [`references/naming-6-level-contract.md`](references/naming-6-level-contract.md)
- Post-instrumentation CLI readability gate → [`references/cli-readability-gate.md`](references/cli-readability-gate.md)
- `init()` reference, env vars & PII masking → [`references/init-and-privacy.md`](references/init-and-privacy.md)
- Long-running servers & multi-project `Client` → [`references/servers-and-clients.md`](references/servers-and-clients.md)
- Sessions, end-users & W3C cross-process propagation → [`references/sessions-and-propagation.md`](references/sessions-and-propagation.md)
- Supported instrumentations & CrewAI routing → [`references/supported-instrumentations.md`](references/supported-instrumentations.md)
- Custom `@span` / `trace()` patterns → [`references/decorators-and-traces.md`](references/decorators-and-traces.md)
- Framework integrations → [`references/framework-integrations.md`](references/framework-integrations.md)
- Troubleshooting → [`references/troubleshooting.md`](references/troubleshooting.md)
- Multiple independent workflows in one process → use `neatlogs-multi-workflow`. Docs: https://docs.neatlogs.com/
