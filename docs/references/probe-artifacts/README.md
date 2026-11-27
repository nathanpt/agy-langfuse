# Probe artifacts — provenance and sanitization

Captured 2026-11-24 from live probes of `agy` 1.5.16 run in scratch locations (`/tmp/agy-probe-tui`, `/tmp/agy-probe-headless`). The `/tmp` originals are perishable; these copies are the durable evidence for `docs/research-findings.md` and the fixtures referenced by `ARCHITECTURE.md`.

## Files

| File | What it is |
|---|---|
| `hooklog.ndjson` | All 26 hook invocations across three scratch sessions: `{hook, ts, payload}` — payload schema ground truth |
| `race.log` | Millisecond watcher timeline proving the transcript record lands before its `PostInvocation` hook |
| `sanitized-sample-small.jsonl`, `sanitized-sample-large.jsonl` | Transcript record schema samples (record types, usage counters, IDs) |
| `sanitized-sample-resume.jsonl` | A conversation opened with one `read_file` turn and resumed with `--conversation <id>` (agy 1.5.16, 2026-11-26, live gate run): the resumed turn's first invocation gets a `SYSTEM_MESSAGE` under its own step index and its model record one step later |
| `events.ndjson`, `events-tool.ndjson`, `events-multiturn.ndjson` | Headless `--output-format stream-json` event streams: no-tool, tool-call, two-turn (stdin stream-json) |
| `result-json.json` | Headless `--output-format json` final envelope |
| `plugin/` | The probe plugin source (hook-only logger) that passed `agy plugin validate --strict` |
| `drive_tui.py`, `drive_tui2.py` | pty drivers for scripting interactive TUI sessions (reusable probe tooling) |

`../agy-1.5.16-bundled-docs/` holds verbatim copies of `agy` 1.5.16's own bundled docs (`hooks.md`, `plugins.md`) and the hook contracts extracted from the binary — the version-pinned ground truth for the hook contract.

## Sanitization applied (committed fixtures stay sanitized per ADR-0006; only the export carries content)

- `payload.lastUserInput`, `payload.error`, transcript `content`, `thinking`, `error`, stream `text_delta`, `tool_info.output`, `tool_info.error.message`, `result.response`, `result.error`, `race.log` `text` → replaced with `[redacted <n>ch]` (structure and lengths kept).
- `payload.toolCall.args`, transcript tool-call `args`, `tool_info.parameters` → replaced with `[redacted]` (structure kept, no length).
- Local username genericized: `/home/nathan` → `/home/<user>` (path *shape* is kept — it documents the `brain/<conversationId>` layout).
- Conversation IDs, step indices, usage counters, timestamps, hook names, model slugs kept verbatim — they are the schema evidence.
- The two `drive_tui*.py` scripts intentionally retain our own throwaway probe prompts (e.g. "Reply with exactly: alpha-one"); they are our code, not captured conversation.
- `tests/test_fixtures.py` checks this mechanically: in the JSON fixtures, every content-bearing field is a marker and every other string is an identifier, an enum word, a timestamp, or a path under `/home/<user>/` or a probe's `/tmp/agy-probe-*` directory. It found one raw tool-error message in `events.ndjson` (feature-008, 2026-11-26), now a marker.

Re-run sanitization whenever new probe evidence is captured; never commit raw transcripts, raw hook payload text fields, or screen captures.
