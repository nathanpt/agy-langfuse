# feature-008 — Privacy audit: metadata-only end to end (completed 2026-11-26)

## What shipped

- `tests/test_fixtures.py` (3 tests): the sanitization method `docs/references/probe-artifacts/README.md` declares, encoded as a check. In every committed JSON fixture, a content-bearing field must be a marker or empty, and every other string must be an allow-listed identifier, an enum word, a UUID, a timestamp, or a path under `/home/<user>/` or a probe's own `/tmp/agy-probe-*` directory. A new identifier is added to the allow-list deliberately.
- `plugin/hook.py`: `count()`, the bound the transcript counters already had (`MAX_COUNTER`), now applied to every integer the payload carries — in the log view, in the span, and in the reader. The module docstring states both caps.
- `tests/test_hook.py`: one new test and two extended tables (43 hook tests).
- `docs/references/probe-artifacts/events.ndjson`: the one raw string the audit found is now a marker. The README's list gains `tool_info.error.message` and now says which fields keep a length and which do not.
- `ARCHITECTURE.md` states the caps in its metadata-only invariant; `docs/research-findings.md` carries the rows this feature observed.

The feature's three steps, and what proves each:

| Step in `docs/feature-list.json` | Evidence |
|---|---|
| Export a full trace from a scratch session and audit every field for prompt/response/tool-arg/output content | One full live gate run with Langfuse. The 29 observations of its four traces, read back raw: 59 observation fields and 24 trace-level fields, each classified below; `input` and `output` empty on all; no sentinel word, key, or host in the response |
| Audit plugin local logs and any committed fixtures for conversation content | The six `hooklog.ndjson` files of the kept tree and 26 tap files: no sentinel, no home path, no config value. The committed fixtures swept leaf by leaf: one raw tool-error message found and sanitized; `tests/test_fixtures.py` keeps it that way |
| Verify redaction caps and that error text is replaced by fixed explanations when capture is off | The real hook run on adversarial payloads for the four events, at the caps: strings drop at 257 characters; integers were unbounded and are now dropped below 0 and from 2^53; an error ending carries the one fixed sentence and no error text |

## How the audit was done

By execution, not by reading. Three passes, each with content planted where a leak would show:

1. **Offline, the real hook.** `plugin/hook.py` was run for the four events with a sentinel in every content-bearing field — the prompt, the tool arguments (5,000 characters), the error text, every path field, an unknown key, the model name, the tool-call id — against a stub Langfuse on localhost that recorded each request body. Every string leaf of each log line and each OTLP body was classified as a fixed word, an id, a number, a timestamp, a marker, a usage object, or anything else. Then the same at the boundaries: 256 and 257 characters, empty and non-ASCII prompts, −1, 2^53 − 1, 2^53, 10^40, and 10^5000, a non-UUID conversation id, an error ending.
2. **Committed fixtures.** Every string leaf of the nine JSON fixtures under `docs/references/probe-artifacts/`, counted by field.
3. **Live.** The full gate with Langfuse and `--keep`; then the kept tree inventoried file by file, and the four traces read back with `urllib`, not the gate's readers, so the trace envelope was audited too.

## Findings

Both were found by running something, and both are fixed.

1. **Payload integers were not capped (hook).** [Observed offline] `executionNum = 10^40` was exported as a 41-digit string and logged as a 41-digit JSON number; `stepIdx = 2^53` was exported, past the bound the transcript reader keeps because a JSON number is not exact there; `executionNum = -1` was logged. Strings were capped at 256. No real payload reaches these values — every `executionNum` observed is 0 — so nothing was exported wrongly; the invariant "size-capped" did not hold for integers. Fix: `count()`, one rule for every payload integer: 0 to 2^53 − 1, else dropped as a wrong-typed field is.
2. **One raw tool-error message in a committed fixture.** [Observed] `events.ndjson` held a 299-character `tool_info.error.message`: agy's permission-denied text, quoting the command the tool was asked to run. The README's list named `payload.error`, transcript `error`, and `result.error`, not this field. The message was the gate's own throwaway probe command, so nothing private was in the repository; the sanitization had still missed a field, and the README also stated that tool arguments keep their length where the fixtures hold a bare `[redacted]`. Fix: the message is `[redacted 299ch]`; the README is corrected; `tests/test_fixtures.py` rejects the line as it was (`('message', 299, …)`).

