# Changelog

All notable changes to the Neatlogs skill packages are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Added the modular `neatlogs-cli` skill grounded in shipped `neatlogs-cli@0.3.0` with 12 progressive-disclosure references (auth/profiles, trace/session readback, fleet cost/health, prompts/evals, and 8 archetype guides covering all 15 AI archetypes).
- Added four Ring-3 operational and coding-harness skills: `neatlogs-telemetry-audit`, `neatlogs-incident-triage`, `neatlogs-detection-engineering`, and `neatlogs-coding-harnesses`, registered in `.claude-plugin/marketplace.json` at `1.2.13`.
- Added the frozen evaluation manifest (`evals/manifest.v1.json`, `evals/README.md`) with `N_dev = 30` and held-out `N_test = 60` scenarios plus deterministic offline programmatic graders and negative-control tests (`tests/test_skill_graders.py`).
- Added a Public API and CLI skill aligned with the `neatlogs-app` staging contract: app-origin authentication, the separate `neatlogs-cli` package, safe trace reads, cursor pagination, and terminal trace states.

### Changed

- Converted `neatlogs-public-api-cli` into a self-contained `neatlogs-cli@0.3.0` compatibility and forwarding stub graduated to standard modular byte caps, and aligned `neatlogs-local-testing` to `neatlogs-cli@0.3.0`.
- Updated `shared/cli-readability-gate.md` (`traceName` / `name` JSON field names, `neatlogs-cli` vs. TS SDK binary disambiguation, and `neatlogs-ingest` Doctor skip note) and replaced remaining `"chat_turn"` / `"chat_request"` fixed root titles in Python sub-skill references.
- Pointed the primary SDK and direct-ingest skills to the supported public trace-read skill for post-instrumentation verification.
- Versioned the canonical telemetry contract at 2.2.0 with optional `neatlogs.session.name` (max 255 chars) and `neatlogs.session.*` / `neatlogs.end_user.*` compatibility patterns, alongside synced `shared/` Phase 0, 6-level naming, and CLI readability gates.

## [1.2.11] - 2026-10-02

### Changed

- Versioned the canonical telemetry contract at 2.1.0 with the additive `EVALUATOR` kind and `neatlogs.evaluator.*` namespace.

## [1.2.10] - 2026-09-25

### Changed

- Added EU ingest endpoint guidance for SDK setup, direct HTTP, and OTLP/gRPC examples.

## [1.2.9] - 2026-09-17

### Changed

- Added Vercel AI SDK v6 and v7 guidance for the unchanged `wrapAISDK(ai)` API, version-specific telemetry options, Node.js and adapter requirements, and complete reasoning and tool I/O verification.

## [1.2.8] - 2026-09-11

### Fixed

- Restored Go Google ADK instructions using the explicit private-provider `contrib/adk` integration, including model/tool capture, workflow I/O, A2A propagation, and duplicate-span safeguards.

## [1.2.7] - 2026-09-07

### Fixed

- Aligned Python and TypeScript root guidance with the backend: parentless LLM spans are valid roots, while standalone non-root manual spans receive one workflow parent.

## [1.2.6] - 2026-09-03

### Added

- Added one installed-SDK Doctor v2 safety gate to every Python, TypeScript, and Go instrumentation skill.
- Added the public Doctor v2 result schema, launch support manifest, and local/probe contract fixtures.
- Added release validation for Doctor status semantics, safe primitive details, exact four-span probe results, and forward-compatible reason codes.

### Fixed

- Removed superseded Wizard Doctor v1 commands and stale diagnostic-control-plane guidance.
- Replaced exact SDK patch allowlists with Doctor v2 capability checks that accept newer compatible releases and never downgrade an installation.
- Decoupled the Skills launch contract from Wizard release versions.
- Aligned success fixtures with SDK-emitted reason and remediation codes.
- Added platform-aware project-local TypeScript commands and a version-matched Go CLI installation path.
- Made skill publishing refuse an existing release tag instead of mutating a published version.

## [1.2.5] - 2026-09-03

### Fixed

- Removed the pre-edit Doctor requirement so a downloaded Skill can immediately instrument the requested code; Doctor remains a separate diagnostic workflow.
- Removed the retired TypeScript `traceContent` and `NEATLOGS_TRACE_CONTENT` guidance.
- Aligned TypeScript instrumentation guidance with the removed public registry: explicit wrappers, handlers, hooks, processors, and plugins are the only supported integration paths.

