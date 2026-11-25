# feature-003 — One Langfuse trace per conversation (completed 2026-11-25)

## What shipped

- `plugin/hook.py` — explicit configuration and one OpenTelemetry span per hook, exported over OTLP/HTTP JSON to `POST {host}/api/public/otel/v1/traces` (Basic auth, `x-langfuse-ingestion-version: 4`, explicit `User-Agent`, system CA check, no proxy variables).
  - Config: a complete `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` / `LANGFUSE_BASE_URL` triple, else `~/.config/agy-langfuse/config.json` (mode 0600; `host`, `publicKey`, `secretKey`). No default endpoint. An unconfigured hook opens no connection and logs `unconfigured`.
  - Trace id = `conversationId` as UUID hex; `langfuse.session.id = conversationId` and `langfuse.trace.name` on every span.
  - `SessionStart` → root span `agy-conversation` (type `agent`). `PostInvocation` → `agy-model-call` (`generation`, model from `modelName`). `PostToolUse` → span named after the tool (`tool`). `Stop` → `agy-turn-end` (`span`).
  - Span ids are re-derived from what the payload fixes for the unit; `Stop` has no such field, so its id is random. Each span is built once and sent at most twice with identical bytes: 4 s per attempt, no retry after a 2xx, a 4xx, or a certificate failure.
  - The log line gains `send`: `status` (a fixed word), `attempts`, `ms`.
- `tests/test_hook.py` (26) and `tests/test_gate.py` (12).
- `probes/live_gate.py` — `--langfuse-config` (read-only mount of a 0600 file), `--preflight`, backend rows checked by trace id, hook wall time in the tap, the broken scenario's fault moved before any work with an effect.
- `docs/decisions/0004-otlp-ingestion-export-once.md`; ADR-0002 marked superseded.

## Contract readings (approved with the plan)

- "Trace id == conversationId": the conversationId as UUID hex (32 characters, dashes removed), because an OTLP trace id is 16 bytes.
- "Turn observations share its sessionId": every observation the backend holds for the trace carries the conversation's session id.
- "Scratch instance or approved canary": a scratch Langfuse instance cannot run on this machine (docker socket is `root:docker`, `sudo` needs a password, `docker compose` is not installed). The operator approved a canary in the existing project **dev1** and chose to copy `~/.config/opencode-langfuse/config.json` to `~/.config/agy-langfuse/config.json`.

## Verification (commands and observed results)

0. `python3 probes/live_gate.py --preflight --langfuse-config ~/.config/agy-langfuse/config.json` → `{"health": 200, "project": ["dev1"], "projects": 200, "reads": "legacy", "version": "4.72.0"}`, exit 0. Read-only.
1. `python3 -m unittest discover -s tests` → `Ran 38 tests … OK`.
2. Red proof (throwaway script, scratch copies, each suite run with a scratch `HOME`) → `red-proof: PASS (43/43 detected)`: 32 mutations in `plugin/hook.py`, 11 in `probes/live_gate.py`; unmodified control `OK`.
3. `python3 probes/live_gate.py --selftest` → `selftest: PASS` (67 evidence mutations rejected; 5 onboarding-walk replays).
4. Pre-live, no model calls and no real server: the exported OTLP/JSON matches OpenTelemetry's `examples/trace.json` key by key at every level; the installed hook inside the real bwrap sandbox with a mounted 0600 config exported one span to a local stub (`send: ok`, 1 attempt).
5. `python3 probes/live_gate.py --accept-onboarding --human --langfuse-config ~/.config/agy-langfuse/config.json`, run 1 → exit 1 in 94 s. Healthy: 20 of 24. All 7 hooks exited 0 with stdout `{}` and logged `send: ok` on the first attempt, but the four row checks failed: `langfuse: status=404 rows=0`. Broken: 5 of 5.
6. The same command, run 2 → exit 0 in 85 s.

   Healthy session (two turns; turn 2 is one `read_file`): 24 of 24.

   | Check | Observed |
   |---|---|
   | session.completed | exit 0; replies `alpha-one` and `probe-ok` seen |
   | log.shape / timestamp / event-name / conversation / allow-list / metadata-only | 7 lines, keys `hook`, `ts`, `payload`, `send`; nothing leaked |
   | dispatch.session-start / turn-1 / turn-2 / all-four | turn 1 delta `{SessionStart: 1, PostInvocation: 1, Stop: 1}`; turn 2 delta `{PostInvocation: 2, Stop: 1, PostToolUse: 1}` |
   | tap.count / exit-zero / stdout / stderr | 7 hook runs = 7 log lines; every exit 0; every stdout `{}`; stderr empty |
   | hook.time-bounded | slowest hook 532 ms (limit 10 000 ms) |
   | send.ok | 7 of 7 `ok`, one attempt each |
   | lf.trace | 7 rows, one trace id `8eec47efb4e5417588829ca9235335e9` |
   | lf.root | one root `agy-conversation`; all six children name it as parent |
   | lf.session | one session id, equal to the conversationId |
   | lf.observations | `AGENT` 1, `GENERATION` 3, `TOOL` 1, `SPAN` 2 — equal to the hook counts |
   | lf.model / lf.metadata-only | `gemini-4-neon-high` on the generations; nothing leaked |

   Rows became visible 0.7 s after the session ended (read path: legacy).

   Broken session (fault injected after stdin is read, before the log line and the export): 5 of 5 — reply `probe-ok`, exit 0; all four events dispatched (5 hook runs); 0 log lines; every exit 0; stderr empty; slowest hook **45 ms**.

