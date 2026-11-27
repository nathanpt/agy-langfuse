# ARCHITECTURE — agy-langfuse

**Current state:** features 001–007 are implemented and live-verified by `probes/live_gate.py` on agy 1.5.16 and Langfuse 4.72.0: the hook skeleton, the live hook contract, the OTLP export that opens one trace per conversation and lets later hooks join it, the token usage each model call's generation takes from its transcript record, the status and step index each tool call's observation carries, the outcome each turn ending records, and the resume: a conversation resumed with `--conversation` stays in its trace and adds only its new units. The error path of 006 is proven live by one replayed payload, because agy has not been seen to state an error to a `Stop` hook. This document describes the system and the boundaries that constrain it.

## What this system is

A hook-only plugin loaded by the Antigravity CLI (`agy` 1.5.16) that exports one OpenTelemetry span per hook to a self-hosted Langfuse v4 over OTLP/HTTP. Nothing runs between hooks; there is no daemon, no collector, no wrapper process.

```mermaid
flowchart LR
    A["agy session (host, unmodified)"] -->|"SessionStart / PostInvocation /<br/>PostToolUse / Stop (stdin JSON)"| B["hook process<br/>(our plugin, <30s, exit 0)"]
    B -->|"bounded tail read"| T["transcript_full.jsonl<br/>(~/.gemini/antigravity-cli/brain/&lt;cid&gt;/...)"]
    B -->|"one OTLP/HTTP JSON span, metadata only"| L["POST /api/public/otel/v1/traces<br/>(self-hosted Langfuse v4, config only)"]
```

## Components

