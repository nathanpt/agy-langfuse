# Changelog

All notable user-visible changes to this project are documented here.

## Unreleased

### Added

- Hook-only plugin skeleton (`plugin/`, feature-001): `plugin.json` (`agy-langfuse` 0.1.0), root `hooks.json` registering `SessionStart` / `PostInvocation` / `PostToolUse` (matcher `*`) / `Stop` as no-op loggers (ADR-0003 surface), and metadata-only `hook.py` that always answers `{}` on stdout and keeps a best-effort local `hooklog.ndjson`. Verified: `agy plugin validate --strict`, scratch-profile install + `plugin list --json`, and a live sandboxed one-turn gate with all four hooks dispatched and a clean exit.
- Project foundation: `AGENTS.md`, `README.md`, `ARCHITECTURE.md`, `PROGRESS.md`, feature contract (`docs/feature-list.json`), and decision records (`docs/decisions/`).
- Research findings for `agy` 1.5.16 (`docs/research-findings.md`): hook surface inventory, live-probe verdicts (hooks fire; transcript-before-hook ordering), usage-source ranking, and the chosen smallest supported path.
- Versioned reference copies of `agy` 1.5.16's bundled plugin/hook docs (`docs/references/agy-1.5.16-bundled-docs/`) and sanitized probe fixtures (`docs/references/probe-artifacts/`).
- Handler contract tests (`tests/test_hook.py`, stdlib `unittest`): metadata-only log content, `{}` response with empty stderr and exit 0, stdin draining, unwritable log, closed stdin and stdout, and swallowed handler errors.
- Live gate (`probes/live_gate.py`): runs `agy` 1.5.16 in a throwaway bwrap sandbox, drives the TUI, and checks hook dispatch, the metadata-only log, each hook's stdout and exit code through an interpreter tap, and fail-open with a deliberately broken handler. `--selftest` proves offline that the checks reject bad evidence.

### Changed

- `plugin/hook.py` now reads stdin (1 MiB kept, the rest drained) and logs `{"hook", "ts", "payload"}` per event. `payload` is an allow-listed metadata view: prompts, tool arguments, and error text become `[redacted …]` markers; path fields and unknown keys are dropped. Any handler error is swallowed before the single `{}` response, so a broken handler still exits 0 and the session is undisturbed. Verified live in a two-turn sandboxed session (7 hook runs, every exit 0, every stdout `{}`) and in a broken-handler session.
