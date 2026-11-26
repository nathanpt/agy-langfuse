# feature-005 — Tool observations: status and step index (completed 2026-11-25)

## What shipped

- `plugin/hook.py` — on `PostToolUse`, the tool span gains two attributes:
  - `langfuse.observation.metadata.toolStatus` is `ok` or `failed`, as the payload's documented `error` field states it: absent, null, or empty is `ok`; anything else is `failed`. The error text is read for its emptiness and its length only.
  - `langfuse.observation.metadata.stepIdx` is agy's `stepIdx` for the call, so the observation joins the transcript record of that step. A step that is not a non-negative integer is not exported.
  - A failed call is also exported at `langfuse.observation.level = ERROR`.
  - The `PostToolUse` log line gains `tool`: `{"status": "ok"}` or `{"status": "failed"}`. `{"status": "unavailable"}` is written only when no payload could be read; such a line sends nothing.
  - Nothing else changes: one span per hook, one request, the same span ids, exit 0 and `{}` on every path.
- `tests/test_hook.py` (38 tests) and `tests/test_gate.py` (17 tests).
- `probes/live_gate.py`:
  - The healthy session has a third turn: `read_file` on `probe-missing.txt`, a file that does not exist.
  - New checks: `dispatch.turn-3`, `tool.status`, `tool.step-correlated`, and `lf.tool`.
  - The gate reads the transcript's record of each tool step and derives each tool observation id on its own.
  - Two gate defects that only a live run could show were fixed (see below).
- No new decision: ADR-0003 already fixes `PostToolUse` → tool observation for "name/status/correlation". Its Confirmation section now cites this feature's evidence.

The feature's three steps, and what proves each:

| Step in `docs/feature-list.json` | Evidence |
|---|---|
| Scratch session with a successful and a failing tool call | Every live run: turn 2 reads a file that exists, turn 3 one that does not (`dispatch.turn-2`, `dispatch.turn-3`) |
| One tool observation per `PostToolUse` with name, structured status, and `stepIdx` correlation | `lf.observations` (as many `TOOL` rows as `PostToolUse` hooks, same names), `lf.tool`, `tool.status`, `tool.step-correlated` |
| No raw tool arguments or output text in the observation, verified against the trace body | `lf.metadata-only` and an independent read of the trace with curl |

## Contract readings (presented with the plan, 2026-11-25)

1. **"Structured status" = a level and a word.** `ERROR` is how Langfuse flags a failed observation; both other plugins in this stack do the same (`omp-langfuse/src/handlers/tool.ts`, `opencode-langfuse/src/tools.ts`). `toolStatus` keeps it machine-readable. No `statusMessage`: it would be either content or a redundant fixed sentence.
2. **No "unknown" status on the wire.** The documented contract fixes absent, null, and empty as success, so a failed call is never reported `ok`.
3. **"stepIdx correlation"** = the observation carries agy's `stepIdx`, and the gate proves that number is agy's: the transcript holds the call's own record at that `step_index`. A tool span's parent stays the root.
4. **The scratch session** is the gate's third turn. A run costs 7 model calls instead of 5.
5. **"Verified against the trace body"** = the gate reads the rows by trace id and checks each tool row against the log, and no sentinel word — prompt, reply, or the missing file's name, which is in the failed call's arguments and its error text — occurs anywhere in the rows.
6. **No new ADR.**

One reading was added after run 1: the transcript record's status must agree with what agy stated — `DONE` for a call agy reports `ok`, `ERROR` for one it reports `failed`.

## Verification (commands and observed results)

