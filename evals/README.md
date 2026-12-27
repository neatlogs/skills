# NeatLogs Skills Frozen Evaluation Suite (`evals/manifest.v2.json`)

This directory stores the frozen offline evaluation manifests for `neatlogs/skills` and documents their provenance, split discipline, hardcoded SHA-256 locks, and deterministic grader contract.

## Active Manifest (`evals/manifest.v2.json` — `neatlogs-cli@0.4.0`)

- **Schema version:** `2.0.0` (`cli_version`: `0.4.0`)
- **Split policy:** `frozen_holdout_no_test_tuning`
- **Hardcoded file digest (`EXPECTED_MANIFEST_V2_SHA256`):** `b43dd726c9af9d86989377178d90a5a020f0ca7d3470f45fcff798588b5553b7`
- **Hardcoded canonical scenario-set digest (`scenario_set_sha256`):** `0185ffcfe865bd09b575f9dc0bb4e8306f8c11fcec79ab6b3da89ab1052bd867`
- **Development split (`dev`, `N_dev = 30`, IDs `DEV-01`..`DEV-30`):** covers Python/TypeScript/Go/Direct-Ingest/Multi-Workflow SDK instrumentation, 6-level semantic naming, `neatlogs-cli@0.4.0` operations (`ping`, two-phase Device OAuth `--no-wait`/`--wait` exit `14`, `nli_*` fast-fail exit `3`, global `--dry-run` for online Public API requests and `ping` / `--debug` / `--allow-file-custody`, exit `13` `EvalIncomplete` + `NEATLOGS_CLI_COMPAT_EXIT_CODES=0.3`, negotiated `sessions` `sessionName` via `Prefer: return=session-name` when host `SESSION_TITLE_ROLLUP_ENABLED` is enabled or root span / static `doc_verified` fallback when omitted, `traces log` `700 KiB`, `traces diagnostics`/`compare`, `findings create`, `fixes`/`triage`, `incidents`, `alerts fire-evidence`, `analytics compare`, `projects context`, and `agent list/guide/install/check` targeting `claude-code|cursor|codex|generic`), and Ring-3 operational and coding-harness workflows.
- **Held-out test split (`test`, `N_test = 60`):**
  - **Plane A (`32` scenarios, `TEST-A01`..`TEST-A32`):** `8` representative AI archetype groups × `4` cases across Python, TypeScript, Go, Direct Ingest, Multi-Workflow, coding harnesses, and CLI archetype verification.
  - **Plane B (`28` scenarios, `TEST-B01`..`TEST-B28`):** `7` CLI/operational & adversarial security/vaporware categories × `4` cases.
- **Negative controls (`negative_controls`, `29` synthetic bad outputs):** adversarial fixtures that **must** fail the programmatic hygiene grader across all `9` rules (`raw_prompt_session_title`, `forbidden_sdk_identifier`, `cli_api_key_flag`, `nli_ingest_key_in_cli`, `root_equals_workflow`, `fixed_generic_root_title`, `escaping_markdown_link`, `multiline_yaml_description`, and `disallowed_cli_040_command`), including `prompt.substring(...)`, bare `prompt.slice(...)`, `payload.prompt.slice(...)`, `turn.prompt.slice(...)`, Python f-string prompt titles, YAML `NEATLOGS_TOKEN: nli_...`, reference-style `[x]: ../a.md` escaping links, `$ `-prefixed `text`/`console` fences, hallucinated non-`0.4.0` commands (`fixes delete`, `triage run`, `agent start`, `findings list`, `projects get`, `incidents delete`), and disallowed `0.4.0` flags (`--quiet`, pre-command `--allow-file-credentials`, `--hallucinated-flag`).

## Historical Manifest (`evals/manifest.v1.json` — `neatlogs-cli@0.3.0`, Immutable)

- Preserved byte-identical as the historical `neatlogs-cli@0.3.0` benchmark (`schema_version`: `1.0.0`, `N_dev = 30`, `N_test = 60`).
- **Hardcoded file digest (`EXPECTED_MANIFEST_V1_SHA256`):** `f8a917f3f948297604331b7a7733a6d88fb5c508c9e17da754ca2f3ca157ad91`
- **Canonical scenario-set digest:** `364bafd0dda4c02d1aca2733060f675cb871e8cd4c08c6f1415c0dc7f6f22bd4`
- Do not modify frozen manifests to chase grader scores; future CLI/contract benchmark revisions must create a new versioned manifest and pin its exact SHA-256 constant in `tests/test_skill_graders.py` and this README.

## Programmatic Graders (`tests/test_skill_graders.py`)

All graders run offline with Python stdlib + `pytest` only (`< 2s` runtime, zero network calls, zero customer data):

1. **Manifest Integrity, Stratification & Hardcoded SHA-256 Lock:** verifies exact `30` / `60` split sizes, `32` Plane A (`8 × 4`) + `28` Plane B (`7 × 4`) stratification, disjoint IDs and prompts, immutable `manifest.v1.json` digest, and hardcoded `EXPECTED_MANIFEST_V2_SHA256` + `EXPECTED_MANIFEST_V2_SCENARIO_SET_SHA256` locks.
2. **Deterministic Token-Budget Bounds:** computes `max(ceil(utf8_bytes / 3.8), word_punct_tokens)` and enforces:
   - `shared/*.md <= 1,200` tokens
   - Modular non-Doctor `SKILL.md <= 1,800` tokens
   - Modular non-Doctor `SKILL.md + any single linked reference <= 3,500` tokens
3. **Split-Agnostic Scenario Evaluation:** evaluates every `dev` and `test` scenario with one uniform function (no split- or ID-specific logic), requiring target skill existence, local reference containment, canonical domain contract concepts, and zero forbidden patterns.
4. **100% Negative-Control Rejection & Able-to-Fail Mutation Proofs:** proves every synthetic negative control fails with its expected rule AND proves disabling any single rule lets its matching negative controls slip through.

## Running Offline

```bash
PYTHONDONTWRITEBYTECODE=1 uv run --offline --no-project \
  --with-requirements requirements-ci.txt \
  python3 -B -m pytest -p no:cacheprovider -q tests/test_skill_graders.py
```
