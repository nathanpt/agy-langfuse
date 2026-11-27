# feature-010 — Live canary verified through the Langfuse backend by trace ID (completed 2026-11-27)

## What shipped

- `plugin/hook.py`: **unchanged**. An export carries no cost attribute because every attribute key is held to the closed allow-list `SAFE_ATTRIBUTES` in `tests/test_hook.py`, and that list admits none.
- `probes/live_gate.py`: three checks on every trace the gate reads — the healthy session's, the error session's, and the resumed conversation's:
  - `lf.one-trace`: a read of the conversation's session holds exactly the one trace. `read_session` tries Sessions API v2 and, where that answers 404, the legacy session read; both list a session's traces under `traces`.
  - `lf.cost-state`: no row carries `costDetails` and none names `metadata.pricingSource`. Langfuse's own `calculatedTotalCost` is reported in the check's detail, not asserted.
  - `lf.no-secrets`: no backend document read — the trace, the session's list of traces — repeats the configured origin, public key, or secret key. A label is reported, never the value. When a document does repeat one, the gate writes no rows under the scratch tree (`rows_to_keep`) and shows none in the report, so its own copies never hold the value either. The root-less replay's trace is held to the same by `lf.rootless`.
  - `report.json`'s `langfuse` block carries `session_read`, `session_traces`, `leaked`, and `cost`.
- `tests/test_gate.py`: two reader tests — a second trace for the session; a trace that repeats a key and a session list that repeats the origin — and the existing reader tests extended to the session read (27 gate tests).

The feature's three steps, and what proves each:

| Step in `docs/feature-list.json` | Evidence |
|---|---|
| With user approval, run one approved interactive session exporting to the real self-hosted Langfuse | Approved through a form after the offline findings were shown. `python3 probes/live_gate.py --accept-onboarding --human --scenario healthy --langfuse-config ~/.config/agy-langfuse/config.json --keep` → exit 0 in 75 s, healthy 38 of 38, the file form |
| Query the backend by trace ID: one trace, generations with populated usage, tool observations, labeled cost state (or absence), no secrets | In the gate: `lf.trace` 14 rows, `lf.one-trace` session_traces=1, `lf.usage` 5 of 5, `lf.tool` two tools, `lf.cost-state` rows_with_cost=0, `lf.no-secrets` leaked=[]. Independently of the gate's readers: the table under "The exact queries" |
| Record the exact query and observed result in docs/exec-plans/completed/ | This document |

## Contract readings

- **"Labeled cost state (or absence)"**: nothing in this plugin resolves a price, so absence is the state — no `costDetails`, no `pricingSource`. What Langfuse calculates by itself is evidence, not a contract: its price table is not this plugin's.
- **"One trace"** is judged two ways. Every row read by trace id sits in that trace (`lf.trace`), and a read of the session lists that trace alone (`lf.one-trace`). The second is the design's "no duplicates on a second turn or replay", asked of the backend rather than inferred from a row count.
- **"No secrets"** covers two different things. Content — prompts, replies, tool arguments, error text — by `lf.metadata-only`. Configuration — the origin and the keys — by `lf.no-secrets`.

## Findings

1. **A claim of mine that was imprecise.** Before starting I said no test pins that subscription-billed turns carry no cost. The hook side was already held, by the attribute allow-list. What nothing verified was the backend: the gate never read a cost field, never asked whether a session has a second trace, and never looked for the configured origin or keys in a document it read.
2. **Langfuse 4.72.0 holds no cost state for these traces** [Observed, two traces]. `costDetails` is an empty object on every row; `calculatedInputCost`, `calculatedOutputCost`, and `calculatedTotalCost` are null; `inputPrice`, `outputPrice`, and `totalPrice` are 0; the trace's `totalCost` is 0. The model is `gemini-4-neon-high`. Whether Langfuse has no price for it or computes nothing from OTLP attributes was not probed.
3. **The session read paths** [Observed, 2026-11-27]. The legacy `GET /api/public/sessions/{id}` answers 200 and lists the session's traces; `GET /api/public/traces?sessionId={id}` answers 200 with one item; `GET /api/public/v2/sessions/{id}` answers 404 with an HTML page, as Observations API v2 does on this server. The v2 answer's shape is assumed from the legacy one: no server in a v4 write mode has been read.
4. **A red proof that printed PASS while its control printed FAILED.** Twice, both times my script. Its first version compared a list to `0` for the control and so printed `FAILED` for a passing control, while counting mutations without regard to the control; its second version treated the detectors that stayed green as the control's failure. No control has in fact failed: the third run, with the logic corrected, printed both unmodified copies OK. A verdict that can be printed while its own control is red is worth nothing, so the script now refuses to count any mutation when a control is red.