7. Independent read with curl (not the gate's code): `GET /api/public/traces/8eec47efb4e5417588829ca9235335e9` → 200. Trace `name` `agy-conversation`, `sessionId` `8eec47ef-b4e5-4175-8882-9ca9235335e9`, 7 observations: `AGENT agy-conversation` (no parent), 3 × `GENERATION agy-model-call`, `TOOL read_file`, 2 × `SPAN agy-turn-end`, all with the root as parent. `input`, `output`, and `statusMessage` are null on every observation. None of the probe's sentinel words or paths occurs anywhere in the trace.

Model calls spent: 10 (5 per live run).

## Observed on Langfuse 4.72.0 and on agy 1.5.16 during this feature

All items are [Observed] on 2026-11-25.

- The server is **not** in a v4 write mode. `GET /api/public/v2/observations` answers 404 with "The observations v2 API is only available in a Langfuse v4 write mode". The legacy reads `GET /api/public/traces/{id}` and `GET /api/public/traces` answer 200.
- OTLP/HTTP JSON export is accepted there: 2xx, no rejected spans, first attempt, 19 of 19 exports across the two runs.
- The legacy trace read returns: trace `name` = `langfuse.trace.name`, trace `sessionId` = `langfuse.session.id`, observations typed `AGENT` / `GENERATION` / `TOOL` / `SPAN` with `parentObservationId`, and the raw `langfuse.*` attributes also kept in `metadata.attributes`.
- Rows exported with `x-langfuse-ingestion-version: 4` were visible 0.7 s after the session ended.
- Cost of one export as measured by the hook: 449–472 ms (`send.ms`, run 1). Hook wall time: 500–532 ms with an export, 45 ms without. A turn therefore gains about 0.5 s per hook while Langfuse is configured.
- An explicit `User-Agent` was needed nothing special for: the ingress accepted `agy-langfuse` on every request.

## Deviations from the plan

- Target: canary in project dev1 instead of a scratch instance (see contract readings).
- Read path: the gate reads Observations API v2 where the server has it and falls back to the legacy trace read on 404. The plan named only v2.
- The broken scenario's fault point moved. See below.
- The log's `send.status` says `ok` instead of `200`, and `unreachable` instead of `refused` (it also covers name-resolution failures). A certificate failure is not retried, like a 4xx.
- Name resolution runs under the same deadline as the connection, so a hanging resolver cannot exceed the hook's time budget.

## Mistakes found by the live runs, and their fixes

1. **The broken session exported.** The gate injected its fault at the top of `project()`, which in feature-003 runs *after* the export. Run 1's broken session therefore sent 5 observations to dev1, although the plan said it sends nothing. Fix: the fault is injected after stdin is read and before the log line and the export. Run 2's broken hooks took 45 ms and left nothing behind. A test (`test_broken_copy_fails_before_it_logs_or_exports`) and a red-proof mutation now guard the position.
2. **A test fixture reached the real server.** The red proof runs mutated copies of the hook. One mutation removes the "environment wins" branch, and one test ran the hook in-process with a cleared environment that had no `HOME`. Python then resolved `~` through the passwd database, found the operator's real config, and sent one fixture `Stop` to dev1 (trace `11111111222243338444555555555555`). Fix: no test executes the hook's config loading in-process anymore; the one test that needed a shorter time budget uses a scratch copy run as a subprocess. Every test environment sets `HOME` and `XDG_CONFIG_HOME` inside its own temp directory. The red proof runs each suite with a scratch `HOME`. After the fix the red proof ran again and the project still held four traces.

## Footprint in project dev1

| Trace id | Origin | Observations | Intended |
|---|---|---|---|
| `8eec47efb4e5417588829ca9235335e9` | run 2, healthy session | 7 | yes — the proof |
| `ae29a541204e463f82e6a523b606d82c` | run 1, healthy session | 7 | proof of the same thing |
| `195c65d39b2745d5b168e834b7ba4792` | run 1, broken session (mistake 1) | 5 | no — deleted 2026-11-25 |
| `11111111222243338444555555555555` | red proof, fixture id (mistake 2) | 1 | no — deleted 2026-11-25 |

Every observation holds identifiers and fixed names only. On 2026-11-25 the operator approved deleting the two unintended traces. Each was read first and matched this table. Then `DELETE /api/public/traces` with `{"traceIds": ["195c65d39b2745d5b168e834b7ba4792", "11111111222243338444555555555555"]}` answered 200 `{"message":"Traces deleted successfully"}`. Read back: both ids answer 404, the two healthy traces answer 200, and `GET /api/public/traces?name=agy-conversation` lists 2 traces.

## Not included and known limitations

- No token usage, tool status, or turn outcome (features 004–006). Generations carry no usage yet.
- A resume that fires no `SessionStart` produces spans without a root (feature-007 decides).
- Each hook adds about 0.5 s while Langfuse is configured. An unreachable-but-silent endpoint costs up to 8 s per hook.
- The legacy trace read is deprecated in Langfuse's documentation. The gate switches to Observations API v2 by itself once the server runs a v4 write mode.
- The gate is pinned to agy 1.5.16 and to the Langfuse shapes observed on 4.72.0.