0. Baseline before editing: tree clean at `e6ae031`; `agy --version` → `1.5.16`; `python3 -m unittest discover -s tests` → `Ran 51 tests … OK`; `python3 probes/live_gate.py --selftest` → `selftest: PASS`.
1. `python3 -m unittest discover -s tests` → `Ran 55 tests in 7.382s — OK` (38 hook, 17 gate).
2. Red proof (throwaway script, scratch copies, every run with a scratch `HOME`) → `red-proof: PASS (38/38 detected)`: 18 behavior-removal mutations in `plugin/hook.py`, 7 in the gate's readers, 13 in its checks; both unmodified controls green. The detectors are the named tests for the hook and the readers, and the gate's own `--selftest` for the checks.
3. `python3 probes/live_gate.py --selftest` → `selftest: PASS` (195 evidence mutations rejected).
4. Pre-live, no model calls and no real server: the installed hook inside the real bwrap sandbox, against a local stub. `agy plugin validate --strict` and the install passed in the scratch profile; the tool spans carried `stepIdx`, `toolStatus`, and `level` ERROR only on the failed call; their ids equaled the gate's derivation; no sentinel, host, or path on the wire or in the log.
5. `python3 probes/live_gate.py --preflight --langfuse-config ~/.config/agy-langfuse/config.json` → `{"health": 200, "project": ["dev1"], "projects": 200, "reads": "legacy", "version": "4.72.0"}`, exit 0. Read-only; run before each run that writes, identical each time.
6. Run 1, `python3 probes/live_gate.py --accept-onboarding --human --keep` → exit 1 in 124 s. Healthy 24 of 25, broken 5 of 5. Nothing was sent (`send.unconfigured`: 14 hooks).

   | Check | Observed |
   |---|---|
   | session.completed | exit 0; replies `alpha-one` and `probe-ok` seen; `probe-miss` **not** seen — the gate's defect, see below |
   | log.shape … tap.stderr (14 checks) | 11 lines; `PostToolUse` lines carry `tool`; nothing leaked; every exit 0; every stdout `{}` |
   | dispatch.turn-3 | delta `{PostInvocation: 2, Stop: 1, PostToolUse: 1}` |
   | tool.status | `[{'status': 'ok'}, {'status': 'failed'}] errors=['', '[redacted 19ch]']` |
   | tool.step-correlated | steps `[4, 8]`, records `[['GENERIC', 'DONE'], ['GENERIC', 'ERROR']]` |
   | usage.matched | invocations 5, matched 5, steps `[1, 3, 5, 7, 9]` |
   | hook.time-bounded | slowest hook 51 ms (limit 10 000 ms) |

7. Run 2, `python3 probes/live_gate.py --accept-onboarding --human --langfuse-config ~/.config/agy-langfuse/config.json` → exit 1 in 105 s. Healthy 32 of 33, broken 5 of 5. All 14 exports accepted on the first attempt; 14 rows read back by trace id `9326155e8bf848439a1da58daa6e4100`. The one failing check was `lf.tool` (`tools=2 held=0 errored=1`) — the gate's defect, see below. Slowest hook 534 ms; rows visible 3.1 s after the session ended.

8. The same command, run 3, with both gate defects fixed → **exit 0**. Healthy 33 of 33, broken 5 of 5.

   | Check | Observed |
   |---|---|
   | session.completed | exit 0; replies `alpha-one`, `probe-ok`, and `probe-miss` seen |
   | log.shape … tap.stderr (14 checks) | 11 lines; nothing leaked; every exit 0; every stdout `{}` |
   | hook.time-bounded | slowest hook 529 ms (limit 10 000 ms); broken session 51 ms |
   | send.ok | 14 of 14 `ok`, one attempt each (11 session hooks + 3 replays) |
   | lf.trace | 14 rows, one trace id `eb7e8e1cf9874d06af4bebbabc902846` |
   | lf.root / lf.session | one root `agy-conversation`; all thirteen children name it as parent; one session id equal to the conversationId |
   | lf.observations | `AGENT` 1, `GENERATION` 8, `SPAN` 3, `TOOL` 2 — equal to the hook counts |
   | lf.tool | `tools=2 held=2 errored=1` |
   | lf.usage | 5 of 5 session generations hold their transcript record's `input`, `output`, `cacheRead`, and model |
   | lf.unavailable | 3 of 3 replayed generations are the only WARNING rows |
   | lf.metadata-only | no sentinel word in the rows; `input`, `output`, `statusMessage` empty |
   | tool.status / tool.step-correlated | as in run 1 |
   | usage.matched | invocations 5, matched 5, steps `[1, 3, 5, 7, 9]` |

   Logged usage per step: 1 `{input 10363, output 71, cacheRead 0}`; 3 `{2233, 160, 8306}`; 5 `{2304, 26, 8490}`; 7 `{2195, 142, 8745}`; 9 `{2222, 12, 8891}`; model `gemini-4-neon-high` on each.

   Rows became visible 0.6 s after the session ended (read path: legacy).