## What holds, and on what evidence

All items are [Observed] on 2026-11-27.

- **The session.** Three turns, four events dispatched, 11 hook runs: every one exited 0 with `{}` on stdout and nothing on stderr. Every export was accepted on its first attempt: `send.ok` 14 of 14, the session's 11 and the three replays of untrusted transcript records. Slowest hook 866 ms.
- **The trace, by id.** `517e08bc12fa4109ade8cda6cd17e701`, named `agy-conversation`, read through the legacy trace read. 14 rows — `AGENT` 1, `GENERATION` 8, `SPAN` 3, `TOOL` 2 — one root, every row under it, every row in the conversation's session. Visible 3.0 s after the session.
- **Generations with populated usage.** 5 of 5 model calls carry their transcript record's counters and model; the other three generations are the replayed warnings, which carry none by design.
- **Tool observations.** Two: `read_file` succeeded at step 4 and failed at step 8, each with agy's step index and status.
- **One trace.** The session's traces, as the backend lists them: that trace alone — by the legacy session read inside the gate (`session_traces=1 status=200`), and independently by two more queries.
- **Cost state.** Absent: no row carries `costDetails` or a pricing source. Langfuse's calculated total cost is null on all 14 rows.
- **No secrets, no content.** No config value and none of the gate's sentinel words appears in any of the seven responses. `input` and `output` are empty on all 14 rows; no row has a status message. Levels: `WARNING` 3, `ERROR` 1 (the failed tool call), `DEFAULT` 10.
- **The kept tree.** 141 files: none holds a config value. Three files are worth naming. `report.json` names the config's path, as before. `healthy/workspace/probe-target.txt` holds the sentinel word because the gate wrote it there. The installed copy of `hook.py` names the variable `LANGFUSE_SECRET_KEY` without a value. The config's mount point stays behind as an empty file: 0 bytes on the host, the file inside the sandbox. The plugin's log holds 11 lines, all `ok` with one attempt, 437 to 818 ms, and no config value.
- **The live profile.** The sandbox conversation is not in it and the plugin is not installed there.

## The exact queries

Each is one read-only `GET` with `urllib.request`, Basic auth from the operator's 0600 file, and an explicit `User-Agent`; the ids are the canary's.

| Query | Status | Bytes | Observed |
|---|---|---|---|
| `/api/public/health` | 200 | 34 | `status` OK, `version` 4.72.0 |
| `/api/public/projects` | 200 | 137 | one project, `dev1` |
| `/api/public/v2/observations?traceId=517e08bc12fa4109ade8cda6cd17e701&limit=100` | 404 | 160 | Observations API v2 needs a v4 write mode |
| `/api/public/traces/517e08bc12fa4109ade8cda6cd17e701` | 200 | 19,923 | 23 trace keys; 14 observations; `totalCost` 0; `latency` 47.224 |
| `/api/public/v2/sessions/517e08bc-12fa-4109-ade8-cda6cd17e701` | 404 | 7,495 | an HTML page |
| `/api/public/sessions/517e08bc-12fa-4109-ade8-cda6cd17e701` | 200 | 859 | keys `createdAt`, `environment`, `id`, `projectId`, `traces`; `traces` is the one trace |
| `/api/public/traces?sessionId=517e08bc-12fa-4109-ade8-cda6cd17e701&page=1&limit=50` | 200 | 1,183 | `data` is the one trace; `meta` `totalItems` 1, `totalPages` 1 |

On every observation of the trace: `costDetails` `{}`; `calculatedInputCost`, `calculatedOutputCost`, `calculatedTotalCost` null; `inputPrice`, `outputPrice`, `totalPrice` 0. The keys on an observation that name cost or price are exactly those seven. Metadata on an observation holds `attributes`, `resourceAttributes`, and `scope` on every row, and the plugin's own keys where the row has them: `captureStatus` 3, `terminationReason` 3, `executionNum` 3, `stepIdx` 2, `toolStatus` 2. Metadata on the trace holds `attributes`, `resourceAttributes`, `scope`.

## Verification (commands and observed results)

