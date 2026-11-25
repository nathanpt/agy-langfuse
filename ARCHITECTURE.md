# ARCHITECTURE — agy-langfuse

**Current state:** feature-001 (hook-only skeleton in `plugin/`) and feature-002 (the live hook contract: metadata-only diagnostic log, stdout, exit code, fail-open — verified by `probes/live_gate.py`) are implemented and live-verified. Langfuse ingestion, transcript reads, and configuration do not exist yet. This document describes the planned system and the boundaries that constrain it.

## What this system is

A hook-only plugin loaded by the Antigravity CLI (`agy` 1.5.16) that emits Langfuse observations over direct REST ingestion. Nothing runs between hooks; there is no daemon, no collector, no wrapper process.

```mermaid
flowchart LR
    A["agy session (host, unmodified)"] -->|"SessionStart / PostInvocation /<br/>PostToolUse / Stop (stdin JSON)"| B["hook process<br/>(our plugin, <30s, exit 0)"]
    B -->|"bounded tail read"| T["transcript_full.jsonl<br/>(~/.gemini/antigravity-cli/brain/&lt;cid&gt;/...)"]
    B -->|"redaction + batch"| L["POST /api/public/ingestion<br/>(self-hosted Langfuse, config only)"]
```

## Components

- **Hook handlers** — four registered hooks (`SessionStart`, `PostInvocation`, `PostToolUse`, `Stop`). `PreToolUse` is deliberately not registered (its missing-`decision` behavior fail-closes to DENY; see ADR-0003). Every handler reads stdin with a 1 MiB keep-and-drain bound, exits 0 on every path (any handler error is swallowed before the single `{}` write), writes only that hook response JSON to stdout, and appends one diagnostic line per event to `hooklog.ndjson` in the plugin directory: `{"hook", "ts", "payload"}`. `payload` is an allow-listed metadata view: `lastUserInput`, `toolCall.args`, and `error` become `[redacted …]` markers, path fields and unknown keys are dropped, and an unreadable payload is `null`. The contract is pinned by `tests/test_hook.py` and `probes/live_gate.py`.
- **Transcript reader (isolated parser)** — on `PostInvocation`, reads a bounded tail of the `transcriptPath` file and matches the record `step_index == initialNumSteps`, `source == MODEL`, `type == PLANNER_RESPONSE`, `status == DONE`. Any absence, lateness, unparsable line, or schema drift is a parse failure, never an estimate (ADR-0001).
- **Identity assembler** — deterministic IDs: trace = `conversationId`; generation = hash(`conversationId` + record `step_index`); tool observation = `toolCall.id` when present, else hash(`conversationId` + `stepIdx`). Replays and resumes re-derive the same IDs; Langfuse upserts by ID.
- **Ingestion transport** — one bounded batch per hook invocation to `POST /api/public/ingestion` (Basic auth, 10 s timeout, ≤2 attempts, host-redacted error strings). A 404/410 response is the trigger to switch the encoder to the OTLP endpoint (ADR-0002). No local queue or sent-state file; delivery dedupe is server-side upsert.

## Boundaries and where the truth lives

| Boundary | Contract source | Stability |
|---|---|---|
| `agy` hook payloads | `docs/references/agy-1.5.16-bundled-docs/hooks.md` (versioned copy of agy's own bundled docs) + probe fixtures | Documented, version-pinned; revalidate per agy release |
| Transcript record schema | `docs/references/probe-artifacts/sanitized-sample-*.jsonl` | **Undocumented internal format** — the only such dependency; isolated in the parser |
| Langfuse ingestion | Langfuse docs; server version not yet verified | Server-version dependent (REST vs OTLP default) |

**Storage locations:** the transcript lives on this host under `~/.gemini/antigravity-cli/brain/<conversationId>/.system_generated/logs/transcript_full.jsonl` (read-only to us). The Langfuse server is an external self-hosted instance whose address exists only in runtime config — never in code. The plugin keeps no state — no queue, no database, no sent-state file. Its only file is the append-only diagnostic log `hooklog.ndjson` next to the installed `hook.py` (metadata-only; not rotated).

## Invariants

- Interactive `agy` behavior is unchanged: fail-open handlers, empty/valid JSON on stdout, bounded work.
- Unknown is a first-class state: absent usage emits `captureStatus: unavailable` (level WARNING), never zeros; thinking and cache-write tokens are unknown in TUI mode.
- Metadata-only: redaction always on, size-capped; error text is content.
- Cost is emitted only with provenance-labeled resolution (`metadata.pricingSource`); subscription-billed turns carry no `costDetails`.
- Duplicate suppression is server-side (deterministic IDs + upsert); no client-side sent-tracking.

## Where an agent should look next

1. `docs/design.md` — first working slice + acceptance criteria.
2. `docs/feature-list.json` — pick the highest-priority incomplete feature.
3. `docs/research-findings.md` — gotchas (arg-order trap, `transcriptPath` points to `transcript_full.jsonl`, cache 0 is volatile) that must survive into code.
