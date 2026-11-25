# PROGRESS — agy-langfuse

## Current state

**Gates baseline (2026-11-24):** `agy --version` → `1.5.16` (installed binary = upstream latest release; zero version drift). A scratch-profile probe plugin passed `agy plugin validate --strict`, `agy plugin install`, and `agy plugin list --json`. Live probes confirmed: hooks fire during real turns (all 6 events in TUI, 4/6 in `-p`), the completed transcript record lands 5–20 ms *before* its `PostInvocation` hook, and no hook payload carries token counts. Evidence: `docs/research-findings.md`, fixtures in `docs/references/probe-artifacts/`.

**System status:** features 001–002 implemented and verified (2026-11-24): `plugin/` passes `agy plugin validate --strict`, installs into a scratch profile, logs `{hook, ts, payload}` with a metadata-only payload, and honors the stdout/fail-open contract in live sandboxed sessions (`probes/live_gate.py`). Langfuse ingestion, transcript reads, and configuration do not exist yet.

## Active work

None. feature-001 and feature-002 are complete (records: `docs/exec-plans/completed/feature-001-hook-skeleton.md`, `docs/exec-plans/completed/feature-002-live-contract.md`); no unit is in flight.

## Blockers and unknowns

- Live canary against the real self-hosted Langfuse requires explicit user approval (design.md constraint).
- Self-hosted Langfuse server version unknown → decides whether legacy REST ingestion is current or needs the OTLP fallback from day one. One read-only canary query closes this (ADR-0002).
- Subagent/swarm/background model calls untested: hook and transcript coverage unknown (parent transcripts exclude them today).
- `PostToolUse` on genuine tool failure unobserved (only hook-denied calls were seen to skip it).
- `hooklog.ndjson` is append-only and not rotated: it grows with every session in the installed plugin directory. No feature covers this yet.
- Every sandboxed live session replays agy's first-run onboarding (theme, Terms with data collection unchecked, workspace trust) because the bwrap tmpfs profile directories are ephemeral. `probes/live_gate.py` walks it only with `--accept-onboarding`.

## Verification status

- Research surfaces (hooks, payloads, transcript schema, usage semantics, headless stream-json): verified 2026-11-24 via live probes on agy 1.5.16 — evidence in `docs/research-findings.md`; sanitized fixtures in `docs/references/probe-artifacts/`.
- feature-001 (`docs/feature-list.json`): implemented + verified 2026-11-24 — strict validation, scratch install, plugin-list fields, and a live one-turn gate in a bwrap scratch profile (all four hooks dispatched, metadata-only log, clean exit). Evidence: `docs/exec-plans/completed/feature-001-hook-skeleton.md`. Its `{"hook": …}`-only log line was superseded by feature-002.
- feature-002 (`docs/feature-list.json`): implemented + verified 2026-11-24 — `python3 -m unittest discover -s tests` (12 tests; 8 behavior-removal mutations each detected), `python3 probes/live_gate.py --selftest` (26 evidence mutations rejected; 5 onboarding-walk replays), `python3 probes/live_gate.py --accept-onboarding` (healthy 15/15, broken 5/5). Evidence: `docs/exec-plans/completed/feature-002-live-contract.md`. [Observed] on agy 1.5.16: `SessionStart` fires with the first user prompt, not when the composer appears. Feature-003+ remains unimplemented.

## Next useful move

Implement `feature-003` (docs/feature-list.json): configure the Langfuse endpoint and keys explicitly, open one trace per conversation at `SessionStart`, and prove by trace-id query that later hooks join it. A scratch Langfuse instance is the default target; the real self-hosted instance needs explicit user approval. [Observed] `SessionStart` fires with the first user prompt, so the trace opens on the first turn.
