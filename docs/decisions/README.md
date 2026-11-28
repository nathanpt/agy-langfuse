# Decision records (MADR-lite)

Decisions that constrain future work: architecture, interfaces, data handling, dependencies, user-visible behavior.

## Conventions

- Filename: `NNNN-kebab-case-title.md`, numbered sequentially. Never renumber.
- Status lifecycle: `proposed` → `accepted` → `deprecated` | `superseded by NNNN`. When a decision changes, keep the old ADR, mark it superseded, and write a new one. Do not rewrite decision history.
- Each ADR: Context, Decision Drivers, Considered Options, Decision, Consequences, Confirmation (the evidence that the decision holds — command + observed result).

## Template

```markdown
# NNNN. Title

**Status:** accepted | proposed | superseded by NNNN  **Date:** YYYY-MM-DD

## Context
## Decision Drivers
## Considered Options
## Decision
## Consequences
## Confirmation
```

## Index

- [0001 — Usage source: PostInvocation trigger + isolated transcript reader](0001-usage-source-transcript-reader.md)
- [0002 — Ingestion: direct REST with OTLP fallback](0002-rest-ingestion-with-otlp-fallback.md) — superseded by 0004
- [0003 — Hook surface: four hooks, PreToolUse excluded](0003-hook-surface-selection.md)
- [0004 — Ingestion: OTLP over HTTP, each span exported once](0004-otlp-ingestion-export-once.md)
- [0005 — Accept about 0.5 s per hook for the Langfuse export](0005-accept-export-latency.md)
- [0006 — Full content capture, always on](0006-full-content-capture.md) — supersedes the metadata-only clause of the original scope
- [0007 — Pricing resolution: config-declared list prices on generations](0007-pricing-resolution.md)
