# Changelog

All notable user-visible changes to this project are documented here.

## Unreleased

### Added

- Hook-only plugin skeleton (`plugin/`, feature-001): `plugin.json` (`agy-langfuse` 0.1.0), root `hooks.json` registering `SessionStart` / `PostInvocation` / `PostToolUse` (matcher `*`) / `Stop` as no-op loggers (ADR-0003 surface), and metadata-only `hook.py` that always answers `{}` on stdout, ignores stdin, and keeps a best-effort local `hooklog.ndjson`. Verified: `agy plugin validate --strict`, scratch-profile install + `plugin list --json`, and a live sandboxed one-turn gate with all four hooks dispatched and a clean exit.
- Project foundation: `AGENTS.md`, `README.md`, `ARCHITECTURE.md`, `PROGRESS.md`, feature contract (`docs/feature-list.json`), and decision records (`docs/decisions/`).
- Research findings for `agy` 1.5.16 (`docs/research-findings.md`): hook surface inventory, live-probe verdicts (hooks fire; transcript-before-hook ordering), usage-source ranking, and the chosen smallest supported path.
- Versioned reference copies of `agy` 1.5.16's bundled plugin/hook docs (`docs/references/agy-1.5.16-bundled-docs/`) and sanitized probe fixtures (`docs/references/probe-artifacts/`).
