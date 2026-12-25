---
name: neatlogs-ts
description: Instrument TypeScript and Node.js LLM or agent applications with NeatLogs for tracing, monitoring, debugging, spans, and provider or framework observability.
---

# NeatLogs TypeScript SDK — Agent Skill

NeatLogs auto-instruments LLM calls, agent frameworks, and custom code with core exports: `init()`, `flush()`, `shutdown()`, `span()`, `Span()`, `trace()`, `identify()`, `setTraceInput()`, `setTraceOutput()`, and `log()`.

## Installation

Always install the latest published version (never pin an older release):

```bash
npm install neatlogs@latest
# pnpm add neatlogs@latest · yarn add neatlogs@latest · bun add neatlogs@latest
```

Requires Node.js >= 18.

## Core Principles

1. **Phase 0 first**: Complete [Phase 0 repo scan](references/phase-0-repo-scan.md) (`file:line` census, `A1–A8` archetype, exclusions, naming blueprint) before editing code.
2. **Per-instance helpers (no import-order hacks)**: Use explicit `wrap*` / handler / hook / processor helpers from [supported instrumentations](references/supported-instrumentations.md). **NEVER pass `instrumentations: [...]`** — that option is removed and throws a configuration error.
3. **Async lifecycle**: `init()`, `flush()`, and `shutdown()` are async and must be awaited. Scripts call `await flush()` then `await shutdown()` at exit; servers call `await init()` once at startup and flush/shutdown once at shutdown.
4. **One capture owner per operation**: Wrappers/handlers/hooks/processors own the spans they capture. Use `span()` for your own orchestration; use `trace()` for custom attributes or raw/unsupported calls only.
5. **Private OTel isolation & single-shot `init()`**: `init()` configures a private `TracerProvider` (never registered globally) and is single-shot — see [isolation & sessions](references/isolation-and-sessions.md). Always use named imports from `'neatlogs'`.
6. **6-level naming & trace I/O**: Follow [6-level naming contract](references/naming-6-level-contract.md) (`2–25` workflows/project, immutable `sessionId` + optional `parentSessionId`, PII-safe `neatlogs.session.name` `<= 255` scalars, distinct per-turn root titles). When opening a new child `sessionId` from inbound W3C headers, wrap the child `WORKFLOW` root in the callback form `await extractTraceContext(headers, () => trace({ name: ..., kind: 'WORKFLOW', sessionId: childSessionId, parentSessionId, attributes: { 'neatlogs.session.name': childSafeTitle } }, async () => ...))` so it sets a fresh `neatlogs.session.name`. Use `setTraceInput(value)` and `setTraceOutput(value)` inside `trace()`, `span()`, LangGraph `langchainHandler()`, or OpenAI Agents `openaiAgentsProcessor()` when raw arguments or status objects aren't readable (check the installed SDK exports `setTraceInput`; otherwise wrap in `trace()` and use `setTraceOutput` — see [isolation & sessions](references/isolation-and-sessions.md)).
7. **Region & transport**: For EU projects set `endpoint: 'https://eu.ingest.neatlogs.com'`; omit `endpoint`, `baseUrl`, and `NEATLOGS_ENDPOINT` for other managed projects; preserve explicit self-hosted endpoints. For unsupported languages use `neatlogs-ingest` (`POST /v1/trace` JSON or OTLP/gRPC — never confuse `/v1/trace` with OTLP/HTTP `/v1/traces`).

## Quick Start

```typescript
import { init, wrapOpenAI, trace, flush, shutdown } from 'neatlogs';
import { OpenAI } from 'openai';

await init({
  apiKey: process.env.NEATLOGS_API_KEY ?? '',
  workflowName: 'Support Copilot',
});

const client = wrapOpenAI(new OpenAI());

async function handleTurn(query: string, sessionId: string, userId: string, safeTopic: string, turn: number) {
  const title = Array.from(safeTopic).slice(0, 255).join('');
  return trace(
    {
      kind: 'WORKFLOW',
      name: `${title} · Turn ${turn}`,
      sessionId,
      endUserId: userId,
      attributes: { 'neatlogs.session.name': title },
    },
    async () => {
      const response = await client.chat.completions.create({
        model: 'gpt-4o',
        messages: [{ role: 'user', content: query }],
      });
      return response.choices[0].message.content;
    },
  );
}

await handleTurn('Hello!', 'ses_4821', 'usr_42', 'Support inquiry', 1);
await flush();
await shutdown();
```

## Instrumentation Workflow

1. **Scan (Phase 0)**: Record entry points, `A1–A8` archetype, exclusions (`/health`, CRUD), and naming blueprint per [`references/phase-0-repo-scan.md`](references/phase-0-repo-scan.md).
2. **Safety gate**: Run the project-local Doctor command below before editing.
3. **Instrument**: Attach the single capture owner ([supported instrumentations](references/supported-instrumentations.md)), add `span()` / `trace()` for orchestration and [6-level naming](references/naming-6-level-contract.md), and bind session/end-user identity ([isolation & sessions](references/isolation-and-sessions.md)). See [retrieval-generation workflow](references/retrieval-generation-workflow.md) for a Next.js RAG example.
4. **Verify**: Run approved build/typecheck/tests, Doctor probe (when approved), and [CLI readability gate](references/cli-readability-gate.md).

