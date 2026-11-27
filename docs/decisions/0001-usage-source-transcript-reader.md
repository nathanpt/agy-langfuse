# 0001. Usage source: PostInvocation trigger + isolated transcript reader

**Status:** accepted  **Date:** 2026-11-24

> Amended 2026-11-27 by [ADR-0006](0006-full-content-capture.md): the clause
> "its counters and its `model` are the only values that leave the reader" is
> superseded — the reader now also yields the record's `content`, `thinking`,
> and `tool_calls` for the generation's input and output, behind the same
> isolation and bounds. The usage rules below are unchanged.

## Context

Interactive `agy` sessions expose no documented token usage anywhere: hook payloads carry zero usage fields (verified live on 1.5.16), native OTLP does not exist (issue #366 open since 2026-06), and debug logs carry none. The only interactive per-model-call usage lives in the internal `transcript_full.jsonl`, an undocumented schema. Upstream FRs #49/#366 would eventually remove the need.

## Decision Drivers

- design.md: prefer documented sources; a transcript parser, if unavoidable, must be isolated, bounded, and treat missing/late/changed records as unknown rather than zero.
- Per-model-call granularity is required (usage per generation, not per turn).
- Must work in TUI (primary surface) and `-p` without different code paths where possible.

## Considered Options

1. **PostInvocation hook + bounded transcript tail read (chosen)** — documented trigger + correlation (`conversationId`, `initialNumSteps`, `transcriptPath`); usage from the record `step_index == initialNumSteps`.
2. Headless `stream-json` usage — documented and complete (incl. thinking tokens) but print-mode only; no TUI coverage.
3. Native OTLP — does not exist.
4. `conversations/<id>.db` SQLite — protobuf blobs; a community decode matched 1 of 5 fields.

## Decision

`PostInvocation` is the lifecycle trigger and ID/correlation source. An isolated parser reads a bounded tail of `transcriptPath` and matches the record by `step_index == initialNumSteps`, `source == MODEL`, `type == PLANNER_RESPONSE`, `status == DONE`. One exception, added 2026-11-26 (feature-007): when the newest record at that index is a system message (`source SYSTEM`, `type SYSTEM_MESSAGE`), which is what agy puts under the first invocation of a resumed conversation, the record is the one at the next index. `usageDetails = {input, output, cacheRead}` and `model` come from that record. Absent, late, unparsable, or schema-drifted ⇒ omit `usageDetails` (`captureStatus: unavailable`, WARNING), never zeros. Thinking and cache-write tokens are unknown-by-construction in TUI. If #49 or #366 ships a documented usage source, the parser is deleted and replaced.

## Consequences

- One undocumented-schema dependency remains, confined to the parser module; every agy release revalidates it.
- Timing risk eliminated empirically: the completed record lands 5–20 ms before PostInvocation (observed every invocation across three sessions).
- One observed exception to the step-index match: a TUI conversation resumed with `--conversation` gets a `SYSTEM_MESSAGE` under its first invocation's `initialNumSteps`, and that call's record sits one step later. The reader skips that one step, and only for a system message; any other inserted step leaves the usage unknown.
- Cache-read 0 is volatile server behavior and is recorded as a fact, not treated as an error.

## Confirmation

- 2026-11-26, feature-007: live run 1 (the gate's resume scenario, without Langfuse) → exit 1, 21 of 22 — the call that starts at step 5 read the system step there and logged unknown; the transcript of that run shows the system message at 5 and the `DONE PLANNER_RESPONSE` record at 6 (`sanitized-sample-resume.jsonl`). After the amendment: `python3 -m unittest discover -s tests` → `Ran 63 tests … OK`; red proof on scratch copies → 87 of 87 mutations detected; `python3 probes/live_gate.py --selftest` → PASS (432 evidence mutations rejected). Live run 2 (the same scenario with Langfuse) → exit 0, 32 of 32: that call logged its record's counters, and its generation came back from Langfuse 4.72.0 with them. Record: `docs/exec-plans/completed/feature-007-resume-replay.md`. The operator approved the amendment on 2026-11-26, after both live runs.
- 2026-11-24 live probes: 26 hook payloads captured; `race.log` timeline shows transcript mtime preceding each PostInvocation; counter arithmetic verified additive (`input + cache_read` = prompt total) across turns and resume. Fixtures: `docs/references/probe-artifacts/`. Findings: `docs/research-findings.md`.
- 2026-11-25, implemented and live on agy 1.5.16: `python3 probes/live_gate.py --accept-onboarding --human` → exit 0, healthy 20/20 — 3 of 3 `PostInvocation` hooks logged the counters of the `DONE PLANNER_RESPONSE` record with their own `initialNumSteps`, and 3 replays with an absent, a corrupt, and a drifted record logged unknown. `python3 probes/live_gate.py --accept-onboarding --human --langfuse-config <path>` → exit 0, healthy 29/29 — the 3 generations in Langfuse 4.72.0 held their record's `input`, `output`, and `cacheRead`; the 3 replayed ones were WARNING with no usage. `python3 -m unittest discover -s tests` → `Ran 51 tests … OK`; red proof on scratch copies → 61 of 61 behavior-removal mutations detected. Record: `docs/exec-plans/completed/feature-004-model-call-usage.md`.
