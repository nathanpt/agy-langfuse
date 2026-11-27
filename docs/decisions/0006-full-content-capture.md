# 0006. Full content capture, always on

**Status:** accepted  **Date:** 2026-11-27

## Context

0.1.0 exported metadata only: identifiers, counters, statuses. Reading such a trace in Langfuse shows `Input: undefined, Output: undefined` on every observation, and the operator cannot see what a session said. The operator ruled on 2026-11-27 that this constraint was recorded in `docs/design.md` by mistake: this project is one of a family of harness Langfuse plugins (`omp-langfuse`, `opencode-langfuse`, the Hermes fork) that all export full content — prompts, replies, tool calls, tool results — and the agy plugin was to follow the same conventions. Content capture is to be unconditional: no opt-in flag, no privacy presets.

The surfaces this needs are proven:

- Every hook payload carries `lastUserInput` (the turn's user prompt); `PostToolUse` carries `toolCall{id, name, args}`; `Stop` carries `error` [Observed, 26 payloads, 2026-11-24].
- The transcript holds the content: `USER_INPUT` records the prompt, `PLANNER_RESPONSE` records the reply `content`, `tool_calls` (name + args), and `thinking`; `GENERIC` records hold one tool call's result as `content` (or its `error` when the call failed) [Observed, fixtures 2026-11-24/26].

## Decision Drivers

- Operator decision 2026-11-27: full export, everything captured, no opt-in — overrides the metadata-only line in `docs/design.md` and hard constraint 1 of `AGENTS.md`.
- Same observation shape as the sibling plugins: generation input/output, tool input/output, trace input.
- Hooks stay bounded and fail-open; the 10 s registered timeout and the retry budget are unchanged.
- Credentials never travel: the endpoint, its keys, and absolute host paths stay out of every export (the repo sweep and the gate's leak scan keep running).
- The local log `hooklog.ndjson` keeps its metadata-only identity: it is a diagnostic file on this host, not the export; content goes to Langfuse, the log keeps markers and counters.

## Considered Options

1. **Capture always, bounded per field (chosen)** — every span carries the content its event has; a per-field cap truncates instead of dropping, with a marker.
2. Capture behind config presets (`metadata-only` … `full-debug`, as `opencode-langfuse` does) — rejected: the operator explicitly ruled out opt-in.
3. Capture unbounded — rejected: a hook must stay bounded; unbounded spans also risk the 4 s per-attempt budget over the wire.

## Decision

Content is captured on every export, from the sources above, with these mappings:

| Observation | `input` | `output` |
|---|---|---|
| Root (`SessionStart`) | `langfuse.trace.input` = the first prompt (`lastUserInput`) | — |
| Generation (`PostInvocation`) | `langfuse.observation.input` = the context added since the previous model call, oldest first, as `[{"role": …, "content": …}]` — the prompt (`user`), tool results (`tool`), a resume's system message (`system`) | `{"content": …, "toolCalls": […], "thinking": …}` from the call's record, keys omitted when absent |
| Tool (`PostToolUse`) | the parsed `toolCall.args` (JSON object when it parses, else `{"args": <raw>}`) | `{"content": …}` from the `GENERIC` record at that `stepIdx`, or `{"error": …}` when the call failed (payload `error`, else the record's) |
| Turn end (`Stop`) | — | `{"content": …}` of the newest reply record; on an error ending, the payload's non-empty `error` text becomes `status_message` in place of the fixed sentence |

Caps and shapes:

- One captured text field is cut at `MAX_CONTENT` (64 Ki chars); a span's captured text in total is bounded by `MAX_CONTENT_TOTAL` (256 Ki chars); past either, the field is cut — never dropped — and `langfuse.observation.metadata.contentTruncated` states it. Identifier strings keep `MAX_STRING`.
- Input/output travel as `langfuse.observation.input` / `langfuse.observation.output` JSON strings, the same form `usage_details` already uses; `langfuse.trace.input` on the root span. Langfuse 4.72.0 takes these attribute values as they arrive (verified in the server source, `OtelIngestionProcessor.extractInputAndOutput`).
- The OTLP body is UTF-8 now: prompts are not ASCII.
- Content is best-effort like usage: a transcript that cannot be read or matched leaves the content attributes off that span; the span itself still exports, and the usage rules of ADR-0001 are unchanged. ADR-0001's "only counters and model leave the reader" clause is superseded by this ADR: the reader now also yields the fields above, behind the same isolation and bounds.
- Error text is content now: a failed tool call and an error turn ending export the text agy sent, bounded like every other field.

## Consequences

- A Langfuse trace of this plugin reads like one of the sibling plugins': prompts, replies, tool calls and results are visible per observation.
- Feature-008's privacy audit inverts on the wire: planted sentinels MUST appear in the exported attributes (and still MUST NOT appear in the log); the endpoint, keys, and paths still MUST NOT appear anywhere. The gate's checks and the unit allow-list change accordingly.
- Export bodies grow from bytes to at most a few hundred KiB; ADR-0005's accepted latency may rise on slow uplinks. The retry budget is unchanged; bodies are still sent at most twice.
- The committed fixtures stay sanitized (`docs/references/probe-artifacts/README.md`); content coverage is proven with synthetic text in tests and by the live gate's own planted prompts.

## Confirmation

- 2026-11-27, feature-011 (offline): unit suite, gate selftest, and strict validation in a scratch sandbox — see `docs/exec-plans/completed/feature-011-full-content-capture.md`.
- 2026-11-27, feature-011 (live): the gate's healthy session exported generations whose `input` and `output` carried the gate's planted prompt and reply, read back by trace id from Langfuse 4.72.0 — same record.
