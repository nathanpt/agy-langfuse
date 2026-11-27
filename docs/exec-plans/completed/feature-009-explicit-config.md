# feature-009 — Explicit configuration and fail-open when unconfigured (completed 2026-11-27)

## What shipped

- `plugin/hook.py`: **unchanged**. Its configuration code (feature-003) already resolved the three `LANGFUSE_*` variables, else the 0600 file, and refused to send otherwise. This feature holds that to execution instead of to assertion.
- `tests/test_repo.py` (3 tests): the repository sweep. Every file of the working tree is read (`.git` and `__pycache__` excepted), and
  - a Langfuse key (`pk-lf-…` or `sk-lf-…`), or any value of 16 characters or more assigned to `publicKey`, `secretKey`, `LANGFUSE_PUBLIC_KEY`, or `LANGFUSE_SECRET_KEY`, must be one of the eight test placeholders;
  - an http(s) URL must name a loopback stub, a reserved documentation name (`.example`, `.invalid`, `.localhost`, `.test`, `example.com`, `.net`, `.org`), or one of four documentation hosts (`antigravity.google`, `github.com`, `langfuse.com`, `www.w3.org`). Langfuse Cloud is not on the list;
  - the shipped plugin (`plugin/`) names no URL at all.

  A finding is (file, line, rule, length): the value is never printed.
- `tests/test_hook.py`: three configuration tables (46 hook tests). Keys without a host send nothing — there is no default endpoint. A stated but malformed environment is refused and never falls back to the file. A config file must be private (any group or other bit refuses it), complete, and name an http(s) origin; `~/.config` serves when `XDG_CONFIG_HOME` is empty.
- `probes/live_gate.py`: `--langfuse-env`. With `--langfuse-config`, the same 0600 file is mounted outside the sandbox's home and agy is started through a launcher that exports the three variables from it — what a user does in a shell. No file sits where the hook reads, so a session can pass only if agy hands its own environment down to the hook process. `report.json` records `langfuse_via` (`file` or `env`).
- `tests/test_gate.py`: the flag is refused without the file; two tests enter the real bwrap sandbox, one per route (25 gate tests).
- The gate's reply lookup, fixed after live run 1 (below): a reply is looked up from its turn's mark to the end of the session, no longer only until the next turn's mark.

The feature's three steps, and what proves each:

| Step in `docs/feature-list.json` | Evidence |
|---|---|
| Run hooks with no Langfuse config: plugin stays disabled, hooks exit 0, agy sessions undisturbed, reason recorded locally | Live, unconfigured, three-turn session: 11 hooks, every exit 0, stdout `{}`, stderr empty, `send.unconfigured` 14 of 14 (11 session, 3 replays), slowest hook 53 ms, session exit 0 — run 1 at 23 of 24 (a gate defect, below) and run 3 at 24 of 24 |
| Set config via env and via 0600 config file; verify both resolve and host is required | File: every live run with Langfuse since feature-003. Environment: live run 2 with `--langfuse-env` — exit 0, 35 of 35, 14 observations read back by trace id. Host required: the three hook tables |
| Verify no hard-coded endpoint or committed key exists anywhere in the repo | `tests/test_repo.py` on the finished tree: 53 files, no finding. The operator's real host and both keys, searched once by value: no file, no commit |

## Contract readings

- **"Plugin stays disabled"** means no export and no connection. The hook still fires, answers `{}`, exits 0, and records the reason in the local log: `unconfigured` when no configuration is found, `bad-config` when one is refused.
- **"Host is required"**: a complete pair of keys without a host is no configuration. Nothing is sent and no server is assumed — the hook has no default endpoint, cloud or otherwise.
- **A stated but malformed environment is refused, not replaced.** A complete `LANGFUSE_*` triple that does not parse yields `bad-config`; the file is not consulted. Falling back could send a session to a different server than the operator stated.
- **"Anywhere in the repo"** is judged two ways. The standing test is by shape. The operator's real values were searched once, by value, because a test must never read that file.

## Findings

