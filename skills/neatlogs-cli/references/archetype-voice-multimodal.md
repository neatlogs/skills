# Archetypes 9 & 10: Realtime Voice & Vision / Document Multimodal (`neatlogs-cli@0.3.0`)

Operational verification guide for **Archetype 9 (Realtime Voice / Audio Agent)** and **Archetype 10 (Vision / Document Multimodal Pipeline)**.

## 1. Expected Span Hierarchy

### Archetype 9 — Realtime Voice / Audio Agent
One conversational utterance/exchange = one trace, all grouped under the call's immutable `session_id`:
```text
WORKFLOW  "Call #4412 (Support) · Turn 4"      (session_id=call_4412, workflow="Voice Concierge")
  ├── TOOL  "stt_transcribe"                   (ASR latency, language, duration_ms; no raw PII audio)
  ├── AGENT "dialog_manager"
  │     ├── LLM   "gpt-4o-realtime"            (TTFT, audio/text token counts, barge-in metadata)
  │     └── TOOL  "lookup_appointment"         (linked tool execution)
  └── TOOL  "tts_synthesize"                   (synthesis latency, voice model, output duration)
```
For full-duplex speech-to-speech models without separate STT/TTS, keep one `LLM` span per turn with turn-boundary timestamps and barge-in/interrupt outcome recorded cleanly.

### Archetype 10 — Vision / Document Multimodal Pipeline
```text
WORKFLOW  "Claim packet #778 · Page batch 1"   (session_id=claim_778, workflow="Document Intake")
  ├── CHAIN "ingest_preprocess"
  │     ├── TOOL "pdf_split_pages"             (page count, MIME types, bounded safe metadata)
  │     └── TOOL "ocr_extract"                 (optional OCR fallback)
  ├── LLM   "gemini-2.5-pro"                   (multimodal image/PDF parts; media refs, not huge base64 dumps)
  └── GUARDRAIL "schema_and_pii_check"         (validates structured JSON output & redaction)
```

## 2. 6-Level Semantic Naming & Media Hygiene Rules

- **Workflow (`neatlogs.workflow.name`):** `"Voice Concierge"`, `"Document Intake"` (`2–25`/project).
- **Session (`neatlogs.session.id` + `neatlogs.session.name`):** immutable call/document job ID; PII-safe root-only `neatlogs.session.name` (`<= 255` scalars, e.g. `"Call #4412 (Support)"` or `"Claim packet #778"`—never caller phone numbers, raw transcripts, or patient/customer names).
- **Trace Title (root `span.name`):** `"<Safe Title> · Turn <N>"` or `"<Document Batch> · Pass <N>"`.
- **Media payload discipline:** preserve multimodal references cleanly without blowing span attribute size budgets or leaking unredacted PII audio/images into span metadata.

## 3. `neatlogs-cli@0.3.0` Inspection Commands

```bash
BASE=(neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" \
  --credential-source profile --project "$NEATLOGS_CLI_PROJECT")

# 1. Verify call / document-job turns group under one sessionId
"${BASE[@]}" sessions get '<session-id>' --limit 30 --json

# 2. Check end-to-end waterfall, media summary items, and latency breakdown
"${BASE[@]}" traces context '<trace-id>' --wait --json

# 3. Inspect span-level latency (STT vs LLM vs TTS, or OCR vs Vision LLM)
"${BASE[@]}" traces spans list '<trace-id>' --limit 50 --json

# 4. Inspect authorized multimodal payload manifest when debugging image/audio extraction
"${BASE[@]}" traces payload '<trace-id>' '<span-id>' \
  --fields input,output --include-media --json

# 5. Track P95/mean latency and cost spikes across voice/vision workflows
"${BASE[@]}" analytics time --from '<rfc3339-start>' --to '<rfc3339-end>' \
  --workflow 'Voice Concierge' --json
"${BASE[@]}" analytics cost --from '<rfc3339-start>' --to '<rfc3339-end>' \
  --workflow 'Document Intake' --json
```

## 4. Failure Signatures & Remediation Signals

| Symptom in `0.3.0` output | Root cause | Fix |
| --- | --- | --- |
| Single 20-minute voice trace with 40+ interleaved `LLM` spans | Entire WebSocket call kept open in one `WORKFLOW` root | Emit one `WORKFLOW` trace per utterance turn under a shared `session_id` |
| Interrupted barge-in turn missing `LLM` output or hanging open | Stream abandoned without closing span on cancel/interrupt | Close span in cancel/`finally` handler with partial output & barge-in status |
| `traces context` shows `media: []` on a vision call | Multimodal message parts stripped or flattened to empty text | Preserve provider multimodal part structure or supported SDK wrapper |
| `finalization_status: "dlq"` on large multi-page PDF trace | Oversized raw base64 payloads exceeded span/trace byte ceiling | Bound per-page chunking or use supported media offload instead of raw base64 attributes |
| `analytics time` spikes while `LLM` duration stays flat | Bottleneck is uninstrumented STT/TTS or PDF rendering | Wrap STT, TTS, and OCR/PDF steps in explicit `TOOL` spans |
