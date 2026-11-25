# PROGRESS — agy-langfuse

## Current state

**Gates baseline (2026-11-24):** `agy --version` → `1.5.16` (installed binary = upstream latest release; zero version drift). A scratch-profile probe plugin passed `agy plugin validate --strict`, `agy plugin install`, and `agy plugin list --json`. Live probes confirmed: hooks fire during real turns (all 6 events in TUI, 4/6 in `-p`), the completed transcript record lands 5–20 ms *before* its `PostInvocation` hook, and no hook payload carries token counts. Evidence: `docs/research-findings.md`, fixtures in `docs/references/probe-artifacts/`.

**System status:** feature-001 implemented and verified (2026-11-24): `plugin/` skeleton passes `agy plugin validate --strict`, installs into a scratch profile, and all four registered hooks fired during a live sandboxed turn. Langfuse ingestion, transcript reads, and configuration do not exist yet.

## Active work

None. feature-001 is complete (record: `docs/exec-plans/completed/feature-001-hook-skeleton.md`); no unit is in flight.

## Blockers and unknowns

- Live canary against the real self-hosted Langfuse requires explicit user approval (design.md constraint).
- Self-hosted Langfuse server version unknown → decides whether legacy REST ingestion is current or needs the OTLP fallback from day one. One read-only canary query closes this (ADR-0002).
- Subagent/swarm/background model calls untested: hook and transcript coverage unknown (parent transcripts exclude them today).
- `PostToolUse` on genuine tool failure unobserved (only hook-denied calls were seen to skip it).

## Verification status

- Research surfaces (hooks, payloads, transcript schema, usage semantics, headless stream-json): verified 2026-11-24 via live probes on agy 1.5.16 — evidence in `docs/research-findings.md`; sanitized fixtures in `docs/references/probe-artifacts/`.
- feature-001 (`docs/feature-list.json`): implemented + verified 2026-11-24 — strict validation, scratch install, plugin-list fields, and a live one-turn gate in a bwrap scratch profile (all four hooks dispatched, metadata-only log, clean exit). Evidence: `docs/exec-plans/completed/feature-001-hook-skeleton.md`. Features 002+ remain unimplemented.

## Next useful move

Implement `feature-002` (docs/feature-list.json): a two-turn live probe proving the registered hooks honor the stdout/fail-open contract. The feature-001 one-turn smoke is a project gate and does not satisfy feature-002's two-turn contract.
