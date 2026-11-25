# PROGRESS — agy-langfuse

## Current state

**Gates baseline (2026-11-24):** `agy --version` → `1.5.16` (installed binary = upstream latest release; zero version drift). A scratch-profile probe plugin passed `agy plugin validate --strict`, `agy plugin install`, and `agy plugin list --json`. Live probes confirmed: hooks fire during real turns (all 6 events in TUI, 4/6 in `-p`), the completed transcript record lands 5–20 ms *before* its `PostInvocation` hook, and no hook payload carries token counts. Evidence: `docs/research-findings.md`, fixtures in `docs/references/probe-artifacts/`.

**System status:** features 001–003 implemented and verified (2026-11-24/25). The plugin passes strict validation, installs into a scratch profile, honors the live hook contract, and — when Langfuse is configured — exports one metadata-only span per hook into one trace per conversation, proven live against Langfuse 4.72.0. Token usage, tool status, and turn outcome do not exist yet.

## Active work

None. feature-001, feature-002, and feature-003 are complete (records: `docs/exec-plans/completed/feature-001-hook-skeleton.md`, `docs/exec-plans/completed/feature-002-live-contract.md`, `docs/exec-plans/completed/feature-003-langfuse-trace.md`); no unit is in flight.

## Blockers and unknowns

- Live canary against the real self-hosted Langfuse: the operator approved feature-003's canary in project dev1 on 2026-11-25 (config copied from `~/.config/opencode-langfuse/config.json`). Any other canary still needs explicit approval (design.md constraint).
- Self-hosted Langfuse is 4.72.0 [Observed, preflight] and is **not** in a v4 write mode: Observations API v2 answers 404, the legacy trace reads answer 200. The gate reads v2 first and falls back. Whether legacy *writes* are accepted there is untested; this plugin sends OTLP only (ADR-0004).
- While Langfuse is configured, each hook adds about 0.5 s: about 60 ms of hook, 20 ms to reach Cloudflare, 200 ms to the origin in Falkenstein and back, and 240 ms of Langfuse processing [Observed; the last is derived]. The operator decided on 2026-11-25 not to pursue any reduction (ADR-0005; drawing: `docs/references/hook-export-latency.svg`). A hook without an export takes 45 ms. An endpoint that is unreachable but not refusing costs up to 8 s per hook.
- Project dev1 holds the two healthy-session traces from feature-003 (7 observations each, identifiers only). The two unintended traces were deleted on 2026-11-25 with the operator's approval (`docs/exec-plans/completed/feature-003-langfuse-trace.md`).
- Subagent/swarm/background model calls untested: hook and transcript coverage unknown (parent transcripts exclude them today).
- `PostToolUse` on genuine tool failure unobserved (only hook-denied calls were seen to skip it).
- `hooklog.ndjson` is append-only and not rotated: it grows with every session in the installed plugin directory. No feature covers this yet.
- Every sandboxed live session replays agy's first-run onboarding (theme, Terms with data collection unchecked, workspace trust) because the bwrap tmpfs profile directories are ephemeral. `probes/live_gate.py` walks it only with `--accept-onboarding`.

## Verification status

- Research surfaces (hooks, payloads, transcript schema, usage semantics, headless stream-json): verified 2026-11-24 via live probes on agy 1.5.16 — evidence in `docs/research-findings.md`; sanitized fixtures in `docs/references/probe-artifacts/`.
- feature-001 (`docs/feature-list.json`): implemented + verified 2026-11-24 — strict validation, scratch install, plugin-list fields, and a live one-turn gate in a bwrap scratch profile (all four hooks dispatched, metadata-only log, clean exit). Evidence: `docs/exec-plans/completed/feature-001-hook-skeleton.md`. Its `{"hook": …}`-only log line was superseded by feature-002.
- feature-002 (`docs/feature-list.json`): implemented + verified 2026-11-24 — `python3 -m unittest discover -s tests` (12 tests; 8 behavior-removal mutations each detected), `python3 probes/live_gate.py --selftest` (26 evidence mutations rejected; 5 onboarding-walk replays), `python3 probes/live_gate.py --accept-onboarding` (healthy 15/15, broken 5/5). Evidence: `docs/exec-plans/completed/feature-002-live-contract.md`. [Observed] on agy 1.5.16: `SessionStart` fires with the first user prompt, not when the composer appears. Its log line `{hook, ts, payload}` gained a `send` field in feature-003.
- feature-003 (`docs/feature-list.json`): implemented + verified 2026-11-25 — `python3 probes/live_gate.py --preflight --langfuse-config ~/.config/agy-langfuse/config.json` → `{health 200, project dev1, reads legacy, version 4.72.0}`; `python3 -m unittest discover -s tests` → `Ran 38 tests … OK` (26 hook, 12 gate); red proof on scratch copies → 43 of 43 behavior-removal mutations detected; `python3 probes/live_gate.py --selftest` → PASS (67 evidence mutations rejected); `python3 probes/live_gate.py --accept-onboarding --human --langfuse-config ~/.config/agy-langfuse/config.json` → exit 0, healthy 24/24 (7 exports accepted, 7 rows read back by trace id), broken 5/5. Evidence: `docs/exec-plans/completed/feature-003-langfuse-trace.md`. Feature-004+ remains unimplemented.

## Next useful move

Plan feature-004 (`PostInvocation` emits one generation per model call with usage matched from the transcript record) with the same workflow: plan in `local://feature-004-plan.md`, approval, then one live gate run with `--langfuse-config`.