## What holds, and on what evidence

All items are [Observed] on 2026-11-26 unless marked.

- **No prompt, tool argument, tool output, error text, or path reaches the log or the wire.** Offline with planted content: the log holds `[redacted Nch]` for the prompt and the error text (N = code points, so 7 for `héllo 😀`), a bare `[redacted]` for the arguments, nothing for paths and unknown keys; the wire holds no marker at all. Live, not vacuous: the transcripts of the two scratch sessions hold prompts of 270–558 characters, tool arguments of 77–79, tool outputs of 134–190, and a 19-character error, and the hook's marker for that failed call is `[redacted 19ch]`.
- **Error text becomes a fixed explanation.** An ending agy states as an error is exported at level ERROR with one 65-character sentence as its status message; the text stays in the log as `[redacted Nch]` only. A tool call's error text becomes the word `failed` and level ERROR.
- **Caps.** Strings of 256 characters are logged and exported; 257 are dropped from both. Integers: as fixed above. A 5001-digit integer makes the payload unparsable in Python, so the event is logged with no payload fields and nothing is exported.
- **The log file** is mode 0600, ASCII-only (non-ASCII escaped), one line per hook; stdout is `{}` and stderr empty on every run, exit 0.
- **Every field Langfuse holds** for the four traces of this run (59 on an observation, 24 on a trace):

  | Class | Fields | What they hold |
  |---|---|---|
  | Empty | `input`, `output`; `calculatedInputCost`, `calculatedOutputCost`, `calculatedTotalCost`, `completionStartTime`, `modelId`, `modelParameters`, `promptId`, `promptName`, `promptVersion`, `timeToFirstToken`, `usagePricingTierId`, `usagePricingTierName`, `version`; on the trace `externalId`, `userId`, `release` | null on every row and every trace |
  | Ids | `id`, `parentObservationId`, `traceId`, `sessionId`, `projectId` | 16- and 32-hex ids, the conversation id as a UUID, the project id |
  | Timestamps | `createdAt`, `updatedAt`, `startTime`, `endTime`; on the trace `timestamp` | ISO 8601, server clock |
  | Counters | `completionTokens`, `promptTokens`, `totalTokens`, `latency`, `inputPrice`, `outputPrice`, `totalPrice`, `usage.{input,output,total}`, `usageDetails.{input,output,cacheRead,total}`; on the trace `latency`, `totalCost` | integers |
  | Langfuse's own | `environment` (`default`), `unit` and `usage.unit` (`TOKENS`); on the trace `bookmarked`, `public`, `htmlPath` | fixed words, booleans, a 74-character string |
  | From the hook | `name`, `type`, `level`, `model`, `statusMessage`, `traceName`; `metadata.captureStatus`, `toolStatus`, `stepIdx`, `terminationReason`, `executionNum`; `metadata.attributes.langfuse.*` (type, session id, trace name, level, model name, status message, usage details); `resourceAttributes.service.name`, `scope.name` | four fixed names and the tool name `read_file`; type and level words; the model slug; null or the one fixed sentence; the reason words agy states; step index and execution number; `agy-langfuse` |

  The gate's rows add `sessionId` and `traceName`, which the legacy read keeps on the trace. No field holds anything else.

- **The committed fixtures** hold markers, conversation ids, timestamps, counters, enum words, tool names, the model slug, and paths of the shape `/home/<user>/.gemini/antigravity-cli/brain/<id>/…` and `/tmp/agy-probe-{tui,headless}/workspace`.

## Observations, unchanged by this feature