## Safety gate

Before any edit, confirm this service is TypeScript/Node.js. Identify its
package manager from the manifest and lockfile, then read the declared and
installed SDK version. Do not install or change dependencies during this
inspection. Run exactly one project-local command for the detected package
manager:

```text
npm:  npm exec --offline --no -- neatlogs doctor --local --json
pnpm: pnpm exec neatlogs doctor --local --json
Yarn: yarn run neatlogs doctor --local --json
Bun:  bun --no-install run neatlogs doctor --local --json
```

These commands run `neatlogs doctor` from the project-local `neatlogs` TS SDK package (not standalone `neatlogs-cli@0.4.0`) and let the package manager select the platform-specific local executable, including the Windows shim. Do not substitute `npx`, `pnpm dlx`,
`yarn dlx`, `bunx`, a Wizard command, or another downloaded Doctor. Local
mode must be read-only and network-free. It requires no credential and must not
change source or configuration. Require `format_version:
"neatlogs.doctor/v2"`, `runtime.language: "typescript"`, and
`runtime.schema_version: "2"`. Compare `runtime.sdk_version` with the
installed project package to prove that the runner did not select another copy.
Do not compare it with one hardcoded patch version.

If the command is missing or its result has the wrong format, language, schema,
or installed-package identity, fail closed. Check the canonical package
registry for the latest published stable release. If the project uses an older
release, show the exact upgrade command for the detected package manager and
obtain explicit user approval before running it. Accept newer compatible
releases and never downgrade one. If the installed release is already current
but lacks Doctor v2, stop and give safe manual/support remediation. Rerun local
Doctor after any approved upgrade. Do not edit while this gate is unresolved.

A local `pass` proves only that the installed SDK produced and validated its
controlled in-process envelope. It does not prove that the application is
instrumented, that anything was exported, or that a hosted trace is visible.
Preserve every `reason_code` and `remediation_code` exactly. Treat a warning,
failure, or unknown future code as manual/support remediation unless the code is
explicitly safe/fixable here. The only source fixes allowed by this gate are:

- `INSTRUMENTOR_INACTIVE`: apply only this skill's documented initialization or
  wrapper/hook step.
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

Run the matching project-local command:

```text
npm:  npm exec --offline --no -- neatlogs doctor --probe --json
pnpm: pnpm exec neatlogs doctor --probe --json
Yarn: yarn run neatlogs doctor --probe --json
Bun:  bun --no-install run neatlogs doctor --probe --json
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
2. Restart long-running processes, exercise a representative real workflow, and await flush/shutdown cleanly.
3. Verify readability and hierarchy via [`references/cli-readability-gate.md`](references/cli-readability-gate.md) (`neatlogs-cli` `0.4.0` with `--credential-source profile` or `NEATLOGS_TOKEN` — never send `nli_*` ingest keys to CLI reads) or the dashboard; report CLI readback **blocked** waiting on human OAuth login if only an SDK key exists.
4. Never infer success from installation, local logs, exporter flush, HTTP 2xx, or Doctor alone.

Keep credentials in the process environment only (never in commands, files, or output), run only approved idempotent checks without legacy marker-discovery, and report blockers with rollback/manual recovery steps instead of claiming completion on failure.

## Reference Docs

- Phase 0 pre-edit scan → [`references/phase-0-repo-scan.md`](references/phase-0-repo-scan.md)
- 6-level naming contract & root-span `neatlogs.session.name` → [`references/naming-6-level-contract.md`](references/naming-6-level-contract.md)
- Post-instrumentation CLI readability gate → [`references/cli-readability-gate.md`](references/cli-readability-gate.md)
- `init()` reference, env vars & PII masking → [`references/init-and-privacy.md`](references/init-and-privacy.md)
- OTel isolation, `setTraceInput`/`setTraceOutput` & sessions → [`references/isolation-and-sessions.md`](references/isolation-and-sessions.md)
- Supported instrumentations → [`references/supported-instrumentations.md`](references/supported-instrumentations.md)
- Custom `span()` / `Span()` / `trace()` → [`references/decorators-and-traces.md`](references/decorators-and-traces.md)
- Raw HTTP LLM calls (`fetch`/undici/axios) → [`references/raw-http-llm.md`](references/raw-http-llm.md)
- Framework integrations → [`references/framework-integrations.md`](references/framework-integrations.md)
- Troubleshooting → [`references/troubleshooting.md`](references/troubleshooting.md)
- Multiple independent workflows in one process → use `neatlogs-multi-workflow`. Docs: https://docs.neatlogs.com/
