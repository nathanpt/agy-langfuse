# 0002. Ingestion: direct REST with OTLP fallback

**Status:** superseded by 0004  **Date:** 2026-11-24

## Context

Observations are produced by short-lived hook processes (30 s budget, exit 0 required). The Langfuse SDK (omp-style, in-process OTel runtime) has no home here: no long-lived process, and a "warm helper" would be the daemon design.md forbids. omp also carries a proven SDK↔server dialect coupling hazard (pinned `@langfuse/*` 5.9.1 after a 5.10.x client failed against the self-hosted server). The self-hosted Langfuse server version is not yet verified.

## Decision Drivers

- No daemon/collector by default; hooks must stay fast and fail-open.
- Server-side dedupe by deterministic IDs (upsert) — no client sent-state.
- Scores (`score-create`) must be ingestable; metadata must be top-level queryable.
- Explicit self-hosted endpoint configuration; no cloud defaults.

## Considered Options

1. **Direct REST `POST /api/public/ingestion`, hand-built events, one bounded batch per hook (chosen)** — opencode-langfuse's transport, ~zero deps beyond `fetch`.
2. OTLP `/api/public/otel` — viable but adds obligations: trace attrs propagated to every span, filterable metadata opt-in per attribute, no scores at all, root span required.
3. Langfuse SDK — no in-process home; dialect coupling.
4. Forwarder/collector — forbidden by design.md.

## Decision

Emit `trace-create`/`generation-create`/`span-create`/`score-create` events directly to `POST /api/public/ingestion` (Basic auth), one bounded batch per hook invocation (structurally immune to the 4.5 MB batch-overflow failure omp hit), 10 s timeout, ≤2 attempts, 207 = per-event final failure, error strings host-redacted. A 404/410 on ingestion is the switch trigger to the OTLP encoder — same transport module, different event encoder. Server version gets verified once at the first approved canary.

## Consequences

- Legacy endpoint is deprecated in Langfuse v4; the fallback path must exist from day one rather than as an afterthought.
- Per-hook batches stay small by construction; no queue to overflow.

## Confirmation

- omp's REST fallback (`fallbackToRestIngestion`) works against our self-hosted instance today [Observed: omp checkout, src/langfuse.ts]. Server-version canary pending — one read-only query at feature-003 time.