- The local log keeps each prompt's and each error text's **length** (`[redacted Nch]`). This is the documented behavior (`plugin/hook.py`: "the log keeps its length"), local to a 0600 file, and nothing of it is exported. It is the one place where information about the text itself leaves the hook's memory.
- `modelName`, the tool name, the tool-call id, and `terminationReason` are agy's identifiers, copied as sent up to 256 characters: the first three are logged, and the model name, the tool name, and the reason are exported. An agy that put text there would be exported; nothing observed does.
- `--keep` leaves the whole conversation on disk under `/tmp`: agy's scratch profile (267 files, 5.9 MB in this run), the TUI render logs, the probe workspace. This is the gate's own equipment and agy's data, not the plugin's output. Delete the tree after reading it; this run's tree is deleted.
- The gate's `report.json` names the config file's path (`langfuse_config`), which is under the operator's home. No key or host value is in it.
- `hooklog.ndjson` is append-only and not rotated (PROGRESS, blockers).

## Verification (commands and observed results)

0. Baseline before editing: tree clean at `3dcdd29`; `agy --version` → `1.5.16`; `python3 -m unittest discover -s tests` → `Ran 63 tests … OK`; `python3 probes/live_gate.py --selftest` → `selftest: PASS`.
1. Offline audit, before the fix (throwaway script, synthetic data): the planted prompt, arguments, error text, paths, and unknown key absent from the log and the wire; `executionNum = 10^40` on the wire as a 41-digit string and in the log as a 41-digit number; `stepIdx = 2^53` on the wire; `-1` in the log.
2. The new tests against the unmodified hook → 3 failures, each on the integer that should not be there (`[9007199254740991, 9007199254740992, 10000000000000000000000…, -1] != [9007199254740991, None, None, None]`).
3. After the fix: `python3 -m unittest discover -s tests` → `Ran 67 tests … OK` (43 hook, 21 gate, 3 fixture). The same script: `-1`, `2^53`, and `10^40` are neither logged nor exported; `2^53 − 1` still is; every other line of its output unchanged.
4. `python3 probes/live_gate.py --selftest` → `selftest: PASS`. The gate is unchanged by this feature.
5. The pre-fix `events.ndjson` line through the fixture check → `[('message', 299, 'a content-bearing field holds text')]`; after the fix the three fixture tests pass. Two shapes the check first rejected were its own, not the fixtures': the TUI probe's `cwd` ends in `/workspace`, and agy's tool inventory has a digit (`wait_5_seconds`).
6. Pre-live, no model calls: strict validation, install, and list through the gate's own `Sandbox` in a bwrap scratch sandbox → OK (`agy-langfuse`, enabled, hooks `agy-langfuse`).
7. `python3 probes/live_gate.py --preflight --langfuse-config ~/.config/agy-langfuse/config.json` → `{"health": 200, "project": ["dev1"], "projects": 200, "reads": "legacy", "version": "4.72.0"}`, exit 0.
8. Live, after the operator's approval through a form: `python3 probes/live_gate.py --accept-onboarding --human --keep --langfuse-config ~/.config/agy-langfuse/config.json` → **exit 0** in 213 s.

   | Scenario | Checks | Observed |
   |---|---|---|
   | healthy | 35 of 35 | exits 0, three replies seen; 11 hooks, 11 log lines; `send.ok` 14 of 14; `lf.trace` 14 rows, `74cceb9a79c346a385c4b38a6f5b3dee`; `lf.metadata-only` `leaked=[]`; `usage.matched` 5 of 5; `log.metadata-only` `leaked=[]`; slowest hook 898 ms |
   | broken | 5 of 5 | exit 0; all four events tapped; 0 log lines; every stderr empty |
   | error | 25 of 25 | `send.ok` 3 of 3; `lf.trace` 3 rows, `a1d9f2bd90714dd89ee0d7f843f59907`; `error.forwarded-none` 2 of 2, `lf.forwarded-none` 2 of 2; slowest hook 511 ms |
   | resume | 32 of 32 | exits `[0, 0]`; `send.ok` 12 of 12; `lf.trace` 9 rows, `7cda39cf3e39429d9cb9a5e555419116`; `lf.resume.unchanged` 5 of 5; `lf.rootless` 3 rows; slowest hook 515 ms |

   The three older scenarios ran through `run_session()` for the first time; all passed. Hooks dispatched: healthy 11, broken 4 (tapped), error 2, resume 9, plus 7 replays that spend no model call. About twelve model calls, by AGENTS.md's estimate; the gate cannot count them.

