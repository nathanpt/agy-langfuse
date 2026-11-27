# feature-007 — Resume/replay produces no duplicate observations (completed 2026-11-26)

## What shipped

- `probes/live_gate.py` — a fourth scenario, `resume`: two agy launches on one scratch profile. The first opens a conversation with one `read_file` turn; the second resumes it with `--conversation <id>` and runs another `read_file` turn, so every kind of unit is exported from a resumed session.
  - `resume.dispatch-first`, `resume.dispatch-resumed`: the first launch opened the conversation once; the second added only its own turn — one tool call, two model calls, one ending — and fired nothing at load.
  - `resume.same-conversation`, `resume.continues-steps`: one conversation id across both launches, and step indices that continue past every step the first launch reached.
  - `resume.each-unit-once`: no unit — the root, a model call, a tool call — is logged twice. A `Stop` is a unit of its own.
  - With Langfuse the trace is read after each launch: `lf.resume.unchanged` — every row of the first read is still there, unchanged in every shown field; `lf.resume.new-units` — the rows added are exactly the resumed turn's, typed and keyed as the hook keys them; `lf.resume.generations` — every model call of both launches has one generation with its record's usage.
  - `lf.rootless`: three untrusted records are replayed into a conversation of the gate's own that never had a `SessionStart`; they must come back as three warning generations in a trace of their own, with the session id and the trace name.
  - `run_session()` holds one launch (the `Stop` count starts where the launch began); `scenario_report()` builds every scenario's result; `call_record()` gives the gate the reader's rule. `--scenario` takes `resume`; the report and `--human` gain `resumed` and `rootless`.
- `plugin/hook.py` — the transcript reader's one exception, found by the first live run: when the record under an invocation's `initialNumSteps` is the `SYSTEM_MESSAGE` agy puts under the first invocation of a resumed conversation, the call's record is the one at the next index. Any other inserted step, a late record, or a failed call still leaves the usage unknown.
- `tests/test_hook.py` (42 tests) and `tests/test_gate.py` (21 tests).
- `docs/references/probe-artifacts/sanitized-sample-resume.jsonl` — the transcript of the first live run, sanitized.
- ADR-0001 amended (the exception above). ADR-0004: a resume needs no root of its own, and `Stop`'s id stays random. `ARCHITECTURE.md` and `docs/research-findings.md` updated.

The feature's two steps, and what proves each:

| Step in `docs/feature-list.json` | Evidence |
|---|---|
| Run a scratch session, resume it with `--conversation <id>`, run another turn | Two live runs of the `resume` scenario: both launches exit 0, 5 hooks then 4, one conversation id |
| The resumed turn joins the same trace, and observation counts increase only by the new units | Live run 2: 9 rows in one trace id under one root; `lf.resume.unchanged` 5 of 5; `lf.resume.new-units` 4 added of 4 expected; 12 exports accepted on the first attempt; an independent read of the trace |

## Contract readings (presented with the plan, 2026-11-26)

1. **"Resume"** is two agy launches on one scratch profile: a new conversation, `/quit`, then `agy --conversation <id>`. `-c`/`--continue` and the in-TUI `/resume <id>` switch are not exercised.
2. **"Replay"** is agy dispatching a hook again for a unit it already dispatched. The gate's own replays (payloads it writes itself) stay the offline stand-in.
3. **A unit** is the root (`SessionStart`), a model call (`conversationId` + `initialNumSteps`), a tool call (`conversationId` + `toolCall.id`), or one execution's ending (`Stop`).
4. **Decision A — a resume needs no root of its own.** The root is what `SessionStart` exports, once per conversation. A conversation that began untraced still gets a trace by trace id, session id, and trace name; Langfuse shows its observations under a parent that was never exported.
5. **Decision B — `Stop`'s id stays random.** `executionNum` is 0 at every ending observed, so a key derived from the payload would merge distinct endings.
6. **Decision C — the reader follows one inserted system step.** Added after live run 1. The alternative was to accept the gap and relax the gate; not taken, because the usage is knowable and the rule stays fail-safe.

The three decisions were presented for approval with the plan and with each live run; the operator deferred twice, then approved all three on 2026-11-26, after the second run.

## Verification (commands and observed results)

