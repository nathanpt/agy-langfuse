# 0004. Ingestion: OTLP over HTTP, each span exported once

**Status:** accepted  **Date:** 2026-11-24 (supersedes the transport choice of ADR-0002)

## Context

ADR-0002 chose legacy REST `POST /api/public/ingestion` while the self-hosted server version was unknown. On 2026-11-24 the deployment config on this machine (`~/langfuse-hetzner/docker-compose.yml:63`) declared `langfuse/langfuse:4.72.0`. Langfuse's documentation says, for v4:

- OTLP over HTTP at `/api/public/otel/v1/traces` is the supported path for traces, in JSON or protobuf. Direct exporters must send `x-langfuse-ingestion-version: 4` for real-time data.
- Legacy trace and observation events are "Unsupported — Deprecated". On self-hosted v4 in `events_only` write mode they are rejected.
- Observations are immutable. Langfuse v4 does not reliably deduplicate a re-sent id: a different start time makes a duplicate, the same start time keeps an arbitrary version.
- The legacy reads (`GET /traces/{id}`) are deprecated; the replacement is `GET /api/public/v2/observations?traceId=`.
- `score-create` events on `/api/public/ingestion` and `POST /api/public/scores` stay supported.

## Decision Drivers

- Use the path Langfuse supports on the server that actually runs, not a deprecated one.
- No daemon; hooks stay fast, bounded, and fail-open; Python standard library only.
- Metadata only: nothing but identifiers and fixed names leaves the machine.
- No duplicates on a retry, a replay, or a resume.

## Considered Options

1. **OTLP over HTTP, JSON encoding, to `/api/public/otel/v1/traces` (chosen)** — supported on v4, plain JSON, one bounded request per hook.
2. **Legacy REST `/api/public/ingestion` (ADR-0002)** — unsupported on v4.
3. **OTLP protobuf** — same endpoint, but a hand-written wire encoding. Kept as the contingency if the server refuses JSON.
4. **Langfuse SDK** — no in-process home for short-lived hooks; SDK-to-server dialect coupling (unchanged from ADR-0002).

## Decision

Each hook builds **one OpenTelemetry span** and exports it with `POST {host}/api/public/otel/v1/traces`: Basic auth, `Content-Type: application/json`, `x-langfuse-ingestion-version: 4`, an explicit `User-Agent`, and no proxy variables, redirects, or relaxed certificate checks.

- `SessionStart` exports the root span `agy-conversation` (type `agent`). Each later hook exports one child span with that root as its parent: `agy-model-call` (type `generation`), the tool by its name (type `tool`), and `agy-turn-end` (type `span`).
- Every span carries `langfuse.session.id = conversationId` and `langfuse.trace.name`, so each observation is queryable by session.
- The trace id is the `conversationId` as UUID hex (32 characters, dashes removed), because an OTLP trace id is 16 bytes.
- Span ids are re-derived from what the payload fixes for the unit: the conversation (root), `conversationId` + `initialNumSteps` (model call), `conversationId` + `toolCall.id`, else `conversationId` + `stepIdx` (tool). `Stop` has no such field, so its id is random.
- The span is built once, with fixed ids and timestamps, and sent at most twice with identical bytes: 4 s per attempt, at most 8 s under the 10 s hook timeout in `hooks.json`. A 2xx, a 4xx, or a certificate failure ends the delivery at once.
- Nothing is re-sent by a later hook. The plugin keeps no sent-state.

## Consequences

- There is no trace entity to upsert. "One trace per conversation" is one OTLP trace id shared by all spans of that conversation.
- A resume that fires no `SessionStart` needs no root of its own (decided 2026-11-26, feature-007). The root is what `SessionStart` exports, once per conversation, and a resumed session adds only its new units under it. When no root was ever exported — the conversation began untraced, or that one export failed — later spans still join the trace by trace id, session id, and trace name, under a parent Langfuse never received: the OTLP processor copies `parentSpanId` as it is and raises a trace event for every span with trace attributes [Documented: `OtelIngestionProcessor.ts` at tag v4.72.0]. Re-sending a root would repeat an id with a new start time, which this decision forbids, and would need state the plugin does not keep. [Observed 2026-11-26 on Langfuse 4.72.0: a TUI `--conversation` resume fires no `SessionStart`, and its four units joined the first launch's five under one root, unchanged; three generations replayed into a conversation that never had a root came back in a trace of its own, with its name and session id, under a parent that is not in the trace]
- A `Stop` span's id stays random: each `Stop` is one execution's ending, a new unit, and `executionNum` repeats across turns, so a key derived from the payload would merge distinct endings (same decision).
- Scores do not travel over OTLP. The first score feature chooses between `score-create` on `/api/public/ingestion` and `POST /api/public/scores`.
- Proof of delivery reads Observations API v2 where the server runs a v4 write mode, and the legacy `GET /api/public/traces/{id}` anywhere else; the gate tries v2 and falls back on 404. The operator's server on 2026-11-25 is 4.72.0 and not in a v4 write mode, so the legacy read applies there.
- Outside a v4 write mode Langfuse may still merge a re-sent id. Export-once stays the rule: it is the only behavior that is safe in both modes.
- If the server refuses JSON, the encoder switches to protobuf on this same design. Legacy REST is not reintroduced without a new decision.

## Confirmation

- [Documented] Langfuse "Versions & Compatibility" matrix, "OpenTelemetry" page, "Public API" page, "Migrate custom ingestion to Langfuse v4", and "How to update traces, observations, and scores", fetched 2026-11-24.
- [Documented, deploy config] and [Observed] server `4.72.0`: `python3 probes/live_gate.py --preflight --langfuse-config <path>` → `{"health": 200, "projects": 200, "reads": "legacy", "version": "4.72.0"}` (2026-11-25).
- `python3 -m unittest discover -s tests` → `Ran 38 tests … OK`; red proof on scratch copies → 43 of 43 behavior-removal mutations detected (32 in `plugin/hook.py`, 11 in `probes/live_gate.py`).
- Live proof [Observed] 2026-11-25: `python3 probes/live_gate.py --accept-onboarding --human --langfuse-config <path>` → exit 0; healthy 24 of 24 (7 exports accepted on the first attempt, 7 rows read back by trace id), broken 5 of 5. An independent `GET /api/public/traces/8eec47efb4e5417588829ca9235335e9` returned the trace with its 7 observations, root and children as designed. Record: `docs/exec-plans/completed/feature-003-langfuse-trace.md`.
- 2026-11-26, feature-007: the hook is unchanged for this decision. Offline: `python3 -m unittest discover -s tests` → `Ran 63 tests … OK`; red proof on scratch copies → 87 of 87 behavior-removal mutations detected (11 in `plugin/hook.py`, 46 clauses of the gate's `resume_checks`, 30 in its helpers); `python3 probes/live_gate.py --selftest` → PASS (432 evidence mutations rejected); a rehearsal of all four scenarios through the gate's own `run_scenario()`, agy played by a stand-in and Langfuse by a local stub → PASS. Live run 1 (the resume scenario, without Langfuse) → exit 1, 21 of 22: the resumed launch fired no `SessionStart` and no unit was logged twice; the one failure was the reader's (ADR-0001). Live run 2 (the same scenario with Langfuse) → exit 0, 32 of 32: trace `eaa28c7c7d94452aa92cfae01d6a2557` holds 9 rows under one root, the first 5 unchanged; trace `f6486212651343498c558b9d40837c6d` holds 3 warning generations whose parent was never exported. Record: `docs/exec-plans/completed/feature-007-resume-replay.md`. The operator approved the decision on 2026-11-26, after both live runs.