9. The kept tree (484 files), inventoried with a throwaway script:

   | Files | Count | Sentinel | Home path | Key or host |
   |---|---|---|---|---|
   | `hooklog.ndjson` (4 sessions, 2 replays) | 6 | 0 | 0 | 0 |
   | `*.rows.json`, `report.json` | 5 | 0 | 1 (`report.json`: the config path) | 0 |
   | taps: `.out`, `.err`, `.ev`, `.ms`, `.rc` | 134 | 0 | 0 | 0 |
   | the injector's `stated.json` and the broken session's one tap | 2 | 0 | 0 | 0 |
   | replay transcripts (`corrupt.jsonl`, `drifted.jsonl`) | 4 | 0 | 0 | 0 |
   | other files under the four scratch homes (24); plugin copies, the tap shim, the injector, the broken copy (33) | 57 | 2 (the injector's own text) | 0 | 0 |
   | agy's scratch profile | 267 | 42, by design | 0 | 0 |
   | TUI render logs, probe workspace | 9 | 9, by design | 0 | 0 |

   `.out` is `{}` on 26 of 27 taps (the broken session's `PostToolUse` ran with stdout closed); `.err` is empty on all 27. In the logs: every payload key is on the allow-list, `send` is `ok` on every line, markers only for the prompt, the error text (`[redacted 19ch]`, `[redacted 69ch]`) and the arguments (`[redacted]`).

10. Independent reads (`urllib`, an explicit User-Agent) of `GET /api/public/traces/{id}`, four times HTTP 200: 19923, 4823, 13003, and 4827 bytes; 29 observations; `input` and `output` empty on all 29 and on the four traces; no sentinel word, key, or host value in any.

None of the four sandbox conversation ids exists in the live profile, and the plugin is not installed there. The kept tree is deleted.

## Footprint in project dev1

| Trace id | Origin | Observations | Intended |
|---|---|---|---|
| `74cceb9a79c346a385c4b38a6f5b3dee` | the healthy session, plus three replayed warning generations | 14 | yes — the feature's proof |
| `a1d9f2bd90714dd89ee0d7f843f59907` | the error session, plus one replayed error ending | 3 | yes |
| `7cda39cf3e39429d9cb9a5e555419116` | the resumed conversation | 9 | yes |
| `d76707b6db8342c1b8a8af88c80440d0` | a conversation that never had a root | 3 | yes |

Every observation holds identifiers, fixed names, token counts, the model slug, a step index, a status word, a termination reason, an execution number, and — on one — the fixed sentence. feature-007's record counted eleven `agy-conversation` traces in the project after its run, so there are fifteen by that count; this run did not list the project.

## Mistakes made while auditing, and what they cost

- Several throwaway commands produced nothing (a quoting error, a wrong path, a relative path handed into the sandbox) before the audit script ran. The first real evidence came from running the hook, and every claim above comes from a run whose output is in this record.
- Two edits to the throwaway script landed one line off and overwrote a table; both showed as a `NameError` on the next run. One edit to the fixture test did the same to an allow-list row and showed as 28 false rejections. None reached a committed file untested.
- The first field inventory came from the gate's `*.rows.json`, which leaves out the trace envelope. The independent read was added for that reason.

## Not included and known limitations

- **The full-field classification is not a standing gate check.** The gate still checks what it checked: no sentinel word in the rows, `input` and `output` empty, no status message but the fixed one. The classification of all 83 fields was done once, here, by a throwaway script.
- **The evidence is one full live run** of the gate's four scenarios, with the gate's own prompts. Whether agy puts other text into `modelName`, a tool name, or `terminationReason` in other use is not observed; the hook exports those as sent, up to 256 characters.
- **Local-path leakage by length**: the log's markers show how long each prompt and error text is.
- Subagent, swarm, and background model calls remain untested (PROGRESS, blockers); nothing here changes that.
- `tests/test_fixtures.py` judges the JSON fixtures; the two `drive_tui*.py` scripts and the probe plugin stay out of it by the README's own exception.