- **Hook handlers** — four registered hooks (`SessionStart`, `PostInvocation`, `PostToolUse`, `Stop`). `PreToolUse` is deliberately not registered (its missing-`decision` behavior fail-closes to DENY; see ADR-0003). Every handler reads stdin with a 1 MiB keep-and-drain bound, exits 0 on every path (any handler error is swallowed before the single `{}` write), writes only that hook response JSON to stdout, and appends one diagnostic line per event to `hooklog.ndjson` in the plugin directory: `{"hook", "ts", "payload", "send"}`, plus `"usage"` on `PostInvocation` lines (the counters and model of the matched record, or `status: unavailable` with a fixed reason), `"tool"` on `PostToolUse` lines (`status`: `ok` or `failed`, as the payload's `error` field states it), and `"stop"` on `Stop` lines (`status`: `ok`, `error`, or `unavailable`, as the payload states an error or not). `payload` is an allow-listed metadata view: `lastUserInput`, `toolCall.args`, and `error` become `[redacted …]` markers, path fields and unknown keys are dropped, and an unreadable payload is `null`. `send` is what became of the export: `status` (a fixed word), `attempts`, `ms`. The contract is pinned by `tests/test_hook.py` and `probes/live_gate.py`.
- **Transcript reader (isolated parser)** — on `PostInvocation`, reads the last 4 MiB of the `transcriptPath` file and takes the newest complete record whose `step_index` equals `initialNumSteps` — or, when that record is the system message agy puts under the first invocation of a resumed conversation, the record at the next index. The record counts only as `source = MODEL`, `type = PLANNER_RESPONSE`, `status = DONE`, with `input_tokens`, `output_tokens`, and `cache_read_tokens` as non-negative integers; its counters and its `model` are the only values that leave the reader. An absent or unreadable file, a late or absent record, a cut or corrupt line, or a field of another type is unknown — never an estimate or a zero (ADR-0001): the generation is still exported, as a warning without usage.
- **Tool status** — on `PostToolUse`, the documented `error` field states the outcome: absent, null, or empty is `ok`; anything else is `failed`. The span carries `langfuse.observation.metadata.toolStatus` and, for a non-negative integer `stepIdx`, `langfuse.observation.metadata.stepIdx`, which joins the transcript record of that step. A failed call is exported at `level` ERROR. The error text is never read beyond its emptiness and its length.
- **Turn outcome** — on `Stop`, the span carries agy's `terminationReason` and, for a non-negative integer, its `executionNum` as metadata (`langfuse.observation.metadata.terminationReason` and `langfuse.observation.metadata.executionNum`). agy states an error twice — by the reason `ERROR` and by an `error` that is present when the loop stopped due to one — and either statement exports the span at `level` ERROR with one fixed sentence as `langfuse.observation.status_message`: `agy ended this execution with an error; no error text is exported`. The error text is never read beyond its emptiness and its length. The reason is exported as agy states it whenever it is a short string: the 1.5.16 binary holds four names its documentation does not list, so there is no allow-list. A turn that another hook ends reaches `Stop` as `TERMINAL_CUSTOM_HOOK` with an empty `error` and is recorded unflagged.
- **Identity assembler** — trace = `conversationId` as UUID hex; `sessionId` = `conversationId` on every span. Root span from `SessionStart` (`agy-conversation`); model call = hash(`conversationId` + `initialNumSteps`); tool = hash(`conversationId` + `toolCall.id`), else hash(`conversationId` + `stepIdx`); `Stop` has no stable key, so its id is random. Each hook builds its span once, with fixed ids and timestamps.
- **Export transport** — one span per hook invocation to `POST {host}/api/public/otel/v1/traces`: Basic auth, `x-langfuse-ingestion-version: 4`, an explicit `User-Agent`, system CA check, no proxy variables. 4 s per attempt and at most 2 attempts with identical bytes, under the 10 s timeout registered in `hooks.json`; no retry after a 2xx, a 4xx, or a certificate failure. Langfuse v4 does not deduplicate, so no later hook re-sends an earlier unit. There is no local queue or sent-state file (ADR-0004).

## Boundaries and where the truth lives

| Boundary | Contract source | Stability |
|---|---|---|
| `agy` hook payloads | `docs/references/agy-1.5.16-bundled-docs/hooks.md` (versioned copy of agy's own bundled docs) + probe fixtures | Documented, version-pinned; revalidate per agy release |
| Transcript record schema | `docs/references/probe-artifacts/sanitized-sample-*.jsonl` | **Undocumented internal format** — the only such dependency; isolated in the parser |
| Langfuse ingestion and reads | Langfuse docs: OTLP endpoint and attribute mapping; Observations API v2 for reads where the server runs a v4 write mode, else the legacy `GET /api/public/traces/{id}` | OTLP exists since 3.22.0; the v2 read only in a v4 write mode — the operator's server is not in one ([Observed] 2026-11-25). `langfuse.observation.status_message` → `statusMessage` was observed on that server on 2026-11-26 |

**Storage locations:** the transcript lives on this host under `~/.gemini/antigravity-cli/brain/<conversationId>/.system_generated/logs/transcript_full.jsonl` (read-only to us). The Langfuse server is an external self-hosted instance; its address and the project keys exist only in runtime config — the three `LANGFUSE_*` variables, else `~/.config/agy-langfuse/config.json` (mode 0600) — never in code. The plugin keeps no state — no queue, no database, no sent-state file. Its only file is the append-only diagnostic log `hooklog.ndjson` next to the installed `hook.py` (metadata-only; not rotated).

## Invariants

- Interactive `agy` behavior is unchanged: fail-open handlers, empty/valid JSON on stdout, bounded work.
- Unknown is a first-class state: absent usage emits `captureStatus: unavailable` (level WARNING), never zeros; thinking and cache-write tokens are unknown in TUI mode. Usage travels as `langfuse.observation.usage_details`, a JSON string of `{input, output, cacheRead}`; Langfuse derives the total.
- A tool call is `failed` only because agy sent a non-empty `error`; an execution's ending is an error only because agy stated one (reason `ERROR` or a non-empty `error`). Each is then at level ERROR, and nothing else is. Only an error ending carries a status message, and it is the one fixed sentence. Langfuse returns `stepIdx` as a number; it is sent as a string, and `executionNum` travels the same way.
- Metadata-only: redaction always on, size-capped; error text is content.
- Cost is emitted only with provenance-labeled resolution (`metadata.pricingSource`); subscription-billed turns carry no `costDetails`.
- No duplicates by construction: each span is built once and exported at most twice with identical bytes; nothing is re-sent later; no client-side sent-tracking (Langfuse v4 observations are immutable). A conversation resumed with `--conversation` fires no `SessionStart` and adds only its new units under the root its first session exported; a conversation that began untraced has no root, and its units still join its trace.
- One synchronous request per hook, never more: the export costs about 0.5 s per hook, and that cost is accepted (ADR-0005). A feature that needs more data puts it on the span it already sends.

## Where an agent should look next

1. `docs/design.md` — first working slice + acceptance criteria.
2. `docs/feature-list.json` — pick the highest-priority incomplete feature.
3. `docs/research-findings.md` — gotchas (arg-order trap, `transcriptPath` points to `transcript_full.jsonl`, cache 0 is volatile) that must survive into code.
