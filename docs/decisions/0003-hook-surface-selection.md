# 0003. Hook surface: four hooks, PreToolUse excluded

**Status:** accepted  **Date:** 2026-11-24

## Context

`agy` 1.5.16 exposes six documented hook events: `SessionStart`, `PreInvocation`, `PostInvocation`, `PreToolUse`, `PostToolUse`, `Stop`. A live probe found that a `PreToolUse` hook returning `{}` — or any response missing `decision` — fail-closes to DENY: the CLI blocked a `read_file` and told the model the call was denied. Docs describe `decision` as required but do not state the deny-on-missing behavior. `SessionEnd` (used by the community prior-art plugin) does not exist in the documented surface. PostToolUse's payload carries name/args/stepIdx/error but no tool output text.

## Decision Drivers

- Normal interactive use must be unbreakable: a telemetry plugin must never block or delay tool calls.
- Metadata-only default needs name/status/correlation, not tool output or pre-execution interception.
- Community plugin's `SessionEnd` registration is a dead hook — evidence that unregistering-what-doesn't-exist is a real failure mode.

## Considered Options

1. **Register SessionStart / PostInvocation / PostToolUse / Stop only (chosen).**
2. Register PreToolUse too, always emitting `{"decision":"allow"}` — buys a tool-start timestamp; costs a fail-closed-by-default risk on every code path (an error before the JSON write denies the call).
3. PostInvocation-only (skip tool observations) — loses structured tool status.

## Decision

Register exactly four hooks: `SessionStart` (trace open), `PostInvocation` (generation + usage), `PostToolUse` (tool observation), `Stop` (outcome + scores). Do not register `PreToolUse` in v1; if ever needed, the handler MUST emit explicit `{"decision":"allow"}` on every path before doing anything else, and that change gets a new ADR. Never register `SessionEnd` (does not exist).

## Consequences

- No tool-call start timestamp; tool duration is derived from transcript GENERIC record timing or omitted (acceptable under metadata-only).
- Hook-denied calls (ours or others') never reach PostToolUse — irrelevant while PreToolUse is unregistered, but a known blind spot.

## Confirmation

- 2026-11-24 live probe: `{}` PreToolUse response denied a `read_file` (visible in TUI transcript + error record); all four chosen hooks fired with payloads matching the versioned bundled docs (`docs/references/agy-1.5.16-bundled-docs/hooks.md`).
