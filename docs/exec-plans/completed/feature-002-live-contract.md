# feature-002 — Live hook contract (completed 2026-11-24)

## What shipped

- `plugin/hook.py` — reads stdin with a 1 MiB keep-and-drain bound and appends one line per event to `hooklog.ndjson`: `{"hook": <event>, "ts": <UTC ISO 8601, microseconds, "Z">, "payload": <metadata-only view or null>}` (sorted keys, compact, ASCII). The view is an allow-list: `conversationId`, `hookEventName`, `modelName`, plus `invocationNum`/`initialNumSteps` (`PostInvocation`), `stepIdx`/`toolCall.id`/`toolCall.name` (`PostToolUse`), and `executionNum`/`terminationReason`/`fullyIdle`/`continuationActive` (`Stop`). `lastUserInput` and non-empty `error` become `[redacted <n>ch]`, `toolCall.args` becomes `[redacted]`; `cwd`, `workspacePaths`, `transcriptPath`, `artifactDirectoryPath`, unknown keys, wrong types, and strings over 256 characters are never written. `main()` runs the handler inside `try/except Exception` and then performs the single `os.write(1, b"{}\n")` inside `try/except OSError`: exit 0 and `{}` on every path, nothing on stderr.
- `tests/test_hook.py` — 12 stdlib `unittest` behavior tests driving the real file.
- `probes/live_gate.py` — the committed live gate: bwrap sandbox, install, pty-driven TUI, interpreter tap for hook stdout and exit codes, JSON verdict, `--selftest`.
- `.gitignore` — `__pycache__/`.

## Contract readings (approved with the plan)

- Step 2's "payload" is the metadata-only view of the hook payload, never the raw payload (hard constraint 1). The redaction list is the repository's own fixture policy (`docs/references/probe-artifacts/README.md`): `lastUserInput`, `toolCall.args`, `error`.
- Step 4's "intentionally broken handler still exits 0" means a handler whose work fails, not one that exits non-zero.

## Verification (commands and observed results)

Baseline before editing: tree clean at `0e6995a`; `agy --version` → `1.5.16`; sandboxed `agy plugin validate --strict plugin` → `Validation passed`; feature-001 command smoke → pass.

1. `python3 -m unittest discover -s tests -v` → `Ran 12 tests in 0.414s — OK`.
2. Red proof (throwaway script against scratch copies of `hook.py`; the repository was not modified). Each mutation removes one behavior; the named test must fail:

   | Mutation | Observed |
   |---|---|
   | no catch-all around the handler | catch-all test errors (exception escapes) |
   | log the raw prompt / raw tool args | redaction test fails |
   | log a path field | paths test fails |
   | keep wrong-typed fields | wrong-type test fails |
   | do not drain oversized stdin | drain test errors (`BrokenPipeError`) |
   | log on an invalid argument | invalid-argument test fails |
   | non-ISO timestamp | log-content test fails (4 subtests) |

   Result: `red-proof: PASS` (8 of 8 detected; unmodified source 12 of 12 green).
