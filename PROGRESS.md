# PROGRESS — agy-langfuse

## Current state

**Gates baseline (2026-11-24):** `agy --version` → `1.5.16` (installed binary = upstream latest release; zero version drift). A scratch-profile probe plugin passed `agy plugin validate --strict`, `agy plugin install`, and `agy plugin list --json`. Live probes confirmed: hooks fire during real turns (all 6 events in TUI, 4/6 in `-p`), the completed transcript record lands 5–20 ms *before* its `PostInvocation` hook, and no hook payload carries token counts. Evidence: `docs/research-findings.md`, fixtures in `docs/references/probe-artifacts/`.

**System status:** features 001–002 implemented and verified (2026-11-24). feature-003 (explicit configuration, OTLP export, one trace per conversation) is implemented and verified offline on 2026-11-24; its live backend proof is pending. Transcript reads, usage, tool status, and turn outcome do not exist yet.

## Active work

feature-003 is in flight. Code, tests, live gate, ADR-0004, and the architecture record are done. Two steps wait for the operator's config file `~/.config/agy-langfuse/config.json` (mode 0600; it does not exist yet): the read-only preflight and the live gate with `--langfuse-config`. The feature is not marked passing until both have run. The operator chose to pause on 2026-11-24 before creating the file. The throwaway red-proof script is `/tmp/agy-langfuse-003/red.py` (perishable; its result is recorded under Verification status).

## Blockers and unknowns

- Live canary against the real self-hosted Langfuse: approved by the operator on 2026-11-24 for feature-003 only, in a dedicated scratch project. That project's config file does not exist yet. Any other canary still needs explicit approval (design.md constraint).
- Self-hosted Langfuse is v4.72.0 by deploy config; the running version is to be confirmed by the preflight, which has not run. Whether that server runs in `events_only` write mode (legacy REST rejected) is untested; this plugin sends OTLP only (ADR-0004).
- A hook whose Langfuse endpoint is unreachable but not refusing waits up to 8 s (two 4 s attempts) before it exits 0. That is under agy's 10 s kill, but it is a visible stall. No retry-after-timeout tuning was approved.
- Subagent/swarm/background model calls untested: hook and transcript coverage unknown (parent transcripts exclude them today).
- `PostToolUse` on genuine tool failure unobserved (only hook-denied calls were seen to skip it).
- `hooklog.ndjson` is append-only and not rotated: it grows with every session in the installed plugin directory. No feature covers this yet.
- Every sandboxed live session replays agy's first-run onboarding (theme, Terms with data collection unchecked, workspace trust) because the bwrap tmpfs profile directories are ephemeral. `probes/live_gate.py` walks it only with `--accept-onboarding`.

## Verification status

- Research surfaces (hooks, payloads, transcript schema, usage semantics, headless stream-json): verified 2026-11-24 via live probes on agy 1.5.16 — evidence in `docs/research-findings.md`; sanitized fixtures in `docs/references/probe-artifacts/`.
- feature-001 (`docs/feature-list.json`): implemented + verified 2026-11-24 — strict validation, scratch install, plugin-list fields, and a live one-turn gate in a bwrap scratch profile (all four hooks dispatched, metadata-only log, clean exit). Evidence: `docs/exec-plans/completed/feature-001-hook-skeleton.md`. Its `{"hook": …}`-only log line was superseded by feature-002.
- feature-002 (`docs/feature-list.json`): implemented + verified 2026-11-24 — `python3 -m unittest discover -s tests` (12 tests; 8 behavior-removal mutations each detected), `python3 probes/live_gate.py --selftest` (26 evidence mutations rejected; 5 onboarding-walk replays), `python3 probes/live_gate.py --accept-onboarding` (healthy 15/15, broken 5/5). Evidence: `docs/exec-plans/completed/feature-002-live-contract.md`. [Observed] on agy 1.5.16: `SessionStart` fires with the first user prompt, not when the composer appears. Its log line `{hook, ts, payload}` gained a `send` field in feature-003.
- feature-003 (`docs/feature-list.json`): implemented 2026-11-24, verified offline — `python3 -m unittest discover -s tests` → `Ran 34 tests … OK` (26 hook, 8 gate readers); red proof on scratch copies → 39 of 39 behavior-removal mutations detected (32 in `plugin/hook.py`, 7 in `probes/live_gate.py`); `python3 probes/live_gate.py --selftest` → PASS (67 evidence mutations rejected); sandboxed `validate --strict` + install + list → ok. Pre-live checks with no model calls and no real server: the exported OTLP/JSON matches OpenTelemetry's own `examples/trace.json` key by key at every level, and the installed hook inside the real bwrap sandbox, with a mounted 0600 config, exported one span to a local stub (`send: ok`, 1 attempt, 39 ms hook wall time). Live: NOT YET RUN — the preflight and the gate with `--langfuse-config` wait for the operator's config file. Not marked passing. Throwaway scripts (perishable): `/tmp/agy-langfuse-003/red.py`, `/tmp/agy-langfuse-003/prelive.py`. Feature-004+ remains unimplemented.

## Next useful move

Finish feature-003 once `~/.config/agy-langfuse/config.json` exists: (1) `python3 probes/live_gate.py --preflight --langfuse-config ~/.config/agy-langfuse/config.json` and show the operator the server version and project name; (2) `python3 probes/live_gate.py --accept-onboarding --human --langfuse-config ~/.config/agy-langfuse/config.json` (about five model calls); (3) record the evidence in `docs/exec-plans/completed/feature-003-langfuse-trace.md`, mark feature-003 passing. Then plan feature-004.
