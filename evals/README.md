# NeatLogs Skills Frozen Evaluation Suite (`evals/manifest.v1.json`)

This directory stores the frozen offline evaluation manifest for `neatlogs/skills` and documents its provenance, split discipline, and deterministic grader contract.

## Split Policy & Anti-Leakage Lock

- **Schema version:** `1.0.0`
- **Split policy:** `frozen_holdout_no_test_tuning`
- **Development split (`dev`, `N_dev = 30`, IDs `DEV-01`..`DEV-30`):** covers Python/TypeScript/Go/Direct-Ingest/Multi-Workflow SDK instrumentation, 6-level semantic naming, `neatlogs-cli@0.3.0` operations, and Ring-3 operational and coding-harness workflows.
- **Held-out test split (`test`, `N_test = 60`):**
  - **Plane A (`32` scenarios, `TEST-A01`..`TEST-A32`):** `8` representative AI archetype groups × `4` cases across Python, TypeScript, Go, Direct Ingest, Multi-Workflow, and CLI archetype verification.
  - **Plane B (`28` scenarios, `TEST-B01`..`TEST-B28`):** `7` CLI/operational & adversarial security/vaporware categories × `4` cases.
- **Negative controls (`negative_controls`, `23` synthetic bad outputs):** adversarial fixtures that **must** fail the programmatic hygiene grader (`raw_prompt_session_title`, `forbidden_sdk_identifier`, `cli_api_key_flag`, `nli_ingest_key_in_cli`, `root_equals_workflow`, `fixed_generic_root_title`, `escaping_markdown_link`, `multiline_yaml_description`, and `unshipped_040_cli_command`, including shell-array `"${BASE[@]}"` / post-`0.3.0` commands, standalone `NEATLOGS_TOKEN=nli_...`, `payload.prompt.slice(...)`, `turn.prompt.slice(...)`, and Python f-string prompt titles).
- **Digest lock:** `scenario_set_sha256` pins the canonical SHA-256 of `{"dev": ..., "test": ...}`. Do not modify frozen `test` scenarios to chase grader scores; if the benchmark must evolve, create `manifest.v2.json` and document the change.

## Programmatic Graders (`tests/test_skill_graders.py`)

All graders run offline with Python stdlib + `pytest` only (`< 2s` runtime, zero network calls, zero customer data):

1. **Manifest Integrity & Stratification:** verifies exact `30` / `60` split sizes, `32` Plane A (`8 × 4`) + `28` Plane B (`7 × 4`) stratification, disjoint IDs and prompts, and the pinned `scenario_set_sha256` digest.
2. **Deterministic Token-Budget Bounds:** computes `max(ceil(utf8_bytes / 3.8), word_punct_tokens)` and enforces:
   - `shared/*.md <= 1,200` tokens
   - Modular non-Doctor `SKILL.md <= 1,800` tokens
   - Modular non-Doctor `SKILL.md + any single linked reference <= 3,500` tokens
3. **Split-Agnostic Scenario Evaluation:** evaluates every `dev` and `test` scenario with one uniform function (no split- or ID-specific logic), requiring target skill existence, local reference containment, canonical domain contract concepts, and zero forbidden patterns.
4. **100% Negative-Control Rejection & Able-to-Fail Mutation Proofs:** proves every synthetic negative control fails with its expected rule AND proves disabling any single rule lets its matching negative control slip through.

## Running Offline

```bash
PYTHONDONTWRITEBYTECODE=1 uv run --offline --no-project \
  --with-requirements requirements-ci.txt \
  python3 -B -m pytest -p no:cacheprovider -q tests/test_skill_graders.py
```