3. `python3 probes/live_gate.py --selftest` → `selftest: PASS`: good evidence accepted for both scenarios; 26 evidence mutations each rejected by the named check; the per-event summary counted once; five replays of the onboarding walk against a scripted TUI with the exact byte forms agy rendered — reaches the composer with keys `Enter, Space, Tab, Tab, Enter, Enter`; sends nothing at a sign-in screen; never confirms a checked data-collection box; never presses Enter before `[Done]` has focus; stops after one key when a screen does not respond.
4. `python3 probes/live_gate.py --accept-onboarding --human` → exit 0 in 78 s (one pass; about five model calls).

   Healthy session (two turns; turn 2 is one `read_file`): 15 of 15 checks.

   | Check | Observed |
   |---|---|
   | session.completed | exit 0; replies `alpha-one` and `probe-ok` seen |
   | log.shape / timestamp / event-name / conversation | 7 lines, keys exactly `hook`, `ts`, `payload`; ISO 8601, non-decreasing; `payload.hookEventName` equals `hook`; one `conversationId` |
   | log.allow-list | unexpected keys `[]` |
   | log.metadata-only | leaked `[]` |
   | dispatch.session-start | count 1 |
   | dispatch.turn-1 | delta `{SessionStart: 1, PostInvocation: 1, Stop: 1}` |
   | dispatch.turn-2 | delta `{PostInvocation: 2, Stop: 1, PostToolUse: 1}`, tool `read_file` |
   | dispatch.all-four | all four events present |
   | tap.count / exit-zero / stdout / stderr | 7 hook runs = 7 log lines; every exit 0; every stdout exactly `{}\n`; every stderr empty |

   Logged payload keys per event: `SessionStart` → `conversationId`, `hookEventName`, `lastUserInput`, `modelName`; `PostInvocation` → the same plus `invocationNum`, `initialNumSteps`; `PostToolUse` → the same plus `stepIdx`, `toolCall`, `error`; `Stop` → the same plus `executionNum`, `terminationReason`, `fullyIdle`, `continuationActive`, `error`.

   Broken session (one line injected into `hook.py`: `raise RuntimeError("intentionally broken handler")`; stdout closed for `PostToolUse`): 5 of 5 checks — reply `probe-ok`, exit 0; all four events dispatched (5 hook runs), 0 log lines, so the fault fired on every dispatch; every exit 0; every stderr empty; stdout exactly `{}\n` everywhere except the stdout-closed `PostToolUse`.

## Observed on agy 1.5.16 during this feature

All items are [Observed] on 1.5.16 inside the sandbox.

- `SessionStart` fires with the first user prompt, not when the composer appears: the snapshot taken before turn 1 held no hook line, and `SessionStart` appears in the turn-1 delta. No hook fires during first-run onboarding.
- Hook processes inherit `agy`'s `PATH`: a generated `python3` placed first on `PATH` intercepted every `#!/usr/bin/env python3` hook start (7 of 7 and 5 of 5).
- The Terms screen renders the `[Done]` focus as `>`, two spaces, `Done`; Tab cycles checkbox → `[Previous]` → `[Done]`.
- A hook that returns exit 0 with no stdout at all leaves the turn undisturbed.
- Per turn: without a tool, `PostInvocation` then `Stop`; with one tool, `PostToolUse`, `PostInvocation` ×2, then `Stop` (`PostToolUse` precedes the first `PostInvocation`).

## Deviations from the plan

- Stdin is read with `os.read(0, …)` in one keep-or-drain loop rather than through `sys.stdin.buffer`, so a closed descriptor lands on the same `payload: null` path.
- In the broken session the log stays empty, so "turn finished" is taken from the tap's `Stop` record; the healthy session uses the log.
- `--selftest` and its scripted-TUI replay were not planned. They were added after two live runs stopped on defects in the walk, and the replay then caught a restructure bug that would have skipped the uncheck and accepted the Terms with data collection on.
- The gate refuses to press Enter until `[Done]` is seen to have focus. The feature-001 driver pressed Enter after five Tabs, which lands on `[Done]` only because the focus cycle has three stops.
- After the passing live run, one report-only fix landed (the per-event summary had summed cumulative snapshots; the checks always used per-turn deltas). It is covered by `--selftest`; the gate logic that produced the live evidence is unchanged, and the live run was not repeated.

## Not included and known limitations

- No Langfuse request, transcript read, or configuration (features 003+); no feature-005/006 emission logic.
- `hooklog.ndjson` is append-only and not rotated; it grows with every session in the installed plugin directory. No feature covers this yet.
- Every sandboxed session replays agy's first-run onboarding (theme, Terms with data collection unchecked, workspace trust) because the plan's tmpfs profile directories are ephemeral. The gate does this only with `--accept-onboarding`; live `agy` state is never modified.
