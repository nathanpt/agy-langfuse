# feature-006 — Stop records the turn/execution outcome (completed 2026-11-26)

## What shipped

- `plugin/hook.py` — on `Stop`, the turn-end span gains:
  - `langfuse.observation.metadata.terminationReason`: the `ExecutorTerminationReason` name agy states, exported whenever it is a string of at most 256 characters.
  - `langfuse.observation.metadata.executionNum`: agy's execution number for a non-negative integer, sent as a string; Langfuse returns it as a number.
  - When agy states an error — the reason `ERROR`, or an `error` that is present and not empty — the span is exported at `langfuse.observation.level = ERROR` with `langfuse.observation.status_message` set to one fixed sentence: `agy ended this execution with an error; no error text is exported`.
  - The `Stop` log line gains `stop`: `{"status": "ok"}`, `{"status": "error"}`, or `{"status": "unavailable"}` when no payload could be read. The error text is read for its emptiness and its length only.
  - Nothing else changes: one span per hook, one request, the same span ids, exit 0 and `{}` on every path.
- `tests/test_hook.py` (41 tests) and `tests/test_gate.py` (20 tests).
- `probes/live_gate.py`:
  - For the healthy session: `stop.ended` — each `Stop` states `NO_TOOL_CALL`, no error, and an execution number, and the hook logged `ok`.
  - For every session with Langfuse: `lf.outcome` — each turn-end row holds the reason and the execution number its `Stop` line states, at level ERROR with the fixed sentence exactly when the hook logged an error; and `lf.metadata-only` — no status message on any other row.
  - A third scenario, `error`: one turn that a second, gate-only plugin ends. That plugin (`agy-gate-fault`, written by the gate into the scenario's scratch profile) answers the first `PostInvocation` with an injected `errorMessage` and `terminate`, as agy documents, and keeps what agy states to the `Stop` hooks in the scratch tree. The gate checks that the hook recorded that ending as agy states it and that neither the injected sentence nor agy's error text occurs in the plugin log or in Langfuse (`error.stated`, `error.forwarded-none`, `lf.forwarded-none`).
  - A replayed error ending: after the error session the gate runs the installed hook once on a `Stop` payload it writes itself — reason `ERROR`, `executionNum 1`, an error text the gate knows — and requires it to come back as the only row at level ERROR, with the fixed sentence and without the text (`replay.error-stated`, `lf.error`). No model call is spent.
  - The checks that the healthy and the error session share are each one function now (`log_checks`, `tap_checks`, `delivery_checks`, `rows_checks`); the report and the `--human` output gain `stops` and `replayed_stops`.
- No new decision: ADR-0003 already fixes `Stop` as the outcome hook. Its Confirmation section now cites this feature's evidence.

The feature's two steps, and what proves each:

| Step in `docs/feature-list.json` | Evidence |
|---|---|
| Scratch session ending normally, then one with an induced error | Every live run: the healthy session, three turns left to end on their own; the error session, one turn that a gate-only plugin ends with an injected error |
| Outcome metadata (`terminationReason`, `executionNum`) on the trace | `stop.ended`, `error.stated`, `lf.outcome`: three endings `NO_TOOL_CALL` with `executionNum 0` in the healthy trace, one `TERMINAL_CUSTOM_HOOK` with `executionNum 0` in the error session's trace |
| Error case marked ERROR level with a fixed explanation, no raw error string forwarded | Against a stub, for every payload shape that states an error (`tests/test_hook.py`). Live, for one replayed ending: the only row at level ERROR, `statusMessage` equal to the fixed sentence, the replayed text in neither the log nor Langfuse |

## Contract readings (presented with the plan, 2026-11-26)

1. **An ending is an error when agy states one, by either field.** Both are documented for that purpose ("Execution terminated due to an error"; `error` "present if stopped due to error"). A failed tool call inside a turn does not make the ending an error — confirmed by the healthy session's third turn.
2. **The reason is exported as agy states it, with no allow-list.** The docs list nine reasons; the 1.5.16 binary holds thirteen names (`CHAINED`, `EARLY_CONTINUE`, `HALTED_STEP`, `UNSPECIFIED` in addition). An allow-list would drop a reason agy actually states.
3. **The fixed explanation goes in `statusMessage`**, Langfuse's own field for it, as this stack's other plugins do. Feature-005 chose none for a failed tool because it would have been a redundant sentence; here the feature list asks for a fixed explanation.
4. **`fullyIdle` and `continuationActive` are not exported.** The feature step names `terminationReason` and `executionNum` only.
5. **The induced error is agy's documented one**: a hook's `PostInvocation` answer with an injected `errorMessage` and `terminate`.
6. **No new ADR.**

One reading was added after run 1: a turn that another hook ends with an injected error is not an error ending, because agy tells `Stop` only `TERMINAL_CUSTOM_HOOK` with an empty `error`.

## Verification (commands and observed results)

0. Baseline before editing: tree clean at `b7348b0`; `agy --version` → `1.5.16`; `python3 -m unittest discover -s tests` → `Ran 55 tests … OK`; `python3 probes/live_gate.py --selftest` → `selftest: PASS`.
1. `python3 -m unittest discover -s tests` → `Ran 61 tests in 8.368s — OK` (41 hook, 20 gate).
2. Red proof (throwaway script, scratch copies, every run with a scratch HOME) → before run 1: 47 of 47 behavior-removal mutations detected (22 in `plugin/hook.py`, 4 in the gate's injector, 21 in its checks); after run 1, for the error scenario as rewritten and its replay: 15 of 15. The unmodified controls were green in both passes. One mutation survived the second pass — a condition in `lf.error` that the condition before it already implied — and the condition was removed.
3. `python3 probes/live_gate.py --selftest` → `selftest: PASS` (293 evidence mutations rejected; 195 before the feature).
4. Pre-live, no model calls and no real server: the plugin and the injector pass `agy plugin validate --strict` and install in the bwrap scratch profile; the installed hook, run through the interpreter tap, sent a turn-end span at level ERROR with the fixed sentence, `terminationReason`, and `executionNum`, and no error text, no sentinel, and no path on the wire or in the log; the injector's capture file is mode 0600.
5. Rehearsal, no model calls: the gate's own `run_scenario()` for all three scenarios with agy's part played by a script that follows what agy did in run 1. All three `pass` (24, 5, and 17 checks), the replay included.
6. `python3 probes/live_gate.py --preflight --langfuse-config ~/.config/agy-langfuse/config.json` → `{"health": 200, "project": ["dev1"], "projects": 200, "reads": "legacy", "version": "4.72.0"}`, exit 0. Read-only; run before each run that writes, identical each time.
7. Run 1, `python3 probes/live_gate.py --accept-onboarding --human --langfuse-config ~/.config/agy-langfuse/config.json` → exit 1 in 142 s. Healthy 35 of 35, broken 5 of 5, error 21 of 24.

   | Check | Observed |
   |---|---|
   | session.completed | exit 0; replies `alpha-one`, `probe-ok`, `probe-miss` seen |
   | log.shape … tap.stderr (14 checks) | 11 lines; `Stop` lines carry `stop`; nothing leaked; every exit 0; every stdout `{}` |
   | stop.ended | three times `{'reason': 'NO_TOOL_CALL', 'executionNum': 0, 'status': {'status': 'ok'}, 'error': ''}` |
   | lf.outcome | `turn_ends=3 stops=3`; rows visible 3.0 s after the session ended |
   | lf.usage / lf.unavailable | 5 of 5 generations with their record's usage; 3 of 3 replayed warnings |
   | hook.time-bounded | slowest hook 860 ms (limit 10 000 ms) |
   | error.dispatch | **FAIL**: `counts={'SessionStart': 1, 'Stop': 1}` — the plugin's `PostInvocation` never ran |
   | error.stated | **FAIL**: `{'reason': 'TERMINAL_CUSTOM_HOOK', 'executionNum': 0, 'status': {'status': 'ok'}, 'error': ''}`; the injector kept `error: ""` |
   | lf.error | **FAIL**: `errored=0 turn_ends=1 rows=2` |
   | the other 21 checks of the error session | ok, among them `error.session-ended` (exit 0), `lf.outcome`, `lf.metadata-only`, `error.forwarded-none`, `lf.forwarded-none` |

8. The same command, run 2, with the error scenario corrected and the replay added → **exit 0** in 139 s. Healthy 35 of 35, broken 5 of 5, error 27 of 27.

   | Check | Observed |
   |---|---|
   | session.completed | exit 0; replies `alpha-one`, `probe-ok`, `probe-miss` seen |
   | log.shape … tap.stderr (14 checks) | 11 lines; nothing leaked; every exit 0; every stdout `{}` |
   | stop.ended | as in run 1 |
   | hook.time-bounded | slowest hook 843 ms (limit 10 000 ms); broken session 51 ms |
   | send.ok | 14 of 14 `ok`, one attempt each (11 session hooks + 3 replays) |
   | lf.trace | 14 rows, one trace id `a7eecd1a060940c696b730a8f123c97d` |
   | lf.outcome | `turn_ends=3 stops=3` |
   | lf.observations | `AGENT` 1, `GENERATION` 8, `SPAN` 3, `TOOL` 2 — equal to the hook counts |
   | lf.usage / lf.unavailable | 5 of 5 session generations hold their transcript record's counters; 3 of 3 replayed generations are the only WARNING rows |
   | error.session-ended / error.dispatch | exit 0; `counts={'SessionStart': 1, 'Stop': 1}` |
   | error.stated | `{'reason': 'TERMINAL_CUSTOM_HOOK', 'executionNum': 0, 'status': {'status': 'ok'}, 'error': ''}`; the injector kept an empty error |
   | replay.error-stated | the replayed hook: exit 0, `{}`; its line `{'reason': 'ERROR', 'executionNum': 1, 'status': {'status': 'error'}, 'error': '[redacted 69ch]'}` |
   | error.forwarded-none / lf.forwarded-none | two texts searched in the log and in Langfuse, none found |
   | send.ok (error session) | 3 of 3 `ok` (2 session hooks + 1 replay); slowest hook 516 ms |
   | lf.trace / lf.observations (error session) | 3 rows, one trace id `af138d8742054693a79fcf3673bd2cb5`; `AGENT` 1, `SPAN` 2 |
   | lf.outcome / lf.error | `turn_ends=2 stops=2`; `errored=1 turn_ends=2 rows=3` |

   Logged usage per step in run 2: 1 `{input 10351, output 57, cacheRead 0}`; 3 `{2219, 154, 8294}`; 5 `{2298, 21, 8464}`; 7 `{2190, 123, 8713}`; 9 `{2203, 12, 8854}`; model `gemini-4-neon-high` on each.

9. Independent reads (urllib, not the gate's code) of `GET /api/public/traces/{id}`, all HTTP 200:

   | Trace | Origin | Observations | Turn endings |
   |---|---|---|---|
   | `74bc1bf1837b4956bbd8d154ba5be49d` | run 1, healthy | 14 | three `agy-turn-end` at DEFAULT, `NO_TOOL_CALL`, `executionNum 0` |
   | `db07af56376b4728bcf1897f4db5fbcb` | run 1, error | 2 | one `agy-turn-end` at DEFAULT, `TERMINAL_CUSTOM_HOOK`, `executionNum 0` |
   | `a7eecd1a060940c696b730a8f123c97d` | run 2, healthy | 14 | three `agy-turn-end` at DEFAULT, `NO_TOOL_CALL`, `executionNum 0` |
   | `af138d8742054693a79fcf3673bd2cb5` | run 2, error | 3 | one at DEFAULT, `TERMINAL_CUSTOM_HOOK`, `executionNum 0`; one at ERROR, `ERROR`, `executionNum 1`, `statusMessage` equal to the fixed sentence |

   In each: no sentinel word occurs anywhere in the response; `input` and `output` are empty on every observation; `statusMessage` is null on every observation but the replayed error ending; in the healthy traces the failed tool call is the only row at level ERROR and the three replayed generations are the only WARNING rows.

Model calls spent: 16 (8 per live run). The operator approved each run after the previous one was reported.

## Observed on agy 1.5.16 and on Langfuse 4.72.0 during this feature

All items are [Observed] on 2026-11-26; they are also in `docs/research-findings.md`.

- **A turn that a `PostInvocation` hook ends with an injected error reaches `Stop` without an error.** agy shows the message in the TUI, the session stays, `/quit` exits 0, and `Stop` states `terminationReason: "TERMINAL_CUSTOM_HOOK"`, `executionNum: 0`, `fullyIdle: true`, `continuationActive: false`, `error: ""`. The injected text is not repeated to the Stop hooks.
- **The other `PostInvocation` hooks of that event do not run** when the terminating one is dispatched first: the injector (`agy-gate-fault`, sorted before `agy-langfuse`) ended the turn and the plugin's own `PostInvocation` never ran, so that model call's generation was not exported. Seen twice, once per run.
- **The transcript records the injected step** after a `DONE PLANNER_RESPONSE` record as `source SYSTEM_SDK`, `type ERROR_MESSAGE`, `status DONE`, with an `error` field.
- **`Stop.error` stays empty after a turn with a failed tool call** that then ends with `NO_TOOL_CALL`.
- **Langfuse returns what the feature sends**: `terminationReason` as the string; `executionNum` (sent as `"0"` or `"1"`) as a number; `langfuse.observation.level = ERROR` as `level: ERROR`; `langfuse.observation.status_message` as `statusMessage`. `statusMessage` is a key on every observation and null where none was sent.
- **Hook wall time with an export:** 843–860 ms for the slowest hook of a healthy session, 516–546 ms in the error session; 51 ms without one.

## Mistakes found by the live run and by the red proof, and their fixes

1. **The gate expected an error that agy does not state** (run 1). The error scenario required `Stop` to carry `TERMINAL_CUSTOM_HOOK` and a non-empty `error`, and at least one `PostInvocation` from the plugin. agy sent an empty `error`, and no `PostInvocation` reached the plugin. The hook was right: it recorded the ending as agy states it, unflagged. Fix: the scenario now expects exactly that, and the error path is proven live by one replayed `Stop` payload with reason `ERROR`. The second red proof pass covers the rewritten checks.
2. **A dead condition in `lf.error`**: it required a turn-end row at level ERROR after already requiring the set of ERROR rows to equal the turn-end rows at level ERROR. Found by the second red proof pass; removed.
3. **Why the offline proof did not find the first one.** The gate's offline evidence is written by the gate, so it held the documented expectation. Only agy can say what it states to `Stop` for a hook-ended turn. That boundary is the same one feature-005 hit; what still sits on it is agy's behavior, not the gate's driving code, which behaved as designed in both runs.

Found offline, before any live run: three wrong expectations in my own new tests (one extra expected element; two expected lists that assumed a bad execution number drops a valid reason, and the reverse), and two selftest mutations whose named check had moved when the checks became shared functions (`lf.tool` → `lf.outcome`; a missing row is caught by `lf.observations`, not `lf.trace`).

## Deviations from the plan

- Two live runs instead of one: run 1 failed three checks of the error scenario, so run 2 waited for a second approval.
- The error scenario changed between the runs, and a replayed error ending was added.
- The gate grew by 436 lines (1677 → 2113): the injector, the replay, their checks and selftest cases, and the checks the healthy and the error session now share.
- Run 1's kept scratch tree was read for the evidence above and then deleted.

## Footprint in project dev1

| Trace id | Origin | Observations | Intended |
|---|---|---|---|
| `74bc1bf1837b4956bbd8d154ba5be49d` | run 1, healthy | 14 | yes — the same proof as run 2's healthy trace |
| `db07af56376b4728bcf1897f4db5fbcb` | run 1, error | 2 | yes — what agy states for a hook-ended turn; the exit 1 was the gate's own expectation |
| `a7eecd1a060940c696b730a8f123c97d` | run 2, healthy | 14 | yes — the proof with the gate at exit 0 |
| `af138d8742054693a79fcf3673bd2cb5` | run 2, error | 3 | yes — the hook-ended turn's ending and the replayed error ending |

Every observation holds identifiers, fixed names, token counts, a model slug, a step index, a status word, a termination reason, an execution number, and — on one observation — the fixed sentence. The project holds nine `agy-conversation` traces in total; none is unintended.

## Not included and known limitations

- **No ending that agy states as an error has ever been seen.** The reason `ERROR` is documented and agy's changelog names the message of a failed model call, but no way to induce one deterministically inside the sandbox is known (open question 12 in `docs/research-findings.md`). The live proof of the error path is one replayed payload, written by the gate.
- **When another plugin's `PostInvocation` hook terminates the turn first, this plugin's `PostInvocation` of that event does not run**, so that model call's generation is not exported. This matters only to sessions that run such a hook.
- `executionNum` above 0 has never been observed; `MAX_INVOCATIONS`, `MAX_TOKEN_BUDGET_EXCEEDED`, `USER_CANCELED`, and `ERROR` have never been seen in a `Stop` payload.
- A `Stop` span's id is random (ADR-0004); feature-007 decides what a resume needs.
- The gate's error session spends one model call whose generation is never exported.
- `hooklog.ndjson` is append-only and not rotated (unchanged).