1. **The environment form had never been exercised through the real CLI.** Every live run since feature-003 mounted the file. Whether agy passes its own environment down to hook commands was unobserved, and no documented hook environment variables exist (`docs/research-findings.md`). Had agy not passed them, the form documented since feature-003 would not have worked for users. Resolved by run 2: agy 1.5.16 does pass them down [Observed 2026-11-27, one session].
2. **A gate defect in the reply lookup, found by run 1.** [Observed] The gate searched each reply only in the raw render between its turn's mark and the next turn's. agy streamed `probe-`, erased the line, and painted the whole word only in a full repaint during the following turn. `session.completed` failed while the other 23 checks passed, and the transcript held the reply (`probe-ok`, step 5, `DONE`). Fix: the lookup runs from the turn's mark to the end of the session — the lookup the resume scenario already used. A regression test holds the shape; run 3 passed 24 of 24. The same class as feature-005's lookup defect.
3. **A test case of mine that tested nothing.** [Observed, red proof] The first whitespace case, a space after `host:port`, was refused by the port parse (`urlsplit` raises `ValueError`, which `parse_config` already reports), so removing the whitespace rule survived. Replaced by a tab — which `urlsplit` drops, leaving only the hook's own rule — and a trailing space on a host without a port.
4. **An unpinned rule, removed.** [Observed, red proof] The first version of the fixed lookup stripped escape sequences before searching. No plausible render splits a reply word with an escape sequence, so no test could pin it: the mutation that searched raw bytes survived. The stripping is gone; the lookup reads the raw buffer.
5. **bwrap leaves an empty file at a config mount point.** [Observed] After a sandboxed run the scratch tree holds `launch-config.json` (environment mode) or `config.json` (file mode) at 0 bytes on the host; inside the sandbox it was the file. A kept tree therefore has an empty file, never a copy. The kept tree of run 2 was audited by value before it was deleted: no file of 142 held the host or a key.

## What holds, and on what evidence

All items are [Observed] on 2026-11-27 unless marked.