0. Baseline, the end state of feature-009 on the same tree: `Ran 77 tests … OK`, `selftest: PASS`.
1. A read-only probe of the previous day's trace `716e6e70e6ab4652942e946a709280ce` with a throwaway script, printing shapes and counts but no config value: the cost fields of finding 2, the three session paths of finding 3, and no config value in the trace document.
2. After the change: `python3 -m unittest discover -s tests` → `Ran 79 tests … OK` (46 hook, 27 gate, 3 fixture, 3 repo). `python3 probes/live_gate.py --selftest` → `selftest: PASS`, 448 mutations rejected, 16 of them new.
3. Red proof, a throwaway script: each mutation in a scratch copy of the tree with a scratch `HOME` and no `agy` on `PATH`. The hook mutation ran inside bwrap with no network but loopback; the gate group on the host, because its tests nest bwrap. Detectors: the unit suite of the mutated area, and the gate's `--selftest` for its checks. Final run: **PASS (19 of 19 detected)**, both unmodified copies OK. The hook mutation — a generation with usage exports cost details — is caught by the allow-list test. Of the 18 gate mutations, four are caught by both detectors (a disabled `lf.one-trace`, a `lf.one-trace` that accepts any list, an empty cost object counted as cost, a disabled `lf.no-secrets`), four by the selftest alone (a disabled `lf.cost-state`, cost details not counted, a pricing source not counted, `lf.rootless` ignoring a leak), and ten by the unit suite alone (the readers and the copy guards).
4. `python3 probes/live_gate.py --preflight --langfuse-config ~/.config/agy-langfuse/config.json` → `{"health": 200, "project": ["dev1"], "projects": 200, "reads": "legacy", "version": "4.72.0"}`, exit 0. Shown to the operator in the approval form, with the cost state of the probe and the fact that the red proof was still running.
5. The canary: the command in the first row of the table above → **exit 0** in 75 s, healthy **38 of 38**, `langfuse_via: file`. The three new checks in its report: `lf.one-trace session_traces=1 status=200`, `lf.cost-state rows_with_cost=0 calculated={'None': 14}`, `lf.no-secrets leaked=[]`.
6. The seven independent queries, the kept-tree audit, and the deletion of the tree: a throwaway script. `rows.json` in the kept tree: 14 rows, none with cost details, none with a pricing source.

About 7 model calls, by AGENTS.md's estimate for a three-turn session; the gate cannot count them.

## Footprint in project dev1

| Trace id | Origin | Observations | Intended |
|---|---|---|---|
| `517e08bc12fa4109ade8cda6cd17e701` | the canary: the healthy session plus three replayed warning generations | 14 | yes — the feature's proof |

By the count feature-009's record kept, the project holds seventeen `agy-conversation` traces after this run; this feature did not list the project.

## Mistakes made while verifying, and what they cost

- The red proof ran three times (about 19 minutes, no model calls) where once would have done: once with the control misread and one mutation that was no removal (it left the second line of the check's condition in place, so the check still worked), once with the control inverted, and once correctly.
- The second launch went out in the same batch as the edit that fixed the script; the edit was refused and the launch ran with the unfixed script. Cancelled at once, and its scratch directory removed.
- Three throwaway scripts had to be rewritten for a syntax or scoping slip, and the audit script skipped the status line of the trace read, which cost one more query.

## Not included and known limitations

- **The canary ran the healthy scenario only.** The three checks ran on the error and resumed traces in the selftest and in the reader tests, not live.
- **The v2 session answer is assumed.** If the server moves to a v4 write mode, the legacy reads retire; `read_session` then takes the v2 answer and expects `traces`, which no such server has been seen to return.
- **The leak scan matches exact strings**: the origin as `scheme://host[:port]`, and the two keys as they stand in the config. A key split, encoded, or hashed inside a document would not match. The host is looked for only as an origin, so a bare host name in a document is not reported.
- **`lf.cost-state` asserts absence.** A feature that resolves a price must state what it requires — cost only with a `pricingSource` — and replace the check.
- **Open questions in `docs/research-findings.md` that a canary was to verify remain open**: whether subagent, swarm, and background calls fire hooks or write parent-visible transcripts; whether `output_tokens` is reasoning-inclusive; transcript retention for long sessions. None is reached by the gate's three-turn session.
- `hooklog.ndjson` is append-only and not rotated (PROGRESS, blockers).
