# feature-004 — One generation per model call, usage from the transcript record (completed 2026-11-25)

## What shipped

- `plugin/hook.py` — on `PostInvocation`, an isolated reader takes the **last 4 MiB** of the file at `transcriptPath` and the **newest complete record** whose `step_index` equals `initialNumSteps`. It is trusted only as `source = MODEL`, `type = PLANNER_RESPONSE`, `status = DONE`, with `input_tokens`, `output_tokens`, and `cache_read_tokens` as non-negative integers below 2^53. That record gives the generation its usage and its model (the payload's `modelName` is the fallback).
  - Trusted: the span carries `langfuse.observation.usage_details`, a JSON-string attribute `{"input":…,"output":…,"cacheRead":…}`.
  - Anything else — file absent or unreadable, record late, line cut or corrupt, a field of another type — is unknown. The generation is still exported with `langfuse.observation.level = WARNING` and `langfuse.observation.metadata.captureStatus = unavailable`, and **no usage attribute at all**. Nothing is estimated, carried over, or set to zero.
  - The `PostInvocation` log line gains `usage`: `{status: ok, input, output, cacheRead, model}`, or `{status: unavailable, reason}` with one fixed word — `unreadable`, `no-record`, `drifted`, `no-key`, `failed`.
  - A reader that raises still leaves a warning generation and a log line; it never blocks, alters, or disturbs the session.
- `tests/test_hook.py` (36 tests) and `tests/test_gate.py` (15 tests).
- `probes/live_gate.py` — reads the session transcript as ground truth, checks the log against it and the Langfuse rows against both, recomputes each generation id on its own, and replays three untrusted records through the installed hook.
- No new decision: ADR-0001 decided the trigger, the match rule, and "unknown, never zero". Its Confirmation section now cites this feature's evidence.

## Contract readings (presented with the plan, 2026-11-25)

1. **"generation id = hash(conversationId + step_index)"** is the span id already exported since feature-003: `sha256("agy-langfuse:generation:<conversationId>:<initialNumSteps>")[:16]`. The hook is unchanged here; the gate now derives the same id without the hook's code and matches it one-to-one against the generation rows.
2. **`usageDetails` travels as `langfuse.observation.usage_details`, a JSON-string attribute**, without `total`. Langfuse's parser at v4.72.0 (`OtelIngestionProcessor.parseJsonObjectAttribute`) accepts only a string in that attribute and logs any other type as a bad attribute.
3. **"captureStatus unavailable (WARNING level)"** = `langfuse.observation.level = "WARNING"` plus `langfuse.observation.metadata.captureStatus = "unavailable"`, which Langfuse maps to a first-level metadata key.
4. **Tail bound 4 MiB.** Measured before the choice: 1.2 ms when the record is the last line, 8.9 ms for a full scan of a 4 MiB tail. A record that does not fit is unknown.
5. **The log's `usage` key exists only on `PostInvocation` lines.** Token counts and a model slug are metadata, not content (hard constraint 1).
6. **"Corrupt / absent transcript record"** is proven live without model calls: after the healthy session the gate runs the installed hook three times in the same sandbox — an absent file, a truncated record, a record without `cache_read_tokens` — and the three generations join the same trace under step indices 1,000,001–1,000,003.
7. **Sandbox change:** the session's profile directory is a scratch bind mount instead of tmpfs, so the gate can read the transcript after `agy` exits. It is deleted with the scratch tree. The live `agy` profile is still never touched.

The operator approved both live runs (unconfigured first, then the one that writes to dev1) on 2026-11-25, after the preflight output had been shown.

## Verification (commands and observed results)

0. Baseline before editing: tree clean at `15626fa`; `agy --version` → `1.5.16`; `python3 -m unittest discover -s tests` → `Ran 38 tests … OK`; `python3 probes/live_gate.py --selftest` → `selftest: PASS`.
1. `python3 -m unittest discover -s tests` → `Ran 51 tests in 6.720s — OK` (36 hook, 15 gate).
2. Red proof (throwaway script, scratch copies, every run with a scratch `HOME`) → `red-proof: PASS (61/61 detected)`: 32 behavior-removal mutations in `plugin/hook.py`, 29 in `probes/live_gate.py`; both unmodified controls green. The detectors are the named tests for the hook and the gate's own `--selftest` for the checks.
3. `python3 probes/live_gate.py --selftest` → `selftest: PASS` (136 evidence mutations rejected; 5 onboarding-walk replays).
4. Pre-live, no model calls and no real server:
   - The exported OTLP/JSON matches the key set of OpenTelemetry's `examples/trace.json` at every level; each attribute is one `KeyValue` with one `AnyValue` member.
   - The installed hook inside the real bwrap sandbox, against a local stub: `agy plugin validate --strict` and the install passed in the scratch profile; two trusted calls exported their record's counters under ids `generation_id(cid, step)`; the three replays exported as WARNING with no usage; `usage_checks` 3 of 3; no path and no transcript text on the wire or in the logs.
5. `python3 probes/live_gate.py --preflight --langfuse-config ~/.config/agy-langfuse/config.json` → `{"health": 200, "project": ["dev1"], "projects": 200, "reads": "legacy", "version": "4.72.0"}`, exit 0. Read-only.
6. `python3 probes/live_gate.py --accept-onboarding --human` → exit 0 in 82.55 s. Healthy 20 of 20, broken 5 of 5. Nothing was sent anywhere (`send.unconfigured`: 10 hooks, all `unconfigured`).

   | Check | Observed |
   |---|---|
   | transcript.records | 3 model-call records in the sandboxed session's transcript |
   | usage.matched | invocations 3, matched 3, steps `[1, 3, 5]` |
   | logged usage | step 1 `{input 10362, output 42, cacheRead 0}`; step 3 `{2204, 153, 8305}`; step 5 `{2297, 21, 8460}`; model `gemini-4-neon-high` on each |
   | usage.unavailable | 3 replays: `unreadable`, `no-record`, `drifted`; every hook exit 0, stdout `{}`, stderr empty |
   | hook.time-bounded | slowest hook 51 ms (limit 10 000 ms); broken session 53 ms |

7. `python3 probes/live_gate.py --accept-onboarding --human --langfuse-config ~/.config/agy-langfuse/config.json` → exit 0 in 91.63 s, first attempt.

   Healthy session (two turns; turn 2 is one `read_file`): 29 of 29.

   | Check | Observed |
   |---|---|
   | session.completed | exit 0; replies `alpha-one` and `probe-ok` seen |
   | log.shape … tap.stderr (14 checks) | 7 lines; `PostInvocation` lines carry `usage`; nothing leaked; every exit 0; every stdout `{}` |
   | hook.time-bounded | slowest hook 896 ms (limit 10 000 ms) |
   | send.ok | 10 of 10 `ok`, one attempt each (7 session hooks + 3 replays) |
   | lf.trace | 10 rows, one trace id `dc9315696e8a437c8ae7422b5ba655ce` |
   | lf.root / lf.session | one root `agy-conversation`; all nine children name it as parent; one session id equal to the conversationId |
   | lf.observations | `AGENT` 1, `GENERATION` 6, `TOOL` 1, `SPAN` 2 — equal to the hook counts |
   | lf.generation-id | 6 generation rows, each equal to the id the gate derived from `conversationId` + step |
   | lf.usage | 3 of 3 session generations hold their transcript record's `input`, `output`, `cacheRead`, and model |
   | lf.unavailable | 3 of 3 replayed generations are the only WARNING rows; `usageDetails` empty; `captureStatus` `unavailable` |
   | lf.metadata-only | no sentinel word in the rows; `input`, `output`, `statusMessage` empty |

   Rows became visible 3.0 s after the session ended (read path: legacy).

   Broken session: 5 of 5 — reply `probe-ok`, exit 0; all four events dispatched; 0 log lines; every exit 0; stderr empty; slowest hook 46 ms.

8. Independent read with curl (not the gate's code): `GET /api/public/traces/dc9315696e8a437c8ae7422b5ba655ce` → 200. Trace `name` `agy-conversation`, `sessionId` `dc931569-6e8a-437c-8ae7-422b5ba655ce`, 10 observations, all with the root `795231d6f33f6e8e` as parent except the root.

   | Generation | Step | Level | `usageDetails` as Langfuse holds it |
   |---|---|---|---|
   | `86ff9d5516445597` | 1 | DEFAULT | `{input 10337, output 58, cacheRead 0, total 10395}` |
   | `4f628d550d3f7679` | 3 | DEFAULT | `{input 2220, output 121, cacheRead 8280, total 10621}` |
   | `70689e6988c243a6` | 5 | DEFAULT | `{input 2265, output 31, cacheRead 8451, total 10747}` |
   | `12f2149742fb6aca` | 1,000,001 | WARNING | `{}` — `metadata.captureStatus` `unavailable` |
   | `f947e7acfde34419` | 1,000,002 | WARNING | `{}` — `metadata.captureStatus` `unavailable` |
   | `f9400a7b5d21f453` | 1,000,003 | WARNING | `{}` — `metadata.captureStatus` `unavailable` |

   None of the probe's sentinel words, and no sandbox path or transcript file name, occurs anywhere in the response. The three counters of every session generation equal the transcript record of its step (checked by the gate; re-read here by id).

Model calls spent: 10 (5 per live run).

## Observed on Langfuse 4.72.0 and on agy 1.5.16 during this feature

All items are [Observed] on 2026-11-25.

- **Langfuse stores what the JSON string holds and adds `total`.** `usageDetails` comes back as `{input, output, cacheRead, total}` with `total = input + output + cacheRead`. The legacy `usage` of the same row is `{unit: TOKENS, input, output, total}`; `promptTokens` = `input`, `completionTokens` = `output`, `totalTokens` = the sum of all three. `calculatedTotalUsage` is `null` on every row of this server, with or without usage.
- **The legacy read fills zeros where there is no usage.** An observation without usage returns `usage {input 0, output 0, total 0}` and `*Tokens 0`. "Never zeros" can therefore only be judged on `usageDetails`, which is `{}` there. The gate does exactly that.
- **`langfuse.observation.level = "WARNING"` arrives as `level: "WARNING"`.** `langfuse.observation.metadata.captureStatus` arrives as a first-level `metadata.captureStatus` and is not repeated under `metadata.attributes`; the raw span attributes are kept under `metadata.attributes`, `langfuse.observation.usage_details` among them.
- **Per model call, in the gate's sessions:** the first call of a new conversation had `cache_read_tokens 0`; the two later calls had 8,280–8,460 across the two sessions. `input` excludes the cache-read tokens, as in the research probes.
- **The record is there and complete when the hook runs:** 3 of 3 `PostInvocation` hooks in each of two sessions matched the `DONE PLANNER_RESPONSE` record of their own `initialNumSteps`, with no retry and no wait.
- **Cost of the read:** an unconfigured hook took 51 ms against 45 ms before this feature. Hooks that export started 481–565 ms after the hook before them when nothing else ran in between (replays 481 and 493 ms; tool → generation 565 ms; generation → turn-end 553 ms). One hook of the session measured 896 ms by the tap; which one was not recorded.

## Deviations from the plan

- `lf.model` now covers the replayed generations only. A session generation's model is the transcript record's, which may differ from the hook payload's `modelName`; `lf.usage` compares it with the record. The first version compared every generation with the logged `modelName` and failed on exactly that case in a test.
- The reader does not trim an unterminated last line itself; it reads complete lines only. The red proof showed the trim had no observable effect, so it is gone.
- The gate's per-generation level test is gone for the same reason: the set of WARNING rows must equal the replayed set, which already implies it.

## Mistakes found offline, and their fixes

1. **A test wrote a log into the repository.** The first version of the replay ran the hooks without a working directory, so a test left a `hooklog.ndjson` in the repository root. It was deleted before anything was committed. The replay now runs its hooks in their own directory, and `test_gate.py` fails if a run leaves a log behind.
2. **Two checks could not see what they claimed.** The red proof's first run reported them as survivors (see Deviations). Both were redundant rather than wrong; the behavior is now carried by one place each and is still covered.
3. **A test case passed `"None"` as a path.** The "no transcript path" case built the string `"None"` instead of omitting the key, so it proved only that a missing file is `unreadable`. It now omits the key.

## Footprint in project dev1

| Trace id | Origin | Observations | Intended |
|---|---|---|---|
| `dc9315696e8a437c8ae7422b5ba655ce` | live run 2, healthy session | 10 | yes — the proof |

The first live run sent nothing: its hooks were unconfigured. Every observation of the proof trace holds identifiers, fixed names, token counts, and a model slug; three of its generations are the deliberate warnings of the replays.

## Not included and known limitations

- No tool status and no turn outcome (features 005 and 006). No cost: these turns are subscription-billed and carry no `costDetails`.
- A generation's start and end are still the hook's own time. The record's `created_at` has one-second resolution and was not used.
- A record longer than 4 MiB is unknown. So is any model call that leaves no transcript record: subagent, swarm, and background calls are still untested.
- The Observations API v2 read path with usage is unverified: this server is not in a v4 write mode and answers 404. The gate now requests the `usage` field group and reads `usageDetails`, the key both schemas name.
- Thinking and cache-write tokens do not exist in the transcript; they stay unknown rather than zero.
- The replays join the proof trace by design. A real conversation that reached step 1,000,001 would collide with them.
- `hooklog.ndjson` is append-only and not rotated (unchanged).
