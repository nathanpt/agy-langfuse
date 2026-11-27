# feature-011 — full content capture, always on (ADR-0006)

**Date:** 2026-11-27  **Status:** implemented + verified offline and live

## What changed

The operator overturned the metadata-only scope on 2026-11-27: this plugin was to
follow the family's other harness plugins (`omp-langfuse`, `opencode-langfuse`)
in exporting full content, with no opt-in. `plugin/hook.py` now captures:

- **Generation (`PostInvocation`)** — `langfuse.observation.input` holds the
  context added since the previous model call, oldest first, as
  `[{"role": …, "content": …}]` (the prompt as `user`, tool results as `tool`,
  a resume's system message as `system`); `langfuse.observation.output` holds
  the call record's `content`, `thinking`, and `tool_calls`, keys omitted when
  absent. `usage_for()` became `capture_for()` returning `(usage, content)`;
  content is `None` whenever the record is untrusted (the usage rules of
  ADR-0001 are unchanged). The reader now parses the whole bounded tail
  (`parse_records`) and picks the call record from the list (`call_record`).
- **Tool (`PostToolUse`)** — input is the `toolCall.args` (dict/list as sent, a
  parsed JSON string, or `{"args": <raw>}`); output is the payload's error text
  on a failure, else the `GENERIC` record's `content` at that `stepIdx` (its
  `error` when the record failed).
- **Turn end (`Stop`)** — output is the newest reply with content; an errored
  ending exports the error text agy sent as `status_message`, falling back to
  the fixed sentence `agy ended this execution with an error; agy sent no
  error text` (wording changed from 0.1.0's) only when agy sent none.
- **Root (`SessionStart`)** — `langfuse.trace.input` = the first prompt.
- **Bounds** — one captured text field is cut at `MAX_CONTENT` (65,536 chars),
  a span's total at `MAX_CONTENT_TOTAL` (262,144), and a cut is marked
  `langfuse.observation.metadata.contentTruncated`; identifiers keep
  `MAX_STRING` (256). The OTLP body is UTF-8 now (`otlp_body`
  `ensure_ascii=False`), because prompts are not ASCII.
- **Unchanged** — the local log stays metadata-only (markers with lengths);
  fail-open contract; one span per hook, exported at most twice; usage rules;
  config rules; `SAFE_ATTRIBUTES` (extended with the four new keys) stays a
  closed allow-list.

## Verification (offline)

- `python3 -m unittest discover -s tests` → `Ran 109 tests … OK` (46 hook, 27
  gate, 3 fixture, 3 repo — 30 new or rewritten for content).
- Red proof on scratch copies: five behavior-removal mutations (generation
  content not attached, tool content dropped, truncation never marked, stop
  error text replaced by the fixed sentence, budget cap removed) — **5 of 5
  caught** by the suite; the working file restored byte-identical.
- `python3 probes/live_gate.py --selftest` → **PASS**, every evidence mutation
  rejected, including the new `lf.content` (trusted generations carry content,
  warning ones none) and `lf.forwarded` (the replayed error text must reach
  Langfuse; the injected message, which no hook ever saw, must not) checks.
- `agy plugin validate --strict plugin/` → `✔ Validation passed`; install and
  `plugin list --json` in a scratch profile → `agy-langfuse` enabled.

## Verification (live, agy 1.5.18, Langfuse 4.72.0, project dev1)

The installed binary had self-updated to 1.5.18 since the 1.5.16 baseline, so
the gate pin was bumped and these runs are the 1.5.18 revalidation of the hook
contract. `--preflight` → `{health 200, project dev1, reads legacy, version
4.72.0}`.

- Run 2 (`python3 probes/live_gate.py --accept-onboarding --human
  --langfuse-config ~/.config/agy-langfuse/config.json`): **healthy 38/38
  checks pass, error 28/28, resume 35/35** — exit 1 only because the broken
  scenario's onboarding walk hit `unrecognized screen; nothing was sent`
  before any prompt was sent (a walk flake, no checks ran, nothing exported).
  One gate defect found and fixed first: the backend's reads return the
  captured content as **parsed JSON** (list/dict), not the JSON strings the
  wire carries — `lf.content` now accepts both shapes.
- Content read back from dev1 by trace id (independent `GET
  /api/public/traces/{id}`): trusted generations hold real `input` message
  arrays and `output` objects (e.g. the failed `read_file`'s tool result text
  and the reply `probe-miss`), the ERROR turn end holds the replayed error
  text as `statusMessage`; warning generations hold no content; `costDetails`
  stays empty. A gate defect is when a check is wrong while the hook is right
  — run 2's `lf.content` failure was one (precedent: feature-005).
- Run 3 (`--scenario broken`, standalone): **pass** — the fail-open proof
  holds on 1.5.18; the full-run failure was a flake, not a regression.

## Consequences

- The installed live profile runs **0.2.0** (version bumped before install so
  `agy plugin list` tells the truth; 0.2.0 is unreleased — CHANGELOG carries
  it under `## Unreleased`). Real sessions now export their content to dev1.
- The wire no longer matches tag `v0.1.0`; feature-008's audit describes the
  superseded baseline (its log-side and fixture-side findings stand).
- Export bodies grew from bytes to at most a few hundred KiB per hook;
  ADR-0005's ~0.5 s latency may rise on slow uplinks (not re-measured).
