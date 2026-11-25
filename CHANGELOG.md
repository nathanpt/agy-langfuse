# Changelog

All notable user-visible changes to this project are documented here.

## Unreleased

### Added

- Hook-only plugin skeleton (`plugin/`, feature-001): `plugin.json` (`agy-langfuse` 0.1.0), root `hooks.json` registering `SessionStart` / `PostInvocation` / `PostToolUse` (matcher `*`) / `Stop` as no-op loggers (ADR-0003 surface), and metadata-only `hook.py` that always answers `{}` on stdout and keeps a best-effort local `hooklog.ndjson`. Verified: `agy plugin validate --strict`, scratch-profile install + `plugin list --json`, and a live sandboxed one-turn gate with all four hooks dispatched and a clean exit.
- Project foundation: `AGENTS.md`, `README.md`, `ARCHITECTURE.md`, `PROGRESS.md`, feature contract (`docs/feature-list.json`), and decision records (`docs/decisions/`).
- Research findings for `agy` 1.5.16 (`docs/research-findings.md`): hook surface inventory, live-probe verdicts (hooks fire; transcript-before-hook ordering), usage-source ranking, and the chosen smallest supported path.
- Versioned reference copies of `agy` 1.5.16's bundled plugin/hook docs (`docs/references/agy-1.5.16-bundled-docs/`) and sanitized probe fixtures (`docs/references/probe-artifacts/`).
- Handler contract tests (`tests/test_hook.py`, stdlib `unittest`): metadata-only log content, `{}` response with empty stderr and exit 0, stdin draining, unwritable log, closed stdin and stdout, swallowed handler errors, and — against a stub Langfuse on localhost — the exported span, configuration, and every fail-open export path. `tests/test_gate.py` runs the gate's own Langfuse readers (preflight, trace query, config file) against the same stub.
- Live gate (`probes/live_gate.py`): runs `agy` 1.5.16 in a throwaway bwrap sandbox, drives the TUI, and checks hook dispatch, the metadata-only log, each hook's stdout, exit code, and wall time through an interpreter tap, and fail-open with a deliberately broken handler that fails before it logs or exports. With `--langfuse-config` it also checks the rows Langfuse holds for the trace — Observations API v2 where the server has it, else the legacy trace read; `--preflight` reads the server version, the project name, and that read path. `--selftest` proves offline that the checks reject bad evidence.
- Langfuse export (feature-003): each hook sends one OpenTelemetry span over OTLP/HTTP JSON to a self-hosted Langfuse v4. `SessionStart` sends the conversation's root span; later hooks send child spans into the same trace (trace id = conversationId as UUID hex; sessionId = conversationId on every span). Only identifiers and fixed names leave the machine. Verified live against Langfuse 4.72.0: a two-turn sandboxed session produced one trace of 7 observations with the conversation's session id, and the trace holds no prompt, reply, argument, error, or path text.
- Configuration: `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_BASE_URL`, else `~/.config/agy-langfuse/config.json` (mode 0600; `host`, `publicKey`, `secretKey`). There is no default endpoint; an unconfigured hook opens no connection and logs `unconfigured`.
- `docs/decisions/0004-otlp-ingestion-export-once.md`: OTLP replaces legacy REST (ADR-0002 is superseded); each span is built once and exported at most twice with identical bytes.

### Changed

- `plugin/hook.py` now reads stdin (1 MiB kept, the rest drained) and logs `{"hook", "ts", "payload"}` per event. `payload` is an allow-listed metadata view: prompts, tool arguments, and error text become `[redacted …]` markers; path fields and unknown keys are dropped. Any handler error is swallowed before the single `{}` response, so a broken handler still exits 0 and the session is undisturbed. Verified live in a two-turn sandboxed session (7 hook runs, every exit 0, every stdout `{}`) and in a broken-handler session.
- The hook log line gains `send` — `status` (a fixed word), `attempts`, `ms` — recording what became of the Langfuse export. No host, key, or server response text is ever written.
