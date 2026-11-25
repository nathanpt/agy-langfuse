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
- A resume that fires no `SessionStart` produces spans without a root. Feature-007 decides whether that needs a root.
- Scores do not travel over OTLP. The first score feature chooses between `score-create` on `/api/public/ingestion` and `POST /api/public/scores`.
- Proof of delivery reads Observations API v2, which exists on self-hosted v4 only. On a v3 server the exporter still works (OTLP since 3.22.0), but the gate's reader would need the v1 reads.
- If the server refuses JSON, the encoder switches to protobuf on this same design. Legacy REST is not reintroduced without a new decision.

## Confirmation

- [Documented] Langfuse "Versions & Compatibility" matrix, "OpenTelemetry" page, "Public API" page, "Migrate custom ingestion to Langfuse v4", and "How to update traces, observations, and scores", fetched 2026-11-24.
- [Documented, deploy config] server image `4.72.0`. The running version is to be confirmed by `python3 probes/live_gate.py --preflight --langfuse-config <path>`; that preflight has not run yet.
- `python3 -m unittest discover -s tests` → `Ran 34 tests … OK`; red proof on scratch copies → 39 of 39 behavior-removal mutations detected (32 in `plugin/hook.py`, 7 in `probes/live_gate.py`).
- Live proof — NOT YET RUN: one two-turn session through `python3 probes/live_gate.py --accept-onboarding --langfuse-config <path>`, then `GET /api/public/v2/observations?traceId=<conversationId hex>`. The result goes to `docs/exec-plans/completed/feature-003-langfuse-trace.md`.
