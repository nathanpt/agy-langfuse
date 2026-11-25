# PROGRESS — agy-langfuse

## Current state

**Gates baseline (2026-11-24):** `agy --version` → `1.5.16` (installed binary = upstream latest release; zero version drift). A scratch-profile probe plugin passed `agy plugin validate --strict`, `agy plugin install`, and `agy plugin list --json`. Live probes confirmed: hooks fire during real turns (all 6 events in TUI, 4/6 in `-p`), the completed transcript record lands 5–20 ms *before* its `PostInvocation` hook, and no hook payload carries token counts. Evidence: `docs/research-findings.md`, fixtures in `docs/references/probe-artifacts/`.

**System status:** pre-implementation. Repository contains design, research findings, probe evidence, and this foundation; no plugin code exists.

## Active work

None. Implementation has not started.

## Blockers and unknowns

- Live canary against the real self-hosted Langfuse requires explicit user approval (design.md constraint).
- Self-hosted Langfuse server version unknown → decides whether legacy REST ingestion is current or needs the OTLP fallback from day one. One read-only canary query closes this (ADR-0002).
- Subagent/swarm/background model calls untested: hook and transcript coverage unknown (parent transcripts exclude them today).
- `PostToolUse` on genuine tool failure unobserved (only hook-denied calls were seen to skip it).

## Verification status

- Research surfaces (hooks, payloads, transcript schema, usage semantics, headless stream-json): verified 2026-11-24 via live probes on agy 1.5.16 — evidence in `docs/research-findings.md`; sanitized fixtures in `docs/references/probe-artifacts/`. No feature in `docs/feature-list.json` is implemented or verified yet (all `passes: false`).

## Next useful move

Implement `feature-001` (docs/feature-list.json): plugin skeleton (`plugin.json` with name+version, root `hooks.json` registering the four hooks as no-op loggers) that passes `agy plugin validate --strict` and installs in a scratch profile.