0. Baseline before editing: tree clean at `16b8ed6`; `agy --version` → `1.5.16`; `python3 -m unittest discover -s tests` → `Ran 61 tests … OK`; `python3 probes/live_gate.py --selftest` → `selftest: PASS` (293 evidence mutations rejected).
1. `python3 -m unittest discover -s tests` → `Ran 63 tests … OK` (42 hook, 21 gate).
2. Red proof (throwaway script, scratch copies, every run with a scratch HOME) → `red-proof: PASS (hook 11/11, gate clauses 46/46, helpers 30/30)`; both unmodified controls green. The detector is the named gate test for eight hook mutations, the hook's own reader test for three, the gate's own evidence mutations for the checks and the helpers.
3. `python3 probes/live_gate.py --selftest` → `selftest: PASS` (432 evidence mutations rejected; 139 for the resume scenario).
4. Pre-live, no model calls and no real server: the plugin passes `agy plugin validate --strict`, installs, and lists in a scratch sandbox. A rehearsal of all four scenarios through the gate's own `run_scenario()`, with agy's part played by a stand-in that follows the recorded live runs and Langfuse's by a local stub → PASS in 79 s: resume 22 of 22 without Langfuse and 32 of 32 with it, healthy 35 of 35, broken 5 of 5, error 25 of 25.
5. `python3 probes/live_gate.py --preflight --langfuse-config ~/.config/agy-langfuse/config.json` → `{"health": 200, "project": ["dev1"], "projects": 200, "reads": "legacy", "version": "4.72.0"}`, exit 0. Read-only; run before each run that writes, identical each time.
6. Live run 1, `python3 probes/live_gate.py --accept-onboarding --human --scenario resume` → exit 1 in 56 s, 4 model calls, nothing sent. 21 of 22 checks.

   | Check | Observed |
   |---|---|
   | session.completed | exits `[0, 0]`; both replies seen |
   | resume.dispatch-first | `{'SessionStart': 1, 'PostToolUse': 1, 'PostInvocation': 2, 'Stop': 1}` |
   | resume.dispatch-resumed | `{'PostToolUse': 1, 'PostInvocation': 2, 'Stop': 1}`, `at_load={}` |
   | resume.same-conversation | one id across 5 + 4 hooks |
   | resume.continues-steps | first launch `[1, 3, 2]`; resumed turn `[5, 8, 7]` |
   | resume.each-unit-once | 9 units, none repeated |
   | stop.ended, log.*, tap.*, usage.unavailable, send.unconfigured | ok; slowest hook 51 ms |
   | usage.matched | **FAIL**: `invocations=4 matched=3` — the call that starts at step 5 logged `{'reason': 'drifted', 'status': 'unavailable'}` |

   The kept scratch tree showed why: step 5 of the transcript is `source SYSTEM`, `type SYSTEM_MESSAGE`, and the call's `DONE PLANNER_RESPONSE` record is step 6. The hook read step 5 and logged the usage unknown — never a wrong number, but a gap on every resume. The tree was read for this evidence and deleted; its transcript is the sanitized sample.

7. The reader was amended and proven offline again: steps 1–4 above are the numbers after the change.
8. Live run 2, `python3 probes/live_gate.py --accept-onboarding --human --langfuse-config ~/.config/agy-langfuse/config.json --scenario resume`, after a fresh preflight → **exit 0** in 63 s. 32 of 32 checks.

   | Check | Observed |
   |---|---|
   | session.completed | exits `[0, 0]`; both replies seen |
   | resume.dispatch-first / resume.dispatch-resumed | as in run 1; `at_load={}` |
   | resume.same-conversation | 5 + 4 hooks, one id |
   | resume.continues-steps | `[1, 3, 2]` then `[5, 8, 7]` — the same step layout as run 1 |
   | resume.each-unit-once | 9 units, none repeated |
   | usage.matched | `invocations=4 matched=4` |
   | send.ok | 12 of 12 `ok`, one attempt each (9 session hooks + 3 replays) |
   | hook.time-bounded | slowest hook 530 ms (limit 10 000 ms) |
   | lf.trace | 9 rows, one trace id `eaa28c7c7d94452aa92cfae01d6a2557`; rows visible 0.7 s after the session ended |
   | lf.root | one root `agy-conversation`; every other row under it |
   | lf.observations | `AGENT` 1, `GENERATION` 4, `TOOL` 2, `SPAN` 2 — equal to the hook counts |
   | lf.resume.unchanged | `earlier=5 unchanged=5 changed=[]` |
   | lf.resume.new-units | `rows=9 earlier=5 added=4 expected=4`; added types `SPAN` 1, `GENERATION` 2, `TOOL` 1 |
   | lf.resume.generations | 4 of 4 generations hold their record's counters |
   | lf.rootless | 3 rows, legacy read, one session id, `parents={'never-exported-root': 3}` |

   Logged usage per step in run 2: 1 `{input 10365, output 153, cacheRead 0}`; 3 `{2305, 24, 8308}`; 5 — read from the record at 6 — `{2325, 147, 8564}`; 8 `{2291, 12, 8840}`; model `gemini-4-neon-high` on each.