- **Unconfigured, live.** Three turns, four events dispatched, 11 hook runs. Every hook exited 0 with `{}` on stdout and nothing on stderr; every log line says `send: unconfigured`, attempts 0; nothing was sent anywhere. Hook wall time 53 ms at most, the same as before this feature. Each of the three replays of an untrusted transcript record also logged `unconfigured`.
- **Refused configurations, offline.** Each rule refuses on its own and still leaves exit 0: no scheme, a non-http scheme, credentials in the URL, a query, a fragment, whitespace in the host, a key containing a colon; a file readable by group or others (mode 0640, 0604, 0610), a file without a host, a file with a non-http origin or credentials. No request reached the stub in any of them, and none used the valid file that was present.
- **Keys without a host.** Keys only, host only, an empty host, an empty secret: `unconfigured`, no connection.
- **Environment, through agy.** Run 2: `langfuse_via: env`, `send.ok` 14 of 14 on the first attempt, 14 rows under trace `716e6e70e6ab4652942e946a709280ce`: `AGENT` 1, `GENERATION` 8, `SPAN` 3, `TOOL` 2; 5 of 5 generations carry their record's counters; 3 warning generations from the replays; one root; the session id equals the conversation id. Rows visible 3.1 s after the session.
- **Nothing leaks in environment mode.** The kept tree: no config value in any file, none in the plugin log, none in `report.json` (which names the config's path, as before). An independent `GET /api/public/traces/716e6e70e6ab4652942e946a709280ce` (`urllib`, explicit `User-Agent`): 200, 19,923 bytes, `input` and `output` empty on all 14 observations, no status message, no config value and no sentinel word in the response. Levels: `WARNING` 3, `ERROR` 1 (the failed tool call), `DEFAULT` 10.
- **The sandbox construction, offline.** Inside the real bwrap sandbox: a started process gains exactly the three variables; the hook started without them logs `unconfigured`; the hook started with them reaches the stub with the file's keys; no directory exists where the hook reads a file. In file mode: no variable is set, the hook reads the mounted file.
- **The repository.** 53 files read; 52 `pk-lf-`/`sk-lf-` tokens, all placeholders; 25 http(s) URLs, all loopback, reserved, or documentation hosts. The operator's real host and keys: no occurrence in any file; `git log --all -S<value>` names no commit for any of the three. Langfuse keys are `pk-lf-` and `sk-lf-` followed by a UUID, 42 characters — the shape the sweep matches.

## Verification (commands and observed results)

0. Baseline before editing: `agy --version` → `1.5.16`; `python3 -m unittest discover -s tests` → `Ran 67 tests … OK`; `python3 probes/live_gate.py --selftest` → `selftest: PASS`. The tree carried feature-008's uncommitted work, which this feature builds on.
1. The operator's config, read by a throwaway script that printed shapes and counts only: keys `pk-lf-`/`sk-lf-` + UUID; the host an https origin; occurrences in the working tree: none; commits touching any value: 0, 0, 0.
2. `python3 -m unittest discover -s tests` after the tests and the gate change → `Ran 76 tests … OK` (46 hook, 24 gate, 3 fixture, 3 repo); after the reply fix → `Ran 77 tests … OK` (46, 25, 3, 3).
3. Red proof, a throwaway script: each mutation in a scratch copy of the tree, run with a scratch `HOME` and no `agy` on `PATH`; hook and sweep groups inside bwrap with no network but loopback, the gate group on the host because it nests bwrap itself.
   - First run: the isolated control failed — bwrap refuses a nested namespace — and the whitespace mutation survived (finding 3). The gate group's results in that run prove nothing.
   - Second run: PASS (26 of 26).
   - After the reply fix: 28 of 29, the survivor being the escape stripping (finding 4).
   - Final run: PASS (28 of 28) — 13 hook, 9 sweep, 6 gate; each unmodified copy OK.
4. `python3 probes/live_gate.py --selftest` → `selftest: PASS` before and after the gate change. The gate's checks are unchanged.
5. Strict validation, install, and list through the gate's own `Sandbox` in a bwrap scratch sandbox → OK unconfigured, by file, and by environment; in environment mode `agy --version` through the launcher → `1.5.16`.
6. `python3 probes/live_gate.py --preflight --langfuse-config ~/.config/agy-langfuse/config.json` → `{"health": 200, "project": ["dev1"], "projects": 200, "reads": "legacy", "version": "4.72.0"}`, exit 0. Shown to the operator before anything was written.
7. Live run 1, unconfigured, approved with run 2 through a form: `python3 probes/live_gate.py --accept-onboarding --human --scenario healthy` → **exit 1** in 92 s, healthy 23 of 24. `session.completed` failed on `replies={'plain': True, 'tool': False, 'fail': True}`; every other check passed: `send.unconfigured` 14 of 14, `tap.exit-zero`, `tap.stdout`, `tap.stderr`, slowest hook 53 ms.
8. The kept render log: `probe-` at raw offset 33086 followed by an erase; the whole word once, at 43784 — after turn 3's prompt echo (35730) and its tool block (38701), in a full repaint of the conversation. Judged by the fixed lookup with marks at the prompt echoes → `{'plain': True, 'tool': True, 'fail': True}`; the old windowed lookup: turn 2's window false, turn 3's window true. The tree is deleted.
9. Live run 2, environment, `python3 probes/live_gate.py --accept-onboarding --human --scenario healthy --langfuse-config ~/.config/agy-langfuse/config.json --langfuse-env --keep` → **exit 0** in 75 s, healthy 35 of 35. The audit in "What holds" is of its kept tree, deleted afterwards.
10. Live run 3, unconfigured, approved through a second form after runs 1 and 2 were reported: the command of run 1 → **exit 0** in 85 s, healthy 24 of 24, `send.unconfigured` 14 of 14, slowest hook 53 ms.

About 21 model calls over the three runs, by AGENTS.md's estimate of about seven per three-turn session; the gate cannot count them. No sandbox conversation exists in the live profile and the plugin is not installed there (checked after run 2).

## Footprint in project dev1

| Trace id | Origin | Observations | Intended |
|---|---|---|---|
| `716e6e70e6ab4652942e946a709280ce` | run 2, the healthy session, plus three replayed warning generations | 14 | yes — the feature's proof |

The two unconfigured runs wrote nothing anywhere. feature-008's record counted fifteen `agy-conversation` traces in the project after its run, so there are sixteen by that count; this feature did not list the project.

## Mistakes made while verifying, and what they cost

- Three throwaway commands produced nothing useful: a relative plugin path handed into the sandbox (the same mistake feature-008's record names), a script run without its argument, and a control branch that read a `None` path. None reached a committed file; each showed on its next run.
- One edit dropped the closing quotes of a module docstring, which the next test run reported as a `SyntaxError`; restored before anything else ran.
- The audit script printed that a mount-point file existed but not its size, and the tree was deleted before that was read. The size was then established with a scratch config (finding 5), not from the run's own tree.

## Not included and known limitations

- **The environment form is proven for one scenario, once.** The error and resume scenarios ran by environment only in the unit tests' sandbox, not live.
- **The sweep is by shape.** A key of a shape nobody has seen is caught only through its configuration name, or by a search by value, which is not a standing test. A bare host name written without its scheme is not detected at all. Four documentation hosts are allowed by name; a vendored document naming another host must add it deliberately.
- **The unconfigured proof covers the healthy scenario live.** The broken, error, and resume scenarios were last run unconfigured under features 006 and 007.
- The gate's reply lookup now accepts a reply wherever it appears after its turn was asked. A sentinel word rendered twice in one session — as the file's content and as the reply — would satisfy the lookup on the first; no run has rendered it twice inside one window.
- `hooklog.ndjson` is append-only and not rotated (PROGRESS, blockers). Subagent, swarm, and background model calls remain untested.