## [1.2.4] - 2026-08-19

### Added

- Documented `@neatlogs/codex` for tracing Codex coding sessions and distinguished it from the Agent Skills that teach coding agents to instrument user applications.

### Fixed

- Corrected TypeScript retriever documentation to use canonical `neatlogs.retriever.documents.N.{content,id,score,metadata}` attributes for every returned document without client-side truncation.
- Corrected direct-ingest guidance so standard `gen_ai.retrieval.documents` maps to the canonical aggregate `neatlogs.retriever.documents` attribute.
- Corrected Python evaluator guidance so ordinary custom evaluator and memory functions use supported `@span` kinds, while scoped evaluator traces are reserved for direct metadata or callbacks without a decorator boundary.
- Made live verification select the exact process-scoped marker trace, require the deployed hosted MCP contract, poll finalization, and inspect every paginated span without falling back to the latest project trace.

## [1.2.3] - 2026-08-19

### Added

- Added explicit completion gates across SDK and direct-ingest skills: build or typecheck changed code, restart the process that loads instrumentation, exercise a representative real path, and confirm the complete persisted trace in Neatlogs.
- Added coding-agent verification guidance that uses the hosted Neatlogs MCP tools, polls while processing is incomplete, paginates the entire span tree, and checks input/output on every non-LOG span.
- Added complete custom-instrumentation guidance for unsupported model providers, frameworks, vector databases, retrievers, rerankers, evaluators, guardrails, tools, embeddings, and custom orchestration.
- Added framework-specific composition rules for mixing wrappers, callbacks, hooks, processors, and instrumentors with custom workflow and operation spans.
- Added a generic retrieval-and-generation workflow example derived from the observed failure mode without retaining customer-specific names or environment details.

### Changed

- Made wrappers, callback handlers, hooks, processors, and framework instrumentors the sole owners of supported LLM calls; manual LLM spans are now reserved for raw or unsupported calls.
- Removed prompt-template rewrites and prompt-template-specific instrumentation from the Python and TypeScript guidance.
- Clarified when to use decorators versus scoped traces, including async, streaming, workflow, chain, tool, retrieval, embedding, reranking, evaluation, and guardrail boundaries.
- Updated Python LangChain/LangGraph guidance for synchronous and asynchronous graph invocations and handler placement at the graph boundary.
- Updated Go guidance for `WrapGenAI`, custom span helpers, initialization, identity, verification, and mixed supported/unsupported instrumentation.
- Standardized managed ingestion and MCP configuration on `https://ingest.neatlogs.com`; users do not pass an endpoint to SDK initialization.
- Replaced customer-specific recall terminology with a reusable retrieval-and-generation workflow.

### Fixed

- Fixed instructions that could create duplicate LLM spans by combining a supported wrapper/handler/hook/processor with a manual LLM decorator or trace.
- Fixed vague `trace()` guidance that implied scoped traces were only for grouping operations instead of representing specific custom span kinds and recording their canonical attributes.
- Fixed completion instructions that could let an agent stop after source edits or offline checks without rebuilding, restarting, exercising the actual path, and confirming live ingestion.
- Fixed guidance that could expose secrets or copy user environment details into skills, logs, examples, or generated instrumentation.
- Fixed legacy `neatlogs.retrieval.*` naming in favor of the canonical `neatlogs.retriever.*` namespace.

[Unreleased]: https://github.com/neatlogs/skills/compare/skills-v1.2.10...HEAD
[1.2.10]: https://github.com/neatlogs/skills/compare/skills-v1.2.9...skills-v1.2.10
[1.2.9]: https://github.com/neatlogs/skills/compare/skills-v1.2.8...skills-v1.2.9
[1.2.8]: https://github.com/neatlogs/skills/compare/skills-v1.2.7...skills-v1.2.8
[1.2.7]: https://github.com/neatlogs/skills/compare/skills-v1.2.6...skills-v1.2.7
[1.2.6]: https://github.com/neatlogs/skills/compare/skills-v1.2.5...skills-v1.2.6
[1.2.5]: https://github.com/neatlogs/skills/compare/skills-v1.2.4...skills-v1.2.5
[1.2.4]: https://github.com/neatlogs/skills/compare/skills-v1.2.3...skills-v1.2.4
[1.2.3]: https://github.com/neatlogs/skills/compare/skills-v1.2.2...skills-v1.2.3