9. Independent reads with curl (not the gate's code), both HTTP 200:

   | Trace | Origin | Tool rows |
   |---|---|---|
   | `9326155e8bf848439a1da58daa6e4100` | run 2 | `d1122f4a035f49fd` `read_file` DEFAULT `toolStatus ok` `stepIdx 4`; `e1dd8fa47f7dd0b9` `read_file` ERROR `toolStatus failed` `stepIdx 8` |
   | `eb7e8e1cf9874d06af4bebbabc902846` | run 3 | `52a744abbcdb8409` `read_file` DEFAULT `toolStatus ok` `stepIdx 4`; `50de462bb599cb03` `read_file` ERROR `toolStatus failed` `stepIdx 8` |

   In each: 14 observations, all children of one root; the failed tool is the only row at level ERROR; the three replayed generations are the only WARNING rows; no probe sentinel word occurs anywhere in the response; `input`, `output`, and `statusMessage` are empty on every observation.

Model calls spent: 21 (7 per live run).

The operator approved the first two runs with the plan, run 2 after run 1 was reported, and run 3 after the diagnosis of both failures.

## Observed on agy 1.5.16 and on Langfuse 4.72.0 during this feature

All items are [Observed] on 2026-11-25.

- **`PostToolUse` fires on a genuine tool failure** — in 3 of 3 sessions. Its `error` is a non-empty string (19 characters for a `read_file` on the missing file), where a successful call carries `error: ""`. This closes open question 2 in `docs/research-findings.md`.
- **The transcript record of a failed call says so.** At the `stepIdx` of the failed call the record is `source MODEL`, `type GENERIC`, `status ERROR`, with an `error` string and a `content`. The successful call's record is `status DONE` with a `content` and no `error` field. `stepIdx` equals that record's `step_index` (4 and 8 in the gate's session).
- **The model made exactly the call it was asked for**, three times out of three: one `read_file` on the missing file, then the requested reply, no other tool.
- **Langfuse returns a metadata value that is a JSON number as a number.** `stepIdx` is sent as the string `"4"` and comes back from the legacy read as `4`; `toolStatus` stays a string. The metadata-prefixed attributes become first-level `metadata` keys and are not repeated under `metadata.attributes`, which holds `langfuse.observation.type`, `langfuse.observation.level`, `langfuse.session.id`, and `langfuse.trace.name`. `metadata` also carries `resourceAttributes` and `scope`.
- **Hook wall time:** 50–51 ms without an export; 529–534 ms for the slowest hook with one.

## Mistakes found by the live runs, and their fixes

1. **The gate looked a reply up in the wrong place** (run 1). The model did reply `probe-miss`; it is in the render log right after the third prompt. The gate sliced the *stripped* screen text with a *raw* byte offset. In run 2's render the raw buffer is 32,649 bytes and the stripped text 21,325; the third turn's raw mark is 21,541, past the end of the stripped text, so the window was empty. With two turns the same code passed: the first reply comes early, where the two offsets barely differ, and the second was found only because agy repaints the conversation at the end. The defect was in the gate since feature-002. Fix: `replies_seen()` slices the raw buffer between a turn's mark and the next one, then strips the escape sequences. Protected by a unit test and a red-proof mutation.
2. **The gate compared a number with a string** (run 2). Langfuse returns `stepIdx` as a number; the check compared it with `"4"`. The trace itself was right. Fix: both sides are compared as text; the tests' row builder now decodes digit strings the way the server does; the selftest's evidence holds numbers.
3. **Why 55 tests, 195 selftest mutations, and a 38/38 red proof did not catch either.** The gate's offline evidence is written by the gate: the reply lookup was live-only code with no test, and the Langfuse row shape in the tests is a hand-written model. Both defects sat on a boundary that only a real agy or a real Langfuse can exercise. What is still in that position: the TUI driving code and the model's behaviour.

Found offline, before any live run: the first version of the gate's `step_kinds` dropped the record's `status` (caught by its new unit test), and two selftest mutations I mistyped were reported as not detected.

## Deviations from the plan

- Three live runs instead of two: run 1 did not pass as a whole, so run 2 waited for a second approval; run 2 did not pass either, so run 3 waited for a third.
- The correlation check was tightened after run 1 showed the transcript status: `DONE` for `ok`, `ERROR` for `failed`.
- The step is compared as text, because Langfuse returns it as a number.
- Run 1's kept scratch tree was read for the evidence above and then deleted.

## Footprint in project dev1

| Trace id | Origin | Observations | Intended |
|---|---|---|---|
| `9326155e8bf848439a1da58daa6e4100` | run 2 | 14 | yes — the same proof as run 3; the exit 1 was the gate's own comparison |
| `eb7e8e1cf9874d06af4bebbabc902846` | run 3 | 14 | yes — the proof with the gate at exit 0 |

Every observation holds identifiers, fixed names, token counts, a model slug, a step index, and a status word. Six of the twenty-eight are the deliberate warnings of the replays. The project holds five `agy-conversation` traces in total; none is unintended.

## Not included and known limitations

- No turn outcome (feature-006). No tool start time or duration: a tool span's start and end are the hook's own time.
- A failed tool call is at level ERROR, so a trace with one shows as errored in Langfuse.
- `toolCall.id` keys the span but is not exported as metadata.
- Hook-denied tool calls are still the only kind never seen to reach `PostToolUse`.
- `hooklog.ndjson` is append-only and not rotated (unchanged).