9. Independent reads (urllib, not the gate's code) of `GET /api/public/traces/{id}`, both HTTP 200:

   | Trace | Rows | What they hold |
   |---|---|---|
   | `eaa28c7c7d94452aa92cfae01d6a2557` — the resumed conversation | 9 | one `AGENT` root; four `GENERATION` at DEFAULT with their counters and `total`; two `TOOL` `read_file` with `toolStatus ok` at steps 2 and 7; two `SPAN` `agy-turn-end` with `NO_TOOL_CALL`, `executionNum 0`; every row under the root |
   | `f6486212651343498c558b9d40837c6d` — a conversation that never had a root | 3 | three `GENERATION` at WARNING, no usage, `captureStatus unavailable`, each naming a parent that is not in the trace |

   In both: the trace is named `agy-conversation` and carries its conversation id as the session id; no sentinel word occurs anywhere in the response; `input` and `output` are empty on every observation; one trace id.

Model calls spent: 8 (4 per live run). The operator approved each run through a form after the plan and the previous result were shown.

## Observed on agy 1.5.16 and on Langfuse 4.72.0 during this feature

All items are [Observed] on 2026-11-26; they are also in `docs/research-findings.md`.

- **A TUI conversation resumed with `--conversation <id>` fires no hook before its first prompt and no `SessionStart`.** The resumed turn dispatched only its own units, under the same `conversationId`, with step indices that continue; no earlier unit was dispatched again; agy's first-run screens were not shown on the second launch of one profile.
- **The first invocation of a resumed conversation gets a `SYSTEM_MESSAGE` under its own `initialNumSteps`, and its model record lands one step later.** Seen directly in run 1's transcript; run 2 had the same step layout (`5, 8, 7`). The `-p` resume of 2026-11-24 had no such step.
- **Langfuse keeps a trace whole across launches.** The five rows read after the first launch were still there, unchanged, after the second; the four rows added were the resumed turn's.
- **Langfuse keeps a span's parent as it was sent, root or not.** The three replayed generations of a conversation that never had a root came back under a parent that is not in their trace; the trace itself exists with its name and session id.
- Hook wall time: slowest 530 ms with an export, 51 ms without one.

## Mistakes found by the live run and by the offline proofs, and their fixes

1. **The reader lost the usage of a resumed conversation's first model call** (live run 1). The rule "the record whose `step_index` is `initialNumSteps`" did not hold once agy inserted a system step there. Fix: one exception, for that system message only (decision C); ADR-0001 is amended and the gate's own truth follows the same rule.
2. **Why the offline proof did not catch it.** The gate's evidence is written by the gate, and every fixture modeled a resumed turn without the system step. Only agy could show the insertion — the same boundary features 005 and 006 hit.
3. **Five clauses in the new checks that no evidence could make the only failing one.** Found by the red proof before any live run; removed, and 20 evidence mutations added so that every clause left is load-bearing.
4. **`call_record()` compared the inserted step's status too.** The selftest rejected its own good evidence; fixed before the next live run.
5. Found offline, in the proofs themselves: the first per-field sweep wrote metadata keys at the top of a row, where nothing reads them; the first reader mutants were pointed at a test that cannot see them; the rehearsal's stand-in kept the composer open after the trust screen, and its stub read each request body twice.

## Deviations from the plan

- Two live runs of the resume scenario alone (4 model calls each), not the full gate. The plan first proposed two full runs of 12.
- The hook changed. The plan said no hook change.
- The resumed turn calls the tool, so every kind of unit is exported from a resumed session: 4 model calls per run, not 3.
- No full run of all four scenarios was made after `run_session()` took over the three older scenarios. Their checks are unchanged and the rehearsal drove them through it, but their last live proof is feature-006's run 2.

## Footprint in project dev1

| Trace id | Origin | Observations | Intended |
|---|---|---|---|
| `eaa28c7c7d94452aa92cfae01d6a2557` | live run 2, the resumed conversation | 9 | yes — the feature's proof |
| `f6486212651343498c558b9d40837c6d` | live run 2, a conversation that never had a root | 3 | yes — what Langfuse holds for a conversation that began untraced |

Every observation holds identifiers, fixed names, token counts, a model slug, a step index, a status word, a termination reason, and an execution number. The project holds eleven `agy-conversation` traces in total; none is unintended. Live run 1 sent nothing.

## Not included and known limitations

- **`-c`/`--continue` and the in-TUI `/resume <id>` switch were not run.** Whether they fire `SessionStart` or replay a hook is unknown.
- **The resume evidence is two runs of one conversation shape**, each opened with a tool turn and resumed with another.
- **A conversation that began untraced shows its observations without a parent in Langfuse** (decision A). The plugin does not re-send a root and keeps no state.
- **The older three scenarios were not driven live through the refactored `run_session()`.** The next full gate run does that.
- `hooklog.ndjson` is append-only and not rotated (unchanged).
