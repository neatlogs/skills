---
name: neatlogs-go
description: Use when adding neatlogs observability to a Go project — Google Gemini (genai), Google ADK, direct LLM/provider calls, retrieval, service boundaries, or custom code. Covers Init, WrapGenAI, the private-provider ADK integration, explicit span helpers, Trace, and Identify.
metadata:
  author: neatlogs
  language: go
  framework: genai
---

# Neatlogs Go Setup — `neatlogs-go`

The Go SDK uses a **private tracer provider**: `neatlogs.Init()` never touches process-global OTel state (`otel.SetTracerProvider` / `SetTextMapPropagator`). OTel-native frameworks are not auto-captured; instrument explicitly with `WrapGenAI()` (`contrib/genai`), `contrib/adk` (`InstrumentConfig` + `Run`), and explicit span helpers. Export is OTLP/HTTP protobuf.

For unsupported languages use `neatlogs-ingest` (`POST /v1/trace` JSON or OTLP/gRPC — never confuse `/v1/trace` with OTLP/HTTP `/v1/traces`). Module: `github.com/neatlogs/neatlogs-go` (Go 1.25+):

```bash
go get github.com/neatlogs/neatlogs-go
go get github.com/neatlogs/neatlogs-go/contrib/genai   # Gemini wrapper
go get github.com/neatlogs/neatlogs-go/contrib/adk     # Google ADK integration
```

Core API: `neatlogs.Init`, `neatlogs.Trace`, `neatlogs.StartSpan`, `neatlogs.Identify`, `nlgenai.WrapGenAI`, `nladk.InstrumentConfig`, `nladk.Run`, `neatlogs.StartLLMSpan`, `neatlogs.StartRetrieverSpan`, `neatlogs.StartToolSpanFromHeaders`, `neatlogs.InjectTraceContext`, and `neatlogs.ExtractTraceContext`.

## Core mechanism

1. **Phase 0 first**: Complete [`references/phase-0-repo-scan.md`](references/phase-0-repo-scan.md) (`file:line` census, `A1–A8` archetype, exclusions, naming blueprint) before editing.
2. **`Init` once at startup** and `defer shutdown(ctx)`:
   ```go
   shutdown, err := neatlogs.Init(ctx, neatlogs.Config{
       APIKey:       os.Getenv("NEATLOGS_API_KEY"),
       WorkflowName: "Support Service",
   })
   if err != nil { log.Fatal(err) }
   defer shutdown(ctx)
   ```
3. **Gemini (`contrib/genai`)**: `gc := nlgenai.WrapGenAI(client)` returns `*nlgenai.GenAIModels` (not `*genai.Client`), so call **`gc.GenerateContent(turnCtx, ...)` directly (NOT `gc.Models.GenerateContent`)**. It owns the canonical `llm` span — do not wrap calls through `gc` with `Trace` or `StartLLMSpan`.
   ```go
   runes := []rune(safeTopic)
   title := string(runes[:min(len(runes), 255)])
   turnCtx := neatlogs.Identify(ctx, neatlogs.IdentifyOptions{SessionID: sessionID, EndUserID: userID})
   turnCtx, _, end := neatlogs.StartSpan(turnCtx, fmt.Sprintf("%s · Turn %d", title, turn), "workflow", attribute.String("neatlogs.session.name", title))
   defer end()
   ```
4. **Google ADK (`contrib/adk`)**: combine `nladk.InstrumentConfig(llmagent.Config{...})` (model/tool spans) and `nladk.Run(ctx, runner, userID, sessionID, message, agent.RunConfig{})` (workflow root, identity, I/O, private context). For remote ADK A2A agents, use `A2AHTTPClient`, `A2AHandler`, `A2ABeforeRequest`, and `A2AAfterRequest`. These helpers do not create HTTP spans.
5. **Direct calls & custom boundaries**: use `neatlogs.StartLLMSpan`, `neatlogs.StartRetrieverSpan` (canonical `neatlogs.retriever.*`), `neatlogs.StartSpan`, or `neatlogs.Trace`.

## Steps & References

0. **Phase 0 scan & naming blueprint** → [`references/phase-0-repo-scan.md`](references/phase-0-repo-scan.md) & [`references/naming-6-level-contract.md`](references/naming-6-level-contract.md)
1. **Install** → [`references/1-install.md`](references/1-install.md)
2. **Add `Init` (+ `defer shutdown`)** → [`references/2-add-init.md`](references/2-add-init.md) & [`references/init-config-and-verify.md`](references/init-config-and-verify.md)
3. **Set environment variables** → [`references/3-set-env.md`](references/3-set-env.md)
4. **Instrument Gemini, Google ADK, or direct calls** → [`references/4-wrap-genai-adk.md`](references/4-wrap-genai-adk.md)
5. **Trace custom code** → [`references/5-trace-custom-code.md`](references/5-trace-custom-code.md)
6. **Sessions & end-users (`Identify`)** → [`references/sessions-and-end-users.md`](references/sessions-and-end-users.md)
7. **Post-instrumentation CLI readability proof** → [`references/cli-readability-gate.md`](references/cli-readability-gate.md)

## Rules (apply to ALL steps)

- `Init` is single-shot and requires `NEATLOGS_API_KEY` (via `os.Getenv`, never hardcoded); always `defer shutdown(ctx)`.
- **One capture owner per call**: never add `StartLLMSpan` or `WrapModel` around `WrapGenAI` or `nladk.InstrumentConfig`.
- **Private provider & context**: propagate `ctx` returned by `Identify`, `Trace`, or `StartSpan` down every call and goroutine.
- **Region endpoint**: set `Endpoint: "https://eu.ingest.neatlogs.com"` for EU projects; omit `Endpoint` and `NEATLOGS_ENDPOINT` for other managed projects; preserve explicit self-hosted endpoints.
- **Multiple workflows & 6-level naming**: keep `WorkflowName` low-cardinality (`2–25`/project) via `Init` or a per-feature `neatlogs.NewClient(ctx, neatlogs.Config{WorkflowName: workflowLabel, ...})` + `client.Context(ctx)` (span `neatlogs.workflow.name` does not override `Init`), and set a distinct per-turn title + PII-safe session title via `neatlogs.StartSpan(ctx, turnTitle, "workflow", attribute.String("neatlogs.session.name", safeTitle))`. See `neatlogs-multi-workflow`.

## Safety gate

Before any edit, confirm this service is Go. Identify the Go package manager
and toolchain from `go.mod`, `go.work`, and `go.sum`. Resolve the installed
SDK module version without changing dependencies:

```bash
go list -m -f '{{.Version}}' github.com/neatlogs/neatlogs-go
```

A Go module dependency does not install its CLI. `neatlogs doctor` comes from `github.com/neatlogs/neatlogs-go/cmd/neatlogs` (distinct from standalone npm `neatlogs-cli@0.4.0`). If the `neatlogs` binary is
missing, check the canonical module tags for the latest published stable
release. If the project uses an older release that lacks Doctor v2, show the
exact module-upgrade command and obtain explicit user approval before running
it. Accept newer compatible releases and never downgrade one. After resolving
the project module version, replace `<resolved-module-version>` below with that
exact value. Show the command and obtain separate explicit user approval:

```bash
go install github.com/neatlogs/neatlogs-go/cmd/neatlogs@<resolved-module-version>
```

Do not substitute `go run`, `@latest`, `npx`, a Wizard command, or an
unversioned download. The approved `go install` command must use the same
version as the project module. Then run the installed Doctor binary:

```bash
neatlogs doctor --local --json
```

Local mode must be read-only and network-free. It requires no credential and
must not change source or configuration. Require `format_version:
"neatlogs.doctor/v2"`, `runtime.language: "go"`, and
`runtime.schema_version: "2"`. Require that the binary and project module
versions match. Treat `runtime.sdk_version` as identity evidence, not as an
exact-version allowlist.

If the command is missing or its result has the wrong format, language, schema,
or module identity, fail closed. If the installed release is already the latest
published stable release but lacks Doctor v2, stop and give safe manual/support
remediation. Rerun local Doctor after an approved upgrade or CLI installation.
Do not edit while this gate is unresolved.

A local `pass` proves only that the installed SDK produced and validated its
controlled in-process envelope. It does not prove that the application is
instrumented, that anything was exported, or that a hosted trace is visible.
Preserve every `reason_code` and `remediation_code` exactly. Treat a warning,
failure, or unknown future code as manual/support remediation unless the code is
explicitly safe/fixable here. The only source fixes allowed by this gate are:

- `INSTRUMENTOR_INACTIVE`: apply only this skill's documented initialization or
  wrapper/helper step.
- `ROOT_MISSING`: add only the already-requested, documented workflow boundary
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
neatlogs doctor --probe --json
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

1. Show exact `go test ./...`, `go build ./...`, and real-workflow commands and obtain explicit user approval before running them.
2. Restart long-running processes, exercise a representative real workflow, and confirm deferred shutdown drains spans (see [`references/init-config-and-verify.md`](references/init-config-and-verify.md)).
3. Verify readability and hierarchy via [`references/cli-readability-gate.md`](references/cli-readability-gate.md) (`neatlogs-cli` `0.4.0` with `--credential-source profile` or `NEATLOGS_TOKEN` — never send `nli_*` ingest keys to CLI reads) or the dashboard; report CLI readback **blocked** waiting on human OAuth login if only an SDK key exists.
4. Never infer success from installation, local logs, exporter flush, HTTP 2xx, or Doctor alone.

Keep credentials in the process environment only (never in commands, files, or output), run only approved idempotent checks without legacy marker-discovery, and report blockers with rollback/manual recovery steps instead of claiming completion on failure.
